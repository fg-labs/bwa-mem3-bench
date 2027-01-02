"""The program an anchored arena job runs, with stand-ins for every external tool."""

from __future__ import annotations

import csv
import json
import os
import subprocess
import tarfile
from collections import Counter
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from bwa_mem3_bench import arena_anchor_job
from bwa_mem3_bench.arena_anchor import (
    AnchorJob,
    AnchorRun,
    AnchorSchedule,
    Ladder,
    build_anchor_schedule,
    index_files,
)
from bwa_mem3_bench.arena_anchor_job import (
    COLUMNS,
    AnchorJobRunner,
    JobSettings,
    arm_command,
    compare_bams,
    drop_from_page_cache,
    dump_job,
    load_job,
    main,
    partial_prefix,
    start_ticks,
)
from bwa_mem3_bench.arena_arms import DENSE_SA_MIN_LABEL, DenseSaPolicy
from bwa_mem3_bench.arena_ladder import arena_releases
from bwa_mem3_bench.arena_plan import observed_rounds
from bwa_mem3_bench.workflow_config import STOCK_SA_SHIFT
from tests.arena_anchor_tools import install

RELEASES = tuple(label for label, _ in arena_releases())
LADDER = Ladder(DenseSaPolicy(RELEASES, DENSE_SA_MIN_LABEL, 1, STOCK_SA_SHIFT))


@pytest.fixture
def calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put the stand-ins first on PATH; the file they log their calls to."""
    return install(tmp_path, monkeypatch)


def _settings(tmp_path: Path, **changes: object) -> JobSettings:
    for name in ("r1.fq.gz", "r2.fq.gz"):
        (tmp_path / name).write_text("reads\n")
    values: dict[str, object] = {
        "campaign": "backfill",
        "job": "release-1-0a1b2c",
        "sample": "wgs-20M",
        "ref": "stock/ref.fa",
        "dense_ref": "dense/ref.fa",
        "fastqs": (str(tmp_path / "r1.fq.gz"), str(tmp_path / "r2.fq.gz")),
        "threads": 16,
        "mem_flags": "-K 160000000",
        "minibwa_flags": "",
        "prewarm_passes": 2,
        "balloon_mb": 40000,
        "probe_seconds": 10.0,
        "round_probe_seconds": 2.0,
        "round_seconds": 100.0,
        "stop_seconds": 1e9,
        "partial_uri": "s3://bucket/job/partial",
        "pairs": (),
    }
    return JobSettings(**{**values, **changes})  # type: ignore[arg-type]


def _schedule(*units: tuple[str, ...], rounds: int = 2, checks: bool = False) -> AnchorSchedule:
    job = AnchorJob("m8a", "release-1-0a1b2c", rounds, units, checks)
    seconds = {label: 1.0 for unit in units for label in unit}
    seconds |= {"v190-fast": 1.0, "v190-fast-null": 1.0}
    return build_anchor_schedule(
        job, LADDER, anchor="v190", seed="s", arm_seconds=seconds, gap_seconds=1e9
    )


def _run(tmp_path: Path, settings: JobSettings, schedule: AnchorSchedule) -> Path:
    out = tmp_path / "out"
    main(job=dump_job(settings, schedule), out_dir=out)
    return out


def _rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="") as handle:
        return list(csv.DictReader(handle, delimiter="\t"))


def test_a_job_survives_its_json_form(tmp_path: Path) -> None:
    settings = _settings(tmp_path, pairs=(("fg-labs-default", "v190"),))
    schedule = _schedule(("fg-labs-default", "v190"), ("bwa",), checks=True)
    assert load_job(dump_job(settings, schedule)) == (settings, schedule)


def test_a_complete_job_writes_every_run_and_output(tmp_path: Path, calls: Path) -> None:
    schedule = _schedule(("bwa",), ("v180",))
    out = _run(tmp_path, _settings(tmp_path), schedule)
    rows = _rows(out / "arena.tsv")
    assert tuple(rows[0]) == COLUMNS
    assert [(row["role"], row["label"], int(row["rep"]), int(row["position"])) for row in rows] == [
        (run.role, run.arm.label, run.round, run.position) for run in schedule.runs()
    ]
    assert rows[0]["role"] == "warmup"
    row = rows[1]
    assert (row["status"], row["wall_s"], row["cpu_s"]) == ("ok", "1.5", "20.0")
    assert (row["max_rss_mb"], row["io_in_mb"], row["page_cache_start_mb"]) == ("NA", "0.25", "7")
    assert (row["process_s"], row["index_read_s"]) == ("12.34", "0.5")
    assert (row["primary_count"], row["anchor_ref"], row["sample"]) == ("1", "v190", "wgs-20M")
    status = json.loads((out / "status.json").read_text())
    assert (status["rounds_planned"], status["rounds_done"], status["short"]) == (2, 2, {})
    provenance = json.loads((out / "provenance.json").read_text())
    assert set(provenance["binaries"]) == {"bwa", "bwa-mem3.v180", "bwa-mem3.v190"}
    versions = [provenance["binaries"][name]["version"] for name in ("bwa", "bwa-mem3.v190")]
    assert versions == ["Version: 0.7", "bwa-mem3.v190 1.0"]
    counted = [line for line in calls.read_text().splitlines() if line.startswith("samtools")]
    assert len(counted) == len(rows)
    assert all(" -F 0x900 " in line for line in counted)
    assert provenance["anchor_sha256"] == provenance["binaries"]["bwa-mem3.v190"]["sha256"]
    phases = [json.loads(line)["phase"] for line in (out / "host-probe.jsonl").open()]
    assert phases == ["pre", "round-1", "round-2", "post"]
    assert len((out / "meminfo.jsonl").read_text().splitlines()) == len(phases)
    with tarfile.open(out / "runtime-profiles.tar.gz") as archive:
        names = archive.getnames()
    assert any(name.endswith(".stderr.log") for name in names)
    assert not any(name.endswith(".bam.raw") for name in names)


def test_each_arm_reads_its_own_index_first_and_switches_clear_memory(
    tmp_path: Path, calls: Path
) -> None:
    _run(tmp_path, _settings(tmp_path), _schedule(("bwa",), rounds=1))
    log = [line for line in calls.read_text().splitlines() if "bam.raw" not in line]
    reads = f"{tmp_path}/r1.fq.gz {tmp_path}/r2.fq.gz"
    dense = f"cat dense/ref.fa.0123 dense/ref.fa.bwt.2bit.64 dense/ref.fa.pac {reads}"
    bwa = f"cat stock/ref.fa.bwt stock/ref.fa.sa stock/ref.fa.pac {reads}"
    anchor = f"bwa-mem3.v190 mem -t 16 -K 160000000 --bam=0 -o - dense/ref.fa {reads}"
    clear = "dd if=/dev/zero of=/dev/null bs=40000M count=1 iflag=fullblock"
    assert log == [
        *[dense, dense, f"{anchor} lockstep=unset"],
        *[dense, dense, f"{anchor} lockstep=unset"],
        clear,
        *[bwa, bwa, f"bwa mem -t 16 -K 160000000 stock/ref.fa {reads} lockstep=unset"],
        clear,
        *[dense, dense, f"{anchor} lockstep=unset"],
    ]


def test_a_failing_arm_is_recorded_and_the_rest_still_run(
    tmp_path: Path, calls: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAIL_BINARY", "bwa-mem3.v180")
    out = _run(tmp_path, _settings(tmp_path), _schedule(("bwa",), ("v180",)))
    rows = _rows(out / "arena.tsv")
    failed = [row for row in rows if row["status"] == "failed"]
    assert [row["label"] for row in failed] == ["v180", "v180"]
    assert {row["wall_s"] for row in failed} == {"NA"}
    assert Counter(row["label"] for row in rows)["bwa"] == 2  # noqa: PLR2004 -- both rounds
    assert json.loads((out / "status.json").read_text())["short"] == {"v180": 0}


def test_an_arm_that_loses_reads_fails(
    tmp_path: Path, calls: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    aligner = tmp_path / "bin" / "bwa-mem3.v190"
    aligner.write_text(aligner.read_text() + "echo second\n")
    bwa = tmp_path / "bin" / "bwa"
    bwa.write_text(bwa.read_text() + "echo second\n")
    out = _run(tmp_path, _settings(tmp_path), _schedule(("bwa",), ("v180",)))
    rows = {row["label"]: row for row in _rows(out / "arena.tsv")}
    assert (rows["bwa"]["status"], rows["bwa"]["primary_count"]) == ("ok", "2")
    assert (rows["v180"]["status"], rows["v180"]["primary_count"]) == ("failed", "1")
    assert json.loads((out / "status.json").read_text())["short"] == {"v180": 0}


def test_arms_beside_a_failed_anchor_run_are_reported_short(tmp_path: Path, calls: Path) -> None:
    anchor = tmp_path / "bin" / "bwa-mem3.v190"
    lines = anchor.read_text().split("\n")
    count = f'n=$(cat "{tmp_path}/n" 2>/dev/null || echo 0); echo $((n + 1)) > "{tmp_path}/n"'
    # Runs: warmup, round 1's anchor, round 2's (which fails), the closing one.
    lines[4:4] = [count, '[ "$n" = 2 ] && exit 3']
    anchor.write_text("\n".join(lines))
    out = _run(tmp_path, _settings(tmp_path), _schedule(("bwa",), rounds=2))
    status = json.loads((out / "status.json").read_text())
    assert (status["short"], status["failed_anchor_runs"]) == ({"bwa": 0}, 1)


def test_an_arm_that_writes_no_alignments_fails(
    tmp_path: Path, calls: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "bin" / "minibwa").write_text("#!/bin/bash\nexit 0\n")
    out = _run(tmp_path, _settings(tmp_path), _schedule(("minibwa",), rounds=1))
    statuses = {row["label"]: row["status"] for row in _rows(out / "arena.tsv")}
    assert statuses == {"v190": "ok", "minibwa": "failed"}


def test_a_failing_anchor_ends_the_job_at_once(
    tmp_path: Path, calls: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAIL_BINARY", "bwa-mem3.v190")
    with pytest.raises(RuntimeError, match="v190 failed its warmup"):
        _run(tmp_path, _settings(tmp_path), _schedule(("bwa",)))
    assert len(_rows(tmp_path / "out" / "arena.tsv")) == 1


@pytest.fixture
def slow_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """A clock on which every run takes 100 s and nothing else takes any time."""
    now = [0.0]
    execute = AnchorJobRunner.execute

    def slow(self: AnchorJobRunner, run: AnchorRun, *, keep: bool) -> dict[str, object]:
        now[0] += 100
        return execute(self, run, keep=keep)

    monkeypatch.setattr(arena_anchor_job, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(arena_anchor_job, "seconds_since_container_start", lambda: None)
    monkeypatch.setattr(AnchorJobRunner, "execute", slow)


def test_a_job_out_of_time_stops_between_rounds_and_closes_with_the_anchor(
    tmp_path: Path, calls: Path, slow_runs: None
) -> None:
    settings = _settings(tmp_path, stop_seconds=500)
    out = _run(tmp_path, settings, _schedule(("bwa",), rounds=3))
    rows = _rows(out / "arena.tsv")
    assert [(row["rep"], row["role"]) for row in rows] == [
        ("0", "warmup"),
        ("1", "anchor"),
        ("1", "arm"),
        ("2", "anchor"),
    ]
    status = json.loads((out / "status.json").read_text())
    assert (status["rounds_done"], status["short"]) == (1, {"bwa": 1})


@pytest.mark.parametrize(
    ("stop_seconds", "rounds"), [(300, 0), (400, 1), (500, 1), (600, 2), (800, 3)]
)
def test_no_round_starts_that_would_end_too_late(
    tmp_path: Path, calls: Path, slow_runs: None, stop_seconds: float, rounds: int
) -> None:
    """The warmup ends at 100 s, rounds at 300, 500 and 700. A round is expected to take
    1.1 times as long as the longest so far, or as the plan says for the first: 220 s."""
    settings = _settings(tmp_path, stop_seconds=stop_seconds, round_seconds=200)
    out = _run(tmp_path, settings, _schedule(("bwa",), rounds=3))
    assert json.loads((out / "status.json").read_text())["rounds_done"] == rounds


def test_a_job_with_no_time_for_a_round_still_finishes(
    tmp_path: Path, calls: Path, slow_runs: None
) -> None:
    out = _run(tmp_path, _settings(tmp_path, stop_seconds=0), _schedule(("bwa",)))
    assert [row["role"] for row in _rows(out / "arena.tsv")] == ["warmup"]
    status = json.loads((out / "status.json").read_text())
    assert (status["rounds_done"], status["short"]) == (0, {"bwa": 0})
    assert (out / "runtime-profiles.tar.gz").is_file()


@pytest.mark.parametrize(("stop_seconds", "rounds"), [(1e9, 2), (800, 1)])
def test_a_job_with_checks_repeats_the_closing_anchor_after_an_index_switch(
    tmp_path: Path, calls: Path, slow_runs: None, stop_seconds: float, rounds: int
) -> None:
    schedule = _schedule(("bwa",), checks=True)
    out = _run(tmp_path, _settings(tmp_path, stop_seconds=stop_seconds), schedule)
    rows = _rows(out / "arena.tsv")
    closing = [(row["role"], row["position"]) for row in rows if row["rep"] == str(rounds + 1)]
    assert closing == [("anchor", "1"), ("anchor-repeat", "2")]
    status = json.loads((out / "status.json").read_text())
    assert status["rounds_done"] == rounds
    assert set(status["short"].values()) == ({rounds} if rounds == 1 else set())


def test_start_time_is_read_past_a_process_name_with_spaces() -> None:
    fields = " ".join(str(n) for n in range(4, 53))
    assert start_ticks(f"1 (a (b) c) S {fields}") == 22  # noqa: PLR2004 -- field 22


def test_partial_tables_go_beside_the_outputs() -> None:
    assert partial_prefix("s3://b/runs/x/", "arena/job") == "s3://b/runs/x/arena/job/partial"
    assert partial_prefix(None, "arena/job") == partial_prefix("fs://x", "arena/job") == ""


def test_kernel_counters_are_recorded_as_increases(
    tmp_path: Path, calls: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    faults = iter(range(0, 1000, 5))

    def counters(path: str) -> dict[str, int]:
        return {"pgmajfault": next(faults)} if path == "/proc/vmstat" else {}

    monkeypatch.setattr(arena_anchor_job, "read_counters", counters)
    out = _run(tmp_path, _settings(tmp_path), _schedule(("bwa",), rounds=1))
    assert {row["pgmajfault"] for row in _rows(out / "arena.tsv")} == {"5"}


def test_a_lost_repeat_of_the_anchor_is_reported_short(tmp_path: Path) -> None:
    schedule = _schedule(("bwa",), checks=True)
    out = tmp_path / "out"
    out.mkdir()
    runner = AnchorJobRunner(_settings(tmp_path), schedule, out)
    runner.rows = [
        {"role": run.role, "label": run.arm.label, "status": "ok"} for run in schedule.runs()
    ]
    runner.rows[-1]["status"] = "failed"
    assert runner.rows[-1]["role"] == "anchor-repeat"
    runner.write_status(2)
    assert json.loads((out / "status.json").read_text())["short"] == {"anchor-repeat": 1}


def test_other_indexes_leave_the_page_cache_before_an_index_switch(
    tmp_path: Path, calls: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def dropped(path: Path) -> None:
        with calls.open("a") as handle:
            handle.write(f"drop {path}\n")

    monkeypatch.setattr(arena_anchor_job, "drop_from_page_cache", dropped)
    # bwa and v120 share one file, which a switch between them must keep.
    schedule = _schedule(("bwa",), ("minibwa",), ("v120",), ("v180",))
    _run(tmp_path, _settings(tmp_path), schedule)
    lines = calls.read_text().splitlines()
    runs = [run.arm for run in schedule.runs()]
    indexes = [set(index_files(arm, "stock/ref.fa", "dense/ref.fa")) for arm in runs]
    steps: list[list[str]] = [[]]
    for line in lines:
        steps[-1].append(line)
        if line.startswith("samtools"):
            steps.append([])
    assert len(steps) == len(runs) + 1
    previous: set[str] = set()
    for step, index in zip(steps, indexes, strict=False):
        drops = {line.removeprefix("drop ") for line in step if line.startswith("drop ")}
        assert drops == (set() if index == previous else set().union(*indexes) - index)
        # The other indexes go first, then memory is filled, then the new index is read.
        kinds = list(dict.fromkeys(line.split()[0] for line in step))
        expected = ["cat"] if index == previous else ["drop", "dd", "cat"] if previous else ["drop"]
        assert kinds[: len(expected)] == expected
        previous = index


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_a_dropped_file_is_written_back_first_and_left_alone_off_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    done: list[tuple[object, ...]] = []
    monkeypatch.setattr(arena_anchor_job.sys, "platform", platform)
    monkeypatch.setattr(os, "POSIX_FADV_DONTNEED", 4, raising=False)
    monkeypatch.setattr(os, "fsync", lambda fd: done.append(("fsync", os.fstat(fd).st_ino)))
    monkeypatch.setattr(
        os,
        "posix_fadvise",
        lambda fd, *args: done.append(("fadvise", os.fstat(fd).st_ino, *args)),
        raising=False,
    )
    path = tmp_path / "index"
    path.write_text("index")
    drop_from_page_cache(path)
    inode = path.stat().st_ino
    expected = [("fsync", inode), ("fadvise", inode, 0, 0, 4)]
    assert done == (expected if platform == "linux" else [])
    assert path.read_text() == "index"


@pytest.mark.parametrize("exists", [True, False])
def test_a_file_that_cannot_be_dropped_is_only_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exists: bool,
) -> None:
    def refuse(*_: object) -> None:
        raise OSError("refused")

    monkeypatch.setattr(arena_anchor_job.sys, "platform", "linux")
    monkeypatch.setattr(os, "POSIX_FADV_DONTNEED", 4, raising=False)
    monkeypatch.setattr(os, "posix_fadvise", refuse, raising=False)
    path = tmp_path / "index"
    if exists:
        path.write_text("index")
    drop_from_page_cache(path)
    captured = capsys.readouterr()
    assert "WARNING: could not write back" in captured.out + captured.err


def test_time_before_the_program_started_counts_towards_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(arena_anchor_job, "seconds_since_container_start", lambda: 500.0)
    runner = AnchorJobRunner(_settings(tmp_path), _schedule(("bwa",)), tmp_path / "out")
    assert 500 <= runner.elapsed() < 510  # noqa: PLR2004


def test_each_round_is_saved_under_its_own_attempt(tmp_path: Path, calls: Path) -> None:
    _run(tmp_path, _settings(tmp_path), _schedule(("bwa",)))
    saved = tmp_path / "s3" / "bucket" / "job"
    table = saved / "partial" / "job-1-2" / "arena.tsv"
    assert [row["rep"] for row in _rows(table)] == ["0", "1", "1", "2", "2", "3"]
    assert observed_rounds(tmp_path / "s3" / "bucket") == {"job": {"bwa": 2}}


def test_a_failed_save_does_not_stop_the_job(
    tmp_path: Path, calls: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_FAILS", "1")
    out = _run(tmp_path, _settings(tmp_path), _schedule(("bwa",)))
    assert json.loads((out / "status.json").read_text())["short"] == {}


@pytest.mark.parametrize(
    ("records", "result"), [(("same", "same"), "identical"), (("one", "two"), "different")]
)
def test_pairs_are_compared_on_the_last_round(
    tmp_path: Path, calls: Path, records: tuple[str, str], result: str
) -> None:
    for name, record in zip(("bwa-mem2.fg-labs", "bwa-mem3.v190"), records, strict=True):
        path = tmp_path / "bin" / name
        path.write_text(path.read_text().replace("${RECORDS:-alignment}", record))
    pair = ("fg-labs-default", "v190")
    out = _run(tmp_path, _settings(tmp_path, pairs=(pair,)), _schedule(pair, ("bwa",)))
    (entry,) = json.loads((out / "identity.json").read_text())
    assert (entry["new"], entry["previous"], entry["result"]) == (*pair, result)
    assert not list(out.glob("keep.*"))


def test_kept_alignments_leave_the_page_cache(
    tmp_path: Path, calls: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dropped: list[str] = []
    monkeypatch.setattr(
        arena_anchor_job, "drop_from_page_cache", lambda path: dropped.append(path.name)
    )
    pair = ("fg-labs-default", "v190")
    _run(tmp_path, _settings(tmp_path, pairs=(pair,)), _schedule(pair))
    kept = sorted(name for name in dropped if name.startswith("keep."))
    assert kept == sorted(f"keep.{label}.bam" for label in pair)


def test_a_pair_whose_last_round_never_ran_is_not_compared(
    tmp_path: Path, calls: Path, slow_runs: None
) -> None:
    pair = ("fg-labs-default", "v190")
    settings = _settings(tmp_path, pairs=(pair,), stop_seconds=500)
    out = _run(tmp_path, settings, _schedule(pair))
    assert json.loads((out / "identity.json").read_text())[0]["result"] == "not-compared"


def test_a_null_arm_writes_nothing_and_still_passes(tmp_path: Path, calls: Path) -> None:
    out = _run(tmp_path, _settings(tmp_path), _schedule(("bwa",), checks=True))
    rows = {row["label"]: row for row in _rows(out / "arena.tsv")}
    assert rows["v190-fast-null"]["status"] == "ok"
    assert rows["v190-fast-null"]["primary_count"] == "NA"
    assert rows["v190-fast"]["primary_count"] == "1"


@pytest.mark.parametrize("script", ["sleep 5", "echo oops; exit 2"])
def test_a_comparison_that_cannot_finish_is_an_error(
    tmp_path: Path, calls: Path, monkeypatch: pytest.MonkeyPatch, script: str
) -> None:
    (tmp_path / "bin" / "fgumi").write_text(f"#!/bin/bash\nexec 2>&1; {script}\n")
    monkeypatch.setattr(arena_anchor_job, "IDENTITY_TIMEOUT_SECONDS", 1)
    assert compare_bams(tmp_path / "a", tmp_path / "b")["result"] == "error"


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        (
            "v190-fast",
            "bwa-mem3.v190 mem -t 16 -K 1 --fast --bam=0 -o - DENSE R 2> ERR | cat > OUT",
        ),
        (
            "v190-fast-null",
            "bwa-mem3.v190 mem -t 16 -K 1 --fast --bam=0 -o - DENSE R 2> ERR | cat > /dev/null",
        ),
        ("v040", "bwa-mem3.v040 mem -t 16 -K 1 --bam=0 -o - STOCK R 2> ERR | cat > OUT"),
        (
            "bwa-mem2-upstream",
            "bwa-mem2.upstream mem -t 16 -K 1 STOCK R 2> ERR "
            "| samtools view -@4 -u -o - - | cat > OUT",
        ),
        (
            "minibwa",
            "minibwa map -t 16 -x sr STOCK R 2> ERR | samtools view -@4 -u -o - - | cat > OUT",
        ),
    ],
)
def test_each_arm_runs_its_own_command(tmp_path: Path, label: str, expected: str) -> None:
    settings = _settings(tmp_path, ref="STOCK", dense_ref="DENSE", fastqs=("R",), mem_flags="-K 1")
    settings = replace(settings, minibwa_flags="-x sr")
    command = arm_command(LADDER.arm(label), settings, Path("OUT"), Path("ERR"))
    assert command == f"set -o pipefail; {expected}"


def test_arms_on_the_stock_index_and_minibwa_read_their_own_files() -> None:
    assert index_files(LADDER.arm("v040"), "s", "d") == ["s.0123", "s.bwt.2bit.64", "s.pac"]
    assert index_files(LADDER.arm("minibwa"), "s", "d") == ["s.l2b", "s.mbw"]


def test_commands_quote_paths_and_fail_with_the_aligner(tmp_path: Path) -> None:
    settings = _settings(tmp_path, ref="my ref/a.fa")
    command = arm_command(LADDER.arm("bwa"), settings, tmp_path / "o ut", tmp_path / "e rr")
    assert "'my ref/a.fa'" in command
    assert command.endswith(f"| samtools view -@4 -u -o - - | cat > '{tmp_path}/o ut'")
    failing = command.replace("bwa mem", "false", 1)
    result = subprocess.run(["bash", "-c", failing], check=False, capture_output=True)  # noqa: S603, S607
    assert result.returncode != 0
