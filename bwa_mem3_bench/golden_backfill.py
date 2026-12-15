"""Attribute historical vs-golden reports to the golden they were compared against.

Reports written before `compare_vs_golden` stamped its golden (see
`bwa_mem3_bench.compare_provenance`) carry no `reference_sha`, so Gate #2 counts
them as unverified. The coordinator's Snakemake log still says which golden each
comparison job read: every scheduled job prints its `input:` (which includes
`golden/fg-labs-<sha>/...`), its `output:` and its `jobid:`, and a later
`Finished job N.` (Snakemake 8) or `Finished jobid: N (Rule: ...)` (Snakemake 9)
line once it succeeds.

A stored report is attributed only when that evidence is unambiguous: at least
one finished job for the report's key must have been running when the report
was written, and every job that could have written it must name the same
golden. That includes jobs the log never saw finish: a worker keeps running and
uploading after its coordinator is killed, so an unfinished job cannot prove a
golden but can contradict one. A report with no finished covering job, or with
covering jobs that disagree, is left unstamped and stays unverified.

Pure functions here (parsing, attribution, stamping) do no I/O; the `aws`
subcommands in `bwa_mem3_bench.commands.aws` drive them.
"""

from __future__ import annotations

import enum
import json
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass

from bwa_mem3_bench.compare_provenance import render_stamped_report
from bwa_mem3_bench.golden import GOLDEN_VARIANT_SUFFIX
from bwa_mem3_bench.storage import REFERENCE_SHA_KEY

EVIDENCE_KEY = "reference_sha_evidence"

# How far an S3 write time may fall outside a job's [submitted, finished] window
# and still be attributed to that job: clocks differ between the worker, S3 and
# CloudWatch, and the coordinator logs a finish only when it next polls Batch.
WRITE_WINDOW_SLACK_MS = 5 * 60 * 1000

# Substrings that select every line `parse_coordinator_log` reads: the rule
# header, its input/output/jobid lines, and both Snakemake finish-line forms.
# `EVIDENCE_FILTER` sends them to CloudWatch as an OR filter, so a coordinator log
# of millions of lines is fetched as a few thousand. A line the parser needs but
# no term matches would silently vanish from the evidence; a test pins the pairing.
EVIDENCE_FILTER_TERMS = (
    "rule compare_vs_golden",
    "golden/fg-labs-",
    "vs-golden.json",
    "jobid",
    "Finished job",
)
EVIDENCE_FILTER = " ".join(f'?"{term}"' for term in EVIDENCE_FILTER_TERMS)

# A golden's directory name under `golden/fg-labs-`: a SHA, optionally with a
# `-<build_variant>` suffix as `golden._GOLDEN_SHA_RE` allows. Unlike that
# pattern it also accepts an abbreviated SHA (7 hex, git's shortest, and up),
# because one historical golden is stored under an 8-hex name
# (`fg-labs-9dd30dd0/`) and runs compared against it.
_GOLDEN_NAME_RE = re.compile(rf"[0-9a-f]{{7,40}}{GOLDEN_VARIANT_SUFFIX}")
_RULE_RE = re.compile(r"^\s*(?:local)?rule \S+:\s*$")
_JOBID_RE = re.compile(r"^\s*jobid: (\d+)\s*$")
_FINISHED_RE = re.compile(r"^\s*Finished job(?:id:)? (\d+)\b")


@dataclass(frozen=True)
class CompareJob:
    """One vs-golden comparison a coordinator scheduled, as its log records it.

    ``finished_ms`` is ``None`` when the log never reports the job finishing: it
    failed, was killed, or outlived its coordinator. Such a job may still have
    written a report, so it counts against a proof but never as one.
    """

    bucket: str
    output_key: str
    golden_sha: str
    account: str
    log_stream: str
    jobid: int
    submitted_ms: int
    finished_ms: int | None


@dataclass(frozen=True)
class StoredReport:
    """A vs-golden report currently in S3: its key, write time and ETag."""

    key: str
    last_modified_ms: int
    etag: str


class Verdict(enum.Enum):
    """Whether a stored report's golden is proven by the logs."""

    PROVEN = "proven"
    AMBIGUOUS = "ambiguous"
    NO_EVIDENCE = "no_evidence"


@dataclass(frozen=True)
class Attribution:
    """The attribution of one stored report; ``job`` and ``golden_sha`` set only when PROVEN."""

    report: StoredReport
    verdict: Verdict
    golden_sha: str | None = None
    job: CompareJob | None = None


class AlreadyRecordedError(ValueError):
    """The report already records a golden; ``recorded`` is the SHA it names."""

    def __init__(self, key: str, recorded: str) -> None:
        super().__init__(f"{key} already records golden {recorded}")
        self.recorded = recorded


class UnrecognizedGoldenError(ValueError):
    """A comparison reads a golden whose directory name is not a (possibly abbreviated) SHA."""


class UnreadableReportError(ValueError):
    """The report is not a JSON object, so it cannot be stamped."""


def parse_coordinator_log(
    events: Iterable[tuple[int, str]], *, bucket: str, log_stream: str, account: str
) -> list[CompareJob]:
    """Extract the vs-golden comparison jobs a coordinator scheduled, finished or not.

    :param events: the stream's ``(timestamp_ms, message)`` events, in log order.
    :param bucket: the bench bucket; outputs and goldens elsewhere are ignored.
    :param log_stream: the stream's name, recorded as evidence.
    :param account: the AWS account the stream lives in, recorded as evidence.
    :returns: one job per scheduled vs-golden comparison, in jobid order.
    :raises UnrecognizedGoldenError: if a comparison reads a golden whose directory name is not
        a (possibly abbreviated) SHA. Dropping it would hide a job that could
        contradict another's claim to a report, so the scan stops instead.
    """
    golden_re = re.compile(rf"s3://{re.escape(bucket)}/golden/fg-labs-([^/\s]+)/")
    output_re = re.compile(
        rf"^\s*output: s3://{re.escape(bucket)}/(runs/\S+/compare/vs-golden\.json)"
    )
    scheduled: dict[int, tuple[str, str, int]] = {}
    finished: dict[int, int] = {}
    block: dict[str, str] | None = None
    block_ms = 0
    for timestamp_ms, message in events:
        if _RULE_RE.match(message):
            block, block_ms = {}, timestamp_ms
            continue
        finish = _FINISHED_RE.match(message)
        if finish:
            finished.setdefault(int(finish.group(1)), timestamp_ms)
            continue
        if block is None:
            continue
        stripped = message.strip()
        if stripped.startswith("input:"):
            golden = golden_re.search(message)
            if golden:
                name = golden.group(1)
                if not _GOLDEN_NAME_RE.fullmatch(name):
                    raise UnrecognizedGoldenError(
                        f"{log_stream}: golden directory 'golden/fg-labs-{name}/' is not a"
                        " SHA; refusing to drop the comparison that reads it (if the golden"
                        " is real, extend _GOLDEN_NAME_RE in golden_backfill.py)"
                    )
                block["golden"] = name
        elif stripped.startswith("output:"):
            output = output_re.match(message)
            if output:
                block["key"] = output.group(1)
        else:
            jobid = _JOBID_RE.match(message)
            if jobid:
                if "golden" in block and "key" in block:
                    scheduled[int(jobid.group(1))] = (block["key"], block["golden"], block_ms)
                block = None
    return [
        CompareJob(
            bucket, key, golden, account, log_stream, jobid, submitted_ms, finished.get(jobid)
        )
        for jobid, (key, golden, submitted_ms) in sorted(scheduled.items())
    ]


def _could_have_written(job: CompareJob, written_ms: int) -> bool:
    """Whether ``job`` was running, give or take the slack, at ``written_ms``.

    An unfinished job has no known end, so any write after it started is
    possible: a worker can sit RUNNABLE and upload long after its coordinator died.
    """
    if written_ms < job.submitted_ms - WRITE_WINDOW_SLACK_MS:
        return False
    return job.finished_ms is None or written_ms <= job.finished_ms + WRITE_WINDOW_SLACK_MS


def attribute(
    reports: Iterable[StoredReport],
    jobs: Iterable[CompareJob],
    *,
    evidence_end_ms: int | None = None,
) -> list[Attribution]:
    """Attribute each stored report to the golden of the job that wrote it, if provable.

    A job could have written a report when the report's write time falls within
    its ``[submitted, finished]`` window widened by ``WRITE_WINDOW_SLACK_MS``, or,
    for an unfinished job, any time after it was submitted. The report is PROVEN
    when a finished job could have written it and every job that could have
    names the same golden; AMBIGUOUS when they disagree; NO_EVIDENCE when no
    finished job could have.

    The evidence covers only jobs submitted before ``evidence_end_ms``. A job
    submitted later is missing from it but could have written any report from
    ``evidence_end_ms - WRITE_WINDOW_SLACK_MS`` on, so such a report is never
    PROVEN; it is NO_EVIDENCE.

    :param reports: the stored reports to attribute.
    :param jobs: every comparison job parsed from the coordinator logs.
    :param evidence_end_ms: when the evidence stops, or ``None`` if it does not
        record it (evidence gathered before the cutoff was recorded).
    :returns: one attribution per report, in input order.
    """
    by_key: dict[str, list[CompareJob]] = defaultdict(list)
    for job in jobs:
        by_key[job.output_key].append(job)
    out: list[Attribution] = []
    for report in reports:
        if (
            evidence_end_ms is not None
            and report.last_modified_ms > evidence_end_ms - WRITE_WINDOW_SLACK_MS
        ):
            out.append(Attribution(report, Verdict.NO_EVIDENCE))
            continue
        covering = [
            job
            for job in by_key.get(report.key, [])
            if _could_have_written(job, report.last_modified_ms)
        ]
        finished = [job for job in covering if job.finished_ms is not None]
        goldens = {job.golden_sha for job in covering}
        if not finished:
            out.append(Attribution(report, Verdict.NO_EVIDENCE))
        elif len(goldens) > 1:
            out.append(Attribution(report, Verdict.AMBIGUOUS))
        else:
            writer = max(finished, key=lambda job: (job.finished_ms or 0, job.jobid))
            out.append(Attribution(report, Verdict.PROVEN, writer.golden_sha, writer))
    return out


def recorded_golden(body: bytes, key: str) -> str | None:
    """The golden a stored report already records, or ``None`` if it records none.

    :raises UnreadableReportError: if the body is not a JSON object.
    """
    return _recorded(_load(body, key))


def stamp_report(body: bytes, job: CompareJob) -> bytes:
    """Return ``body`` with ``job``'s golden and the log evidence for it added.

    :param body: the stored report's bytes.
    :param job: the job proven to have written it.
    :returns: the stamped report, as JSON bytes.
    :raises UnreadableReportError: if the report is not a JSON object.
    :raises AlreadyRecordedError: if the report already records a golden.
    """
    report = _load(body, job.output_key)
    recorded = _recorded(report)
    if recorded is not None:
        raise AlreadyRecordedError(job.output_key, recorded)
    report[EVIDENCE_KEY] = {"source": "coordinator-log", **asdict(job)}
    return render_stamped_report(report, job.golden_sha).encode()


def _load(body: bytes, key: str) -> dict[str, object]:
    try:
        report = json.loads(body)
    except ValueError as err:  # JSONDecodeError and UnicodeDecodeError
        raise UnreadableReportError(f"{key} is not valid JSON: {err}") from err
    if not isinstance(report, dict):
        raise UnreadableReportError(f"{key} does not hold a JSON object")
    return report


def _recorded(report: dict[str, object]) -> str | None:
    value = report.get(REFERENCE_SHA_KEY)
    return str(value) if value else None
