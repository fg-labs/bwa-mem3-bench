"""Tests for attributing historical vs-golden reports to a golden from coordinator logs."""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import asdict
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError

from bwa_mem3_bench.commands import aws as aws_module
from bwa_mem3_bench.golden_backfill import (
    EVIDENCE_FILTER,
    EVIDENCE_FILTER_TERMS,
    EVIDENCE_KEY,
    WRITE_WINDOW_SLACK_MS,
    AlreadyRecordedError,
    CompareJob,
    StoredReport,
    UnreadableReportError,
    UnrecognizedGoldenError,
    Verdict,
    attribute,
    parse_coordinator_log,
    stamp_report,
)
from bwa_mem3_bench.storage import REFERENCE_SHA_KEY

_BUCKET = "bench-bucket"
_KEY = "runs/cafe/wgs-5M/c6a/rep-1/compare/vs-golden.json"
_OTHER_KEY = "runs/cafe/wes-5M/c6a/rep-1/compare/vs-golden.json"
_SUBMITTED = 10_000_000
_FINISHED = 20_000_000
_GOLD_A = "a" * 40
_GOLD_B = "b" * 40


def _block(*, jobid: int, golden: str, key: str = _KEY) -> list[str]:
    """The lines Snakemake prints when it schedules one vs-golden comparison."""
    return [
        "rule compare_vs_golden:",
        f"    input: s3://{_BUCKET}/runs/cafe/wgs-5M/c6a/rep-1/aligned.bam (retrieve from"
        f" storage), s3://{_BUCKET}/golden/fg-labs-{golden}/wgs-5M/c6a/aligned.bam (retrieve"
        " from storage)",
        f"    output: s3://{_BUCKET}/{key} (send to storage)",
        f"    jobid: {jobid}",
        f"    reason: Missing output files: s3://{_BUCKET}/{key} (send to storage)",
    ]


def _job(
    golden: str, submitted: int, finished: int | None, jobid: int = 1, key: str = _KEY
) -> CompareJob:
    return CompareJob(_BUCKET, key, golden, "111", "s", jobid, submitted, finished)


def test_parse_keeps_finished_and_unfinished_comparisons() -> None:
    """Snakemake 9 and 8 finish lines close their jobs; a job never finished is kept open."""
    events = [
        *[(_SUBMITTED, line) for line in _block(jobid=7, golden=_GOLD_A)],
        *[(_SUBMITTED, line) for line in _block(jobid=8, golden=_GOLD_B, key=_OTHER_KEY)],
        *[(_SUBMITTED, line) for line in _block(jobid=9, golden=_GOLD_B)],
        (_FINISHED, "Finished jobid: 7 (Rule: compare_vs_golden)"),
        (_FINISHED + 1, "Finished job 9."),
    ]
    jobs = parse_coordinator_log(events, bucket=_BUCKET, log_stream="s", account="111")
    assert jobs == [
        _job(_GOLD_A, _SUBMITTED, _FINISHED, jobid=7),
        _job(_GOLD_B, _SUBMITTED, None, jobid=8, key=_OTHER_KEY),
        _job(_GOLD_B, _SUBMITTED, _FINISHED + 1, jobid=9),
    ]


def test_parse_reads_a_golden_with_a_build_variant_suffix() -> None:
    """Golden names may carry a `-<build_variant>` suffix, as `golden._GOLDEN_SHA_RE` allows."""
    variant = f"{_GOLD_A}-lto-build"
    events = [(1, line) for line in _block(jobid=3, golden=variant)]
    events.append((2, "Finished job 3."))
    (job,) = parse_coordinator_log(events, bucket=_BUCKET, log_stream="s", account="111")
    assert job.golden_sha == variant


@pytest.mark.parametrize(
    "golden", ["9dd30dd", "9dd30dd0", "9dd30dd0-lto-build", "a" * 40, "a" * 40 + "-lto-build"]
)
def test_parse_accepts_full_and_abbreviated_golden_names(golden: str) -> None:
    """Full, abbreviated (7+ hex) and variant-suffixed golden names are kept.

    One historical golden lives under an 8-hex name, `fg-labs-9dd30dd0/`.
    """
    events = [(1, line) for line in _block(jobid=3, golden=golden)]
    events.append((2, "Finished job 3."))
    (job,) = parse_coordinator_log(events, bucket=_BUCKET, log_stream="s", account="111")
    assert job.golden_sha == golden
    assert job.finished_ms == 2  # noqa: PLR2004


@pytest.mark.parametrize("golden", ["9dd30d", "9DD30DD0", "v0.19.0", "a" * 41])
def test_parse_refuses_a_golden_name_that_is_not_a_sha(golden: str) -> None:
    """An unrecognized golden fails the scan: dropping its job could hide a contradiction."""
    events = [(1, line) for line in _block(jobid=3, golden=golden)]
    with pytest.raises(
        UnrecognizedGoldenError, match=f"golden/fg-labs-{re.escape(golden)}/' is not a SHA"
    ):
        parse_coordinator_log(events, bucket=_BUCKET, log_stream="s", account="111")


def test_parse_ignores_other_rules_and_other_buckets() -> None:
    """Only vs-golden outputs in the bench bucket are attributable."""
    events = [
        (1, "rule compare_vs_baseline:"),
        (1, f"    input: s3://{_BUCKET}/baseline/x.bam"),
        (1, f"    output: s3://{_BUCKET}/runs/cafe/s/a/rep-1/compare/vs-baseline.json"),
        (1, "    jobid: 3"),
        *[(1, line.replace(_BUCKET, "other-bucket")) for line in _block(jobid=4, golden=_GOLD_A)],
        (2, "Finished jobid: 3 (Rule: compare_vs_baseline)"),
        (2, "Finished jobid: 4 (Rule: compare_vs_golden)"),
    ]
    assert parse_coordinator_log(events, bucket=_BUCKET, log_stream="s", account="1") == []


def test_every_line_the_parser_reads_passes_the_cloudwatch_filter() -> None:
    """The server-side filter is an OR of substrings; a parsed line it drops would be lost."""
    lines = [
        *_block(jobid=1, golden=_GOLD_A)[:4],
        "Finished jobid: 1 (Rule: compare_vs_golden)",
        "Finished job 1.",
    ]
    for line in lines:
        assert any(term in line for term in EVIDENCE_FILTER_TERMS), line
    kept = [(1, line) for line in lines if any(term in line for term in EVIDENCE_FILTER_TERMS)]
    jobs = parse_coordinator_log(kept, bucket=_BUCKET, log_stream="s", account="111")
    assert jobs == [_job(_GOLD_A, 1, 1, jobid=1)]


def _report(last_modified: int, key: str = _KEY) -> StoredReport:
    return StoredReport(key=key, last_modified_ms=last_modified, etag='"e"')


def test_attribute_stamps_the_job_that_was_running_when_the_report_was_written() -> None:
    """An earlier run against another golden does not compete with the job that wrote the file."""
    jobs = [_job(_GOLD_B, 0, 500, jobid=1), _job(_GOLD_A, _SUBMITTED, _FINISHED, jobid=2)]
    (got,) = attribute([_report(_FINISHED - 10)], jobs)
    assert got.verdict is Verdict.PROVEN
    assert got.golden_sha == _GOLD_A
    assert got.job == jobs[1]


def test_attribute_only_considers_jobs_for_the_reports_own_key() -> None:
    """A job for another key, against another golden, neither proves nor contradicts."""
    jobs = [
        _job(_GOLD_A, _SUBMITTED, _FINISHED, jobid=1),
        _job(_GOLD_B, _SUBMITTED, _FINISHED, jobid=2, key=_OTHER_KEY),
        _job(_GOLD_B, _SUBMITTED, None, jobid=3, key=_OTHER_KEY),
    ]
    first, second = attribute([_report(_FINISHED), _report(_FINISHED, _OTHER_KEY)], jobs)
    assert (first.verdict, first.golden_sha) == (Verdict.PROVEN, _GOLD_A)
    assert (second.verdict, second.golden_sha) == (Verdict.PROVEN, _GOLD_B)


def test_attribute_window_includes_its_slack_and_nothing_beyond() -> None:
    """Writes up to the slack outside [submitted, finished] count; one past it does not."""
    job = _job(_GOLD_A, _SUBMITTED, _FINISHED)
    edges = [
        _SUBMITTED - WRITE_WINDOW_SLACK_MS,
        _FINISHED + WRITE_WINDOW_SLACK_MS,
        _SUBMITTED - WRITE_WINDOW_SLACK_MS - 1,
        _FINISHED + WRITE_WINDOW_SLACK_MS + 1,
    ]
    verdicts = [a.verdict for a in attribute([_report(t) for t in edges], [job])]
    assert verdicts == [
        Verdict.PROVEN,
        Verdict.PROVEN,
        Verdict.NO_EVIDENCE,
        Verdict.NO_EVIDENCE,
    ]


def test_attribute_refuses_when_overlapping_jobs_disagree() -> None:
    """Two jobs that could each have written the report, against different goldens: unknown."""
    jobs = [_job(_GOLD_A, _SUBMITTED, _FINISHED, 1), _job(_GOLD_B, _SUBMITTED + 5, _FINISHED, 2)]
    (got,) = attribute([_report(_FINISHED - 10)], jobs)
    assert got.verdict is Verdict.AMBIGUOUS
    assert got.golden_sha is None


def test_attribute_lets_an_unfinished_job_contradict_but_never_prove() -> None:
    """A worker that outlived its coordinator may have written the report after its finish."""
    orphan = _job(_GOLD_B, _SUBMITTED + 1000, None, jobid=9)
    finished = _job(_GOLD_A, _SUBMITTED, _FINISHED, jobid=5)
    late_write = _FINISHED + WRITE_WINDOW_SLACK_MS // 2
    (contradicted,) = attribute([_report(late_write)], [finished, orphan])
    assert contradicted.verdict is Verdict.AMBIGUOUS
    (alone,) = attribute([_report(late_write)], [orphan])
    assert alone.verdict is Verdict.NO_EVIDENCE
    agreeing = _job(_GOLD_A, _SUBMITTED + 1000, None, jobid=9)
    (agreed,) = attribute([_report(late_write)], [finished, agreeing])
    assert (agreed.verdict, agreed.job) == (Verdict.PROVEN, finished)


def test_attribute_credits_the_last_finished_of_agreeing_writers() -> None:
    """Two agreeing finished jobs (a retry): the later one is recorded as the writer."""
    jobs = [_job(_GOLD_A, _SUBMITTED, _FINISHED, 1), _job(_GOLD_A, _SUBMITTED, _FINISHED + 9, 2)]
    (got,) = attribute([_report(_FINISHED)], jobs)
    assert got.job == jobs[1]


def test_stamp_adds_reference_and_evidence_and_keeps_the_metrics() -> None:
    """The stamp records the golden and where it came from, and changes nothing else."""
    original = {"concordance_pct": 99.9, "total_reads": 10}
    job = _job(_GOLD_A, _SUBMITTED, _FINISHED)
    stamped = json.loads(stamp_report(json.dumps(original).encode(), job))
    assert stamped == {
        **original,
        REFERENCE_SHA_KEY: _GOLD_A,
        EVIDENCE_KEY: {"source": "coordinator-log", **asdict(job)},
    }


def test_stamp_refuses_a_report_that_already_records_a_golden() -> None:
    """Never overwrite provenance the workflow recorded itself."""
    body = json.dumps({REFERENCE_SHA_KEY: "x"}).encode()
    with pytest.raises(AlreadyRecordedError, match="already records golden x"):
        stamp_report(body, _job(_GOLD_A, _SUBMITTED, _FINISHED))


@pytest.mark.parametrize("body", [b"{not json", b"\xff\xfe", b"[1, 2]"])
def test_stamp_refuses_an_unreadable_report_distinctly(body: bytes) -> None:
    """A corrupt report is unreadable, not 'already recorded'."""
    with pytest.raises(UnreadableReportError):
        stamp_report(body, _job(_GOLD_A, _SUBMITTED, _FINISHED))


# --------------------------------------------------------------------------
# The backfill command against an in-memory S3
# --------------------------------------------------------------------------
class _Body:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self) -> bytes:
        return self._data


class _FakeS3:
    """S3 with ETag-conditional get/put, keyed {key: (body, etag, last_modified)}."""

    def __init__(self, objects: dict[str, tuple[bytes, dt.datetime]]) -> None:
        self.objects = {k: (b, f'"{i}"', t) for i, (k, (b, t)) in enumerate(objects.items())}
        self.puts: list[str] = []
        self.fail_put: dict[str, str] = {}

    def get_paginator(self, _name: str) -> Any:
        fake = self

        class _P:
            def paginate(self, **kw: Any) -> Any:
                prefix = kw["Prefix"]
                yield {
                    "Contents": [
                        {"Key": k, "LastModified": t, "ETag": e}
                        for k, (_, e, t) in sorted(fake.objects.items())
                        if k.startswith(prefix)
                    ]
                }

        return _P()

    def _check(self, key: str, if_match: str, op: str) -> None:
        if self.objects[key][1] != if_match:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, op)

    def get_object(self, *, Bucket: str, Key: str, IfMatch: str) -> dict[str, Any]:  # noqa: N803
        self._check(Key, IfMatch, "GetObject")
        return {"Body": _Body(self.objects[Key][0])}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, IfMatch: str, **_: Any) -> None:  # noqa: N803
        if Key in self.fail_put:
            raise ClientError({"Error": {"Code": self.fail_put[Key]}}, "PutObject")
        self._check(Key, IfMatch, "PutObject")
        self.objects[Key] = (Body, f'"{Key}-new"', self.objects[Key][2])
        self.puts.append(Key)


def _ms(t: dt.datetime) -> int:
    return int(t.timestamp() * 1000)


_WRITTEN = dt.datetime(2026, 9, 1, tzinfo=dt.UTC)


def _evidence(tmp_path: Path, jobs: list[CompareJob]) -> Path:
    path = tmp_path / "evidence.jsonl"
    path.write_text("".join(json.dumps(asdict(job)) + "\n" for job in jobs))
    return path


def _run(fake: _FakeS3, evidence: Path, tmp_path: Path, *, apply: bool) -> list[str]:
    tsv = tmp_path / "out" / "report.tsv"
    with patch.object(aws_module, "_s3", return_value=fake):
        aws_module.backfill_golden_provenance(
            evidence=[evidence], bucket=_BUCKET, report=tsv, apply=apply
        )
    return tsv.read_text().splitlines()[1:]


def test_backfill_previews_then_stamps_only_unrecorded_proven_reports(tmp_path: Path) -> None:
    """Proven reports are stamped; recorded, conflicting and unreadable ones are left alone."""
    keys = [f"runs/cafe/s{i}/c6a/rep-1/compare/vs-golden.json" for i in range(4)]
    plain = json.dumps({"concordance_pct": 99.0}).encode()
    fake = _FakeS3(
        {
            keys[0]: (plain, _WRITTEN),
            keys[1]: (json.dumps({REFERENCE_SHA_KEY: _GOLD_A}).encode(), _WRITTEN),
            keys[2]: (json.dumps({REFERENCE_SHA_KEY: _GOLD_B}).encode(), _WRITTEN),
            keys[3]: (b"{corrupt", _WRITTEN),
        }
    )
    start = _ms(_WRITTEN) - 1000
    jobs = [_job(_GOLD_A, start, _ms(_WRITTEN), jobid=i, key=k) for i, k in enumerate(keys)]
    evidence = _evidence(tmp_path, jobs)

    rows = _run(fake, evidence, tmp_path, apply=False)
    assert [row.split("\t")[1] for row in rows] == [
        "proven",
        "recorded",
        "recorded_conflict",
        "unreadable",
    ]
    assert fake.puts == []

    _run(fake, evidence, tmp_path, apply=True)
    assert fake.puts == [keys[0]]
    stamped = json.loads(fake.objects[keys[0]][0])
    assert stamped[REFERENCE_SHA_KEY] == _GOLD_A
    assert stamped[EVIDENCE_KEY]["jobid"] == 0


def test_backfill_skips_a_report_changed_since_listing_and_fails_on_other_errors(
    tmp_path: Path,
) -> None:
    """A 412 is skipped; any other error is reported per key, the rest still run, exit 1."""
    keys = [f"runs/cafe/s{i}/c6a/rep-1/compare/vs-golden.json" for i in range(3)]
    plain = json.dumps({"concordance_pct": 99.0}).encode()
    fake = _FakeS3({k: (plain, _WRITTEN) for k in keys})
    fake.fail_put = {keys[0]: "PreconditionFailed", keys[1]: "AccessDenied"}
    start = _ms(_WRITTEN) - 1000
    jobs = [_job(_GOLD_A, start, _ms(_WRITTEN), jobid=i, key=k) for i, k in enumerate(keys)]
    with pytest.raises(SystemExit) as exc:
        _run(fake, _evidence(tmp_path, jobs), tmp_path, apply=True)
    assert exc.value.code == 1
    assert fake.puts == [keys[2]]


def test_backfill_refuses_evidence_for_another_bucket(tmp_path: Path) -> None:
    """Evidence gathered for one bucket must not stamp another bucket's reports."""
    job = CompareJob("elsewhere", _KEY, _GOLD_A, "111", "s", 1, 0, 1)
    with pytest.raises(SystemExit, match="evidence is for bucket elsewhere"):
        _run(_FakeS3({}), _evidence(tmp_path, [job]), tmp_path, apply=False)


def test_backfill_names_the_line_of_malformed_evidence(tmp_path: Path) -> None:
    path = tmp_path / "evidence.jsonl"
    path.write_text('{"bucket": "x"}\n')
    with pytest.raises(SystemExit, match=r"evidence.jsonl:1: not a comparison-job record"):
        _run(_FakeS3({}), path, tmp_path, apply=False)


class _FakeLogsClient:
    """A logs client whose successive reads of one paginator return the given item lists."""

    def __init__(self, paginator: str, reads: list[list[Any]]) -> None:
        self._name = paginator
        self._reads = iter(reads)
        self.kwargs: list[dict[str, Any]] = []

    def get_paginator(self, name: str) -> Any:
        assert name == self._name
        client = self

        class _Paginator:
            def paginate(self, **kwargs: Any) -> list[dict[str, Any]]:
                client.kwargs.append(kwargs)
                items = next(client._reads)
                if client._name == "describe_log_streams":
                    return [{"logStreams": [{"logStreamName": name} for name in items]}]
                # Split each read over two pages, as CloudWatch pages a stream.
                events = [{"timestamp": t, "message": m} for t, m in items]
                return [{"events": events[:1]}, {"events": events[1:]}]

        return _Paginator()


@pytest.fixture(autouse=True)
def _no_reread_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(aws_module.time, "sleep", lambda _: None)


def _stub_gather(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stand in for the AWS clients the evidence gather opens."""
    monkeypatch.setattr(aws_module.boto3, "client", lambda *_, **__: object())
    monkeypatch.setattr(aws_module, "_account", lambda: "111")


_FULL = [(1, "rule compare_vs_golden:"), (2, "    jobid: 3"), (3, "Finished job 3.")]


def _events(reads: list[list[tuple[int, str]]]) -> _FakeLogsClient:
    return _FakeLogsClient("filter_log_events", reads)


def test_stream_events_returns_a_read_that_a_second_read_confirms() -> None:
    reads, end_ms = [_FULL, _FULL], 1_700_000_000_000
    client = _events(reads)
    assert aws_module._stream_events(client, "s", end_ms=end_ms) == _FULL
    assert len(client.kwargs) == len(reads)
    for kwargs in client.kwargs:
        assert kwargs["logStreamNames"] == ["s"]
        assert kwargs["filterPattern"] == EVIDENCE_FILTER
        assert kwargs["endTime"] == end_ms, "every read covers the same window"


def test_stream_events_rereads_until_two_reads_agree() -> None:
    """CloudWatch has returned a partial read with no error; it must not be trusted."""
    reads = [_FULL[:1], _FULL, _FULL]
    client = _events(reads)
    assert aws_module._stream_events(client, "s") == _FULL
    assert len(client.kwargs) == len(reads)


def test_stream_events_compares_contents_not_counts() -> None:
    a, b, c = _FULL
    reads = [[a, b], [a, c], [a, b, c], [a, b, c]]
    client = _events(reads)
    assert aws_module._stream_events(client, "s") == [a, b, c]
    assert len(client.kwargs) == len(reads)


def test_stream_events_refuses_agreeing_reads_that_miss_an_earlier_event() -> None:
    """Two matching partial reads after a fuller one are still partial."""
    reads = [_FULL] + [_FULL[:1]] * (aws_module._LOG_READ_ATTEMPTS - 1)
    with pytest.raises(aws_module.UnstableLogReadError, match="'s' did not return"):
        aws_module._stream_events(_events(reads), "s")


def test_stream_events_fails_when_reads_never_agree() -> None:
    reads = [_FULL[: i % 3 + 1] for i in range(aws_module._LOG_READ_ATTEMPTS)]
    client = _events(reads)
    with pytest.raises(aws_module.UnstableLogReadError, match="same complete result twice"):
        aws_module._stream_events(client, "s")
    assert len(client.kwargs) == aws_module._LOG_READ_ATTEMPTS


def test_coordinator_streams_rereads_a_partial_listing() -> None:
    reads = [["c/1"], ["c/1", "c/2"], ["c/2", "c/1"]]
    client = _FakeLogsClient("describe_log_streams", reads)
    assert aws_module._coordinator_streams(client, "c/") == ["c/1", "c/2"]
    assert all(kwargs["logStreamNamePrefix"] == "c/" for kwargs in client.kwargs)


def test_evidence_gather_fails_cleanly_and_writes_nothing_on_an_unstable_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unstable(*_: Any, **__: Any) -> list[tuple[int, str]]:
        raise aws_module.UnstableLogReadError("log stream 'c/2' did not return the same")

    _stub_gather(monkeypatch)
    monkeypatch.setattr(aws_module, "_coordinator_streams", lambda *_: ["c/1", "c/2"])
    monkeypatch.setattr(aws_module, "_stream_events", unstable)
    out = tmp_path / "evidence.jsonl"
    with pytest.raises(SystemExit, match="'c/2' did not return the same"):
        aws_module.golden_provenance_evidence(out=out, bucket=_BUCKET, stream_prefixes=["c/"])
    assert not out.exists()


def test_a_report_written_after_the_evidence_cutoff_is_not_proven() -> None:
    """A job started after the gather is missing from the evidence and may have written it."""
    job = _job("a" * 40, _SUBMITTED, None)
    finished = _job("a" * 40, _SUBMITTED, _FINISHED + 10 * WRITE_WINDOW_SLACK_MS)
    cutoff = _FINISHED + 2 * WRITE_WINDOW_SLACK_MS
    safe, edge, late = attribute(
        [
            _report(cutoff - WRITE_WINDOW_SLACK_MS),
            _report(cutoff - WRITE_WINDOW_SLACK_MS + 1),
            _report(cutoff + 1),
        ],
        [finished],
        evidence_end_ms=cutoff,
    )
    assert safe.verdict is Verdict.PROVEN
    assert edge.verdict is Verdict.NO_EVIDENCE
    assert late.verdict is Verdict.NO_EVIDENCE
    assert attribute([_report(cutoff + 1)], [job, finished])[0].verdict is Verdict.PROVEN


def test_load_evidence_reads_the_cutoff_and_keeps_the_earliest(tmp_path: Path) -> None:
    job = asdict(_job("a" * 40, _SUBMITTED, _FINISHED))
    first, second, legacy = tmp_path / "a.jsonl", tmp_path / "b.jsonl", tmp_path / "c.jsonl"
    first.write_text(json.dumps({"evidence_end_ms": 500}) + "\n" + json.dumps(job) + "\n")
    second.write_text(json.dumps({"evidence_end_ms": 300}) + "\n")
    legacy.write_text(json.dumps(job) + "\n")
    jobs, end_ms = aws_module._load_evidence([first, second, legacy], _BUCKET)
    assert len(jobs) == len([first, legacy])
    assert end_ms == 300  # noqa: PLR2004
    assert aws_module._load_evidence([legacy], _BUCKET)[1] is None


def test_evidence_gather_records_its_cutoff_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_gather(monkeypatch)
    monkeypatch.setattr(aws_module, "_coordinator_streams", lambda *_: [])
    monkeypatch.setattr(aws_module.time, "time", lambda: 1234.5)
    out = tmp_path / "evidence.jsonl"
    aws_module.golden_provenance_evidence(out=out, bucket=_BUCKET, stream_prefixes=["c/"])
    assert out.read_text().splitlines() == [json.dumps({"evidence_end_ms": 1_234_500})]


def test_evidence_gather_fails_cleanly_on_a_golden_name_that_is_not_a_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The parser's refusal reaches the user as a message, not a worker-thread traceback."""
    lines = [(1, line) for line in _block(jobid=3, golden="v0.19.0")]
    _stub_gather(monkeypatch)
    monkeypatch.setattr(aws_module, "_coordinator_streams", lambda *_: ["c/1"])
    monkeypatch.setattr(aws_module, "_stream_events", lambda *_: lines)
    out = tmp_path / "evidence.jsonl"
    with pytest.raises(SystemExit, match="'golden/fg-labs-v0.19.0/' is not a SHA"):
        aws_module.golden_provenance_evidence(out=out, bucket=_BUCKET, stream_prefixes=["c/"])
    assert not out.exists()
