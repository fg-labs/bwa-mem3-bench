"""Run one anchored arena job: `python -m bwa_mem3_bench.arena_anchor_job`.

`align_arena_anchor` (workflow/rules/arena_anchor.smk) calls this on the Batch worker
once Snakemake has fetched the indexes and reads. It runs the job's schedule one
alignment at a time and writes, in the output directory:

- `arena.tsv`: one row per run.
- `status.json`: rounds done, and any arm short of rounds.
- `provenance.json`: each binary's sha256 and version, and the settings.
- `identity.json`: whether the two releases of a pair wrote identical alignments.
- `host-probe.jsonl`, `meminfo.jsonl`, `runtime-profiles.tar.gz`: diagnostics.

Each run is timed the way the 5M arena times it (arena.smk's module docstring has the
reasons): untimed reads of the arm's index first, `tricorder` around the command, and
output through a pipe. A run that fails is recorded and the job goes on, except for the
warmup, without which nothing after it could be used. A run whose output holds another
number of reads than the warmup's has failed too: every arm aligns the same reads.

Unlike the 5M arena, the other indexes are dropped from the page cache before the warmup
and at every index switch (`AnchorJobRunner.load_index`).

The SMEM lockstep width is left at each build's own default. The 5M arena pins it for
every build from a probe of the candidate; here that would make the anchor's speed
depend on which candidate shared its job.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, TextIO

import defopt

from bwa_mem3_bench.arena_anchor import (
    ROLE_ANCHOR,
    ROLE_ARM,
    ROLE_REPEAT,
    STATUS_FAILED,
    STATUS_OK,
    AnchorArm,
    AnchorRun,
    AnchorSchedule,
    completed_rounds,
    index_files,
)
from bwa_mem3_bench.arena_arms import WRITER_SAM
from bwa_mem3_bench.storage.ingest import parse_bwa_stderr

NA = "NA"

# The first 18 are `align_arena`'s columns, in its order.
COLUMNS = (
    "label",
    "mode",
    "rep",
    "wall_s",
    "cpu_s",
    "max_rss_mb",
    "process_s",
    "block",
    "position",
    "writer",
    "index_read_s",
    "io_in_mb",
    "page_cache_start_mb",
    "thp_fault_fallback",
    "compact_stall",
    "pgmajfault",
    "memfree_mb",
    "anon_huge_mb",
    "role",
    "status",
    "sample",
    "job",
    "anchor_ref",
    "prewarm_s",
    "primary_count",
)
# COLUMNS name -> tricorder's timing.tsv column.
_TIMING_COLUMNS = {
    "wall_s": "s",
    "cpu_s": "cpu_time",
    "max_rss_mb": "max_rss",
    "io_in_mb": "io_in",
    "page_cache_start_mb": "page_cache_start",
}
_VMSTAT_COLUMNS = ("thp_fault_fallback", "compact_stall", "pgmajfault")

ROUND_MARGIN = 1.1
"""The next round is expected to take this many times the longest one so far,
or as the plan says for the first."""
COPY_TIMEOUT_SECONDS = 120
IDENTITY_TIMEOUT_SECONDS = 600


@dataclass(frozen=True)
class JobSettings:
    """What a job needs besides its schedule. Flags are shell fragments.

    :param ref: the stock reference prefix; `dense_ref` is the densified copy's.
    :param pairs: (new, previous) labels whose alignments are compared at the end.
    :param round_seconds: how long the plan expects a round to take.
    :param stop_seconds: start no round expected to end later than this, counted from
        the start of the container.
    :param partial_uri: S3 prefix for a copy of the table after each round; "" for none.
    """

    campaign: str
    job: str
    sample: str
    ref: str
    dense_ref: str
    fastqs: tuple[str, ...]
    threads: int
    mem_flags: str
    minibwa_flags: str
    prewarm_passes: int
    balloon_mb: int
    probe_seconds: float
    round_probe_seconds: float
    round_seconds: float
    stop_seconds: float
    partial_uri: str
    pairs: tuple[tuple[str, str], ...]


def dump_job(settings: JobSettings, schedule: AnchorSchedule) -> str:
    """The job as JSON for the rule's command line; `load_job` reads it back."""
    return json.dumps({"settings": asdict(settings), "schedule": asdict(schedule)})


def load_job(text: str) -> tuple[JobSettings, AnchorSchedule]:
    """Parse `dump_job`'s JSON."""
    raw = json.loads(text)
    settings = raw["settings"]
    settings["fastqs"] = tuple(settings["fastqs"])
    settings["pairs"] = tuple((new, previous) for new, previous in settings["pairs"])
    return JobSettings(**settings), AnchorSchedule(
        anchor=AnchorArm(**raw["schedule"]["anchor"]),
        rounds=tuple(
            tuple(AnchorRun(**{**run, "arm": AnchorArm(**run["arm"])}) for run in runs)
            for runs in raw["schedule"]["rounds"]
        ),
        checks=raw["schedule"]["checks"],
    )


def arm_command(arm: AnchorArm, settings: JobSettings, out: Path, stderr: Path) -> str:
    """The shell pipeline that is timed for one run."""
    q = shlex.quote
    ref = q(settings.dense_ref if arm.dense else settings.ref)
    reads = " ".join(q(fastq) for fastq in settings.fastqs)
    if arm.binary == "minibwa":
        aligner = f"minibwa map -t {settings.threads} {settings.minibwa_flags} {ref} {reads}"
    else:
        fast = "--fast " if arm.mode == "fast" else ""
        bam = "" if arm.writer == WRITER_SAM else "--bam=0 -o - "
        aligner = (
            f"{q(arm.binary)} mem -t {settings.threads} {settings.mem_flags} "
            f"{fast}{bam}{ref} {reads}"
        )
    to_bam = "samtools view -@4 -u -o - - | " if arm.writer == WRITER_SAM else ""
    sink = "/dev/null" if arm.null_sink else q(str(out))
    return f"set -o pipefail; {aligner} 2> {q(str(stderr))} | {to_bam}cat > {sink}"


def seconds_since_container_start() -> float | None:
    """Age of the container's first process, which Batch's time limit counts from.

    Time spent fetching inputs before this program started is included. None where
    /proc cannot say.
    """
    try:
        uptime = float(Path("/proc/uptime").read_text().split()[0])
        return uptime - start_ticks(Path("/proc/1/stat").read_text()) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None


def start_ticks(stat: str) -> int:
    """When a process started, in clock ticks since boot, from its /proc/<pid>/stat."""
    # Field 22; the fields after the parenthesised name begin at 3.
    return int(stat.rsplit(")", 1)[1].split()[19])


def partial_prefix(storage_prefix: str | None, job_dir: str) -> str:
    """Where a job saves its table after each round: beside its final outputs.

    :param storage_prefix: what Snakemake puts before the rule's outputs.
    :return: "" if that is not S3, where the finished table needs no such copy.
    """
    prefix = (storage_prefix or "").rstrip("/")
    return f"{prefix}/{job_dir}/partial" if prefix.startswith("s3://") else ""


def sha256(path: Path) -> str:
    """The file's SHA-256, in hex."""
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def drop_from_page_cache(path: Path) -> None:
    """Free the memory holding Linux's cached copy of a file; the file is untouched.

    Written back first, as only clean pages can be dropped. Does nothing off Linux.
    """
    if sys.platform != "linux":
        return
    try:
        with path.open("rb") as handle:
            os.fsync(handle.fileno())
            os.posix_fadvise(handle.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    except OSError as exc:
        log(f"WARNING: could not write back {path} and drop it from cache: {exc}")


class AnchorJobRunner:
    """Runs one job's schedule and writes its outputs into `out_dir`."""

    def __init__(self, settings: JobSettings, schedule: AnchorSchedule, out_dir: Path) -> None:
        self.settings = settings
        self.schedule = schedule
        self.out_dir = out_dir
        self.runs_dir = out_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.table_path = out_dir / "arena.tsv"
        self.loaded_family: str | None = None
        self.rows: list[dict[str, Any]] = []
        self.expected_count: int | None = None
        self.started = time.monotonic() - (seconds_since_container_start() or 0.0)

    def elapsed(self) -> float:
        """Seconds since the container started."""
        return time.monotonic() - self.started

    def run(self) -> None:
        """Run the whole job.

        :raises RuntimeError: if the warmup run fails.
        """
        os.environ.pop("BWA3_SMEM_LOCKSTEP_N", None)
        os.environ.pop("BWA3_SMEM_LOCKSTEP_PROBE", None)
        self.write_provenance()
        planned = len(self.schedule.rounds)
        done = 0
        with (
            self.table_path.open("w", newline="") as table,
            (self.out_dir / "host-probe.jsonl").open("w") as probes,
            (self.out_dir / "meminfo.jsonl").open("w") as meminfo,
        ):
            writer = csv.DictWriter(table, COLUMNS, delimiter="\t", lineterminator="\n")
            writer.writeheader()

            def execute(run: AnchorRun, *, keep: bool = False) -> bool:
                row = self.execute(run, keep=keep)
                self.rows.append(row)
                writer.writerow(row)
                table.flush()
                return bool(row["status"] == STATUS_OK)

            self.probe("pre", self.settings.probe_seconds, probes, meminfo)
            if not execute(self.schedule.warmup):
                raise RuntimeError(
                    f"the anchor {self.schedule.anchor.label} failed its warmup run; "
                    f"see {self.runs_dir}"
                )
            longest = 0.0
            planned_round = self.settings.round_seconds
            for number, runs in enumerate(self.schedule.rounds, start=1):
                expected_end = self.elapsed() + (longest or planned_round) * ROUND_MARGIN
                if expected_end > self.settings.stop_seconds:
                    log(f"WARNING: stopping after round {done} of {planned}: out of time")
                    break
                begun = time.monotonic()
                phase = f"round-{number}"
                self.probe(phase, self.settings.round_probe_seconds, probes, meminfo)
                for run in runs:
                    execute(run, keep=number == planned)
                done = number
                longest = max(longest, time.monotonic() - begun)
                self.save_partial()
            for run in self.schedule.closing(done):
                execute(run)
            self.save_partial()
            self.probe("post", self.settings.probe_seconds, probes, meminfo)
        self.write_status(done)
        self.compare_pairs()
        with tarfile.open(self.out_dir / "runtime-profiles.tar.gz", "w:gz") as archive:
            archive.add(self.runs_dir, arcname="runs")

    def execute(self, run: AnchorRun, *, keep: bool) -> dict[str, Any]:
        """Prepare the page cache, time one run, and return its table row.

        :param keep: keep the run's alignments if they are to be compared.
        """
        arm = run.arm
        prewarm_seconds = self.load_index(arm)
        stem = self.runs_dir / f"{arm.label}.{run.role}.round{run.round}.{run.position}"
        bam, timing, stderr = (
            stem.with_name(f"{stem.name}.{suffix}")
            for suffix in ("bam.raw", "timing.tsv", "stderr.log")
        )
        before = read_counters("/proc/vmstat")
        memory = read_counters("/proc/meminfo")
        result = subprocess.run(  # noqa: S603 -- arm_command quotes every path
            [  # noqa: S607 -- PATH lookup is what the image provides
                "tricorder",
                "--interval",
                "0.1",
                "--out",
                str(timing),
                "--trace",
                str(stem.with_name(f"{stem.name}.trace.tsv")),
                "--",
                "bash",
                "-c",
                arm_command(arm, self.settings, bam, stderr),
            ],
            check=False,
        )
        after = read_counters("/proc/vmstat")
        count: int | None = None
        ok = result.returncode == 0
        if ok and not arm.null_sink:
            count = self.primary_count(bam)
            if self.expected_count is None:
                self.expected_count = count
            ok = bool(count) and count == self.expected_count

        row: dict[str, Any] = dict.fromkeys(COLUMNS, NA)
        row.update(
            label=arm.label,
            mode=arm.mode,
            rep=run.round,
            block=arm.family,
            position=run.position,
            writer=arm.writer,
            role=run.role,
            status=STATUS_OK if ok else STATUS_FAILED,
            sample=self.settings.sample,
            job=self.settings.job,
            anchor_ref=self.schedule.anchor.label,
            prewarm_s=f"{prewarm_seconds:.1f}",
            primary_count=NA if count is None else count,
            memfree_mb=megabytes(memory, "MemFree"),
            anon_huge_mb=megabytes(memory, "AnonHugePages"),
        )
        for name in _VMSTAT_COLUMNS:
            if name in before and name in after:
                row[name] = after[name] - before[name]
        if ok:
            measured = read_timing(timing)
            row.update({name: measured.get(source, NA) for name, source in _TIMING_COLUMNS.items()})
            process, index_read = parse_bwa_stderr(stderr)
            row["process_s"] = NA if process is None else process
            row["index_read_s"] = NA if index_read is None else index_read
        else:
            log(
                f"WARNING: {stem.name} failed (exit {result.returncode}, {count} primary "
                f"records, expected {self.expected_count})"
            )
            if stderr.is_file():
                log("\n".join(stderr.read_text(errors="replace").splitlines()[-20:]))
        log(
            f"RESULT: round={run.round} role={run.role} label={arm.label} status={row['status']} "
            f"wall_s={row['wall_s']} process_s={row['process_s']} elapsed_s={self.elapsed():.0f}"
        )
        if ok and keep and run.role == ROLE_ARM and self.is_compared(arm.label):
            self.keep_bam(bam, arm.label)
        bam.unlink(missing_ok=True)
        return row

    def load_index(self, arm: AnchorArm) -> float:
        """Read the arm's index and the reads into the page cache; the seconds it took.

        When the index differs from the last run's, every other index is dropped from the
        page cache first. Then memory is filled and freed, to leave it in large blocks for
        huge pages. That step alone leaves some of the old index behind, and on a 64 GB
        host the run then has too little free memory: it reclaims pages while it is timed,
        and gets fewer huge pages.
        """
        begun = time.monotonic()
        files = self.index_files(arm)
        if self.loaded_family != arm.family:
            scheduled = {file for run in self.schedule.runs() for file in self.index_files(run.arm)}
            for file in sorted(scheduled - set(files)):
                drop_from_page_cache(Path(file))
        if self.loaded_family not in (None, arm.family) and self.settings.balloon_mb:
            subprocess.run(  # noqa: S603 -- fixed args
                [  # noqa: S607
                    "dd",
                    "if=/dev/zero",
                    "of=/dev/null",
                    f"bs={self.settings.balloon_mb}M",
                    "count=1",
                    "iflag=fullblock",
                ],
                check=False,
                capture_output=True,
            )
        self.loaded_family = arm.family
        for _ in range(self.settings.prewarm_passes):
            subprocess.run(  # noqa: S603 -- fixed args
                ["cat", *files, *self.settings.fastqs],  # noqa: S607
                check=False,
                stdout=subprocess.DEVNULL,
            )
        return time.monotonic() - begun

    def index_files(self, arm: AnchorArm) -> list[str]:
        """The index files the arm reads."""
        return index_files(arm, self.settings.ref, self.settings.dense_ref)

    def primary_count(self, bam: Path) -> int | None:
        """Primary records in `bam`, or None if it cannot be read."""
        result = subprocess.run(  # noqa: S603 -- fixed args
            [  # noqa: S607
                "samtools",
                "view",
                "-@",
                str(self.settings.threads),
                "-c",
                "-F",
                "0x900",
                str(bam),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        text = result.stdout.strip()
        return int(text) if result.returncode == 0 and text.isdecimal() else None

    def is_compared(self, label: str) -> bool:
        """Whether the label's alignments are compared at the end of the job."""
        return any(label in pair for pair in self.settings.pairs)

    def kept_bam(self, label: str) -> Path:
        """Where a compared arm's alignments are kept."""
        return self.out_dir / f"keep.{label}.bam"

    def keep_bam(self, bam: Path, label: str) -> None:
        """Keep a run's alignments on disk, out of the page cache the next run needs.

        A failure to write them back is only logged: it must not end a job whose timings
        are good.
        """
        kept = self.kept_bam(label)
        bam.replace(kept)
        drop_from_page_cache(kept)

    def probe(self, phase: str, seconds: float, probes: TextIO, meminfo: TextIO) -> None:
        """Record the host's memory speed and page-cache state."""
        result = subprocess.run(  # noqa: S603 -- fixed args
            ["emit-host-probe", phase, str(seconds)],  # noqa: S607
            check=True,
            stdout=subprocess.PIPE,
            text=True,
        )
        probes.write(result.stdout.rstrip("\n") + "\n")
        probes.flush()
        counters = read_counters("/proc/meminfo")
        fields = {
            f"{name.lower()}_kb": counters.get(name) for name in ("Cached", "Dirty", "Buffers")
        }
        meminfo.write(json.dumps({"phase": phase, **fields}) + "\n")
        meminfo.flush()

    def save_partial(self) -> None:
        """Copy the table to S3, so a job that dies keeps its finished rounds.

        Keyed by Batch job id: a retry must not overwrite what the first attempt saved.
        """
        if not self.settings.partial_uri:
            return
        attempt = os.environ.get("AWS_BATCH_JOB_ID", "local").replace(":", "-")
        attempt += f"-{os.environ.get('AWS_BATCH_JOB_ATTEMPT', '1')}"
        target = f"{self.settings.partial_uri}/{attempt}/arena.tsv"
        try:
            subprocess.run(  # noqa: S603 -- fixed args
                ["aws", "s3", "cp", "--only-show-errors", str(self.table_path), target],  # noqa: S607
                check=True,
                timeout=COPY_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log(f"WARNING: could not save partial results to {target}: {exc}")

    def write_provenance(self) -> None:
        """Record which binaries ran, and with what settings."""
        # bwa has no `version` command; its usage text has a "Version:" line.
        arms = {run.arm.binary: run.arm for run in self.schedule.runs()}
        binaries = {}
        for name in sorted(arms):
            path = shutil.which(name)
            if path is None:
                log(f"WARNING: {name} is not on PATH")
                continue
            version = subprocess.run(  # noqa: S603 -- a binary the image ships
                [path] if name == "bwa" else [path, "version"],
                check=False,
                capture_output=True,
                text=True,
            )
            lines = (version.stdout + version.stderr).strip().splitlines()
            if name == "bwa":
                lines = [line for line in lines if line.startswith("Version:")]
            binaries[name] = {
                "sha256": sha256(Path(path)),
                "version": "\n".join(lines)[:2000],
            }
        write_json(
            self.out_dir / "provenance.json",
            {
                "anchor": self.schedule.anchor.label,
                "anchor_sha256": binaries.get(self.schedule.anchor.binary, {}).get("sha256"),
                "binaries": binaries,
                "settings": asdict(self.settings),
            },
        )

    def write_status(self, rounds_done: int) -> None:
        """Record how much of the schedule ran, and what is short of usable rounds.

        That is arms, by label, and the repeated anchor of a job with checks.
        """
        planned = len(self.schedule.rounds)
        runs = self.schedule.runs()
        labels = {run.arm.label for run in runs if run.role == ROLE_ARM}
        labels |= {ROLE_REPEAT} & {run.role for run in runs}
        usable = completed_rounds(self.rows)
        short = {label: usable[label] for label in sorted(labels) if usable[label] < planned}
        failed_anchors = sum(
            row["role"] == ROLE_ANCHOR and row["status"] != STATUS_OK for row in self.rows
        )
        write_json(
            self.out_dir / "status.json",
            {
                "rounds_planned": planned,
                "rounds_done": rounds_done,
                "short": short,
                "failed_anchor_runs": failed_anchors,
                "elapsed_seconds": round(self.elapsed()),
            },
        )
        if short:
            log(f"WARNING: short of {planned} usable rounds: {short}")

    def compare_pairs(self) -> None:
        """Compare each pair's alignments; a difference is reported, never fatal."""
        results = []
        for new, previous in self.settings.pairs:
            bams = [self.kept_bam(label) for label in (new, previous)]
            outcome = {"new": new, "previous": previous, "result": "not-compared", "report": ""}
            if all(bam.is_file() for bam in bams):
                outcome.update(compare_bams(*bams))
            log(f"IDENTITY: {new} vs {previous}: {outcome['result']}")
            results.append(outcome)
            for bam in bams:
                bam.unlink(missing_ok=True)
        write_json(self.out_dir / "identity.json", results)


def compare_bams(new: Path, previous: Path) -> dict[str, str]:
    """`fgumi compare bams` on two files: identical, different, or error."""
    command = ["fgumi", "compare", "bams", str(new), str(previous)]
    command += ["--threads", "4", "--max-diffs", "20"]
    try:
        result = subprocess.run(  # noqa: S603 -- fixed args
            command,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=IDENTITY_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"result": "error", "report": str(exc)}
    verdict = next((line for line in result.stdout.splitlines() if "RESULT" in line), "")
    if result.returncode == 0 and "IDENTICAL" in verdict:
        outcome = "identical"
    else:
        outcome = "different" if verdict else "error"
    return {"result": outcome, "report": result.stdout[:20000]}


def read_counters(path: str) -> dict[str, int]:
    """The `name value` lines of a /proc file; empty where it does not exist."""
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return {}
    pairs = (line.replace(":", " ").split() for line in lines)
    return {
        fields[0]: int(fields[1]) for fields in pairs if len(fields) > 1 and fields[1].isdecimal()
    }


def megabytes(counters: Mapping[str, int], name: str) -> int | str:
    """A /proc/meminfo value in MB, or NA."""
    return round(counters[name] / 1024) if name in counters else NA


def read_timing(path: Path) -> dict[str, str]:
    """tricorder's one-row table, with its `-` (not measured) as NA."""
    with path.open(newline="") as handle:
        row = next(csv.DictReader(handle, delimiter="\t"))
    return {name: NA if value in ("-", "") else value for name, value in row.items()}


def write_json(path: Path, value: object) -> None:
    """Write `value` as indented JSON."""
    path.write_text(json.dumps(value, indent=2) + "\n")


def log(message: str) -> None:
    """Print to stderr, which Batch sends to CloudWatch as it is written."""
    print(message, file=sys.stderr, flush=True)


def main(*, job: str, out_dir: Path) -> None:
    """Run one anchored arena job.

    :param job: the job, as JSON from `dump_job`.
    :param out_dir: directory to write the outputs in.
    """
    AnchorJobRunner(*load_job(job), out_dir).run()


if __name__ == "__main__":
    defopt.run(main)
