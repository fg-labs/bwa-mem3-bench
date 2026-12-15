"""`aws` — job-inspection subcommands (list, describe, kill, logs)."""

from __future__ import annotations

import datetime as dt
import json
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, TypeVar

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError
from rich.console import Console
from rich.table import Table

from bwa_mem3_bench import REPO_ROOT, aws_config, golden_backfill
from bwa_mem3_bench.commands._run import run_cmd

_T = TypeVar("_T")

_cfg = aws_config.load()
_REGION = _cfg.region
_COORDINATOR_QUEUE = _cfg.coordinator_queue
_WORKER_QUEUES = _cfg.worker_queues
_ARENA_QUEUES = _cfg.arena_queues
_ALL_QUEUES = (_COORDINATOR_QUEUE, *_WORKER_QUEUES, *_ARENA_QUEUES)
_ACTIVE_STATES = ("SUBMITTED", "PENDING", "RUNNABLE", "STARTING", "RUNNING")
_TERMINAL_STATES = ("SUCCEEDED", "FAILED")
_ALL_STATES = (*_ACTIVE_STATES, *_TERMINAL_STATES)

_console = Console()


def _batch() -> Any:
    return boto3.client("batch", region_name=_REGION)


def _logs() -> Any:
    return boto3.client("logs", region_name=_REGION)


def _s3() -> Any:
    return boto3.client("s3", region_name=_REGION)


def _list_jobs(queue: str, status: str) -> list[dict[str, Any]]:
    client = _batch()
    out: list[dict[str, Any]] = []
    paginator = client.get_paginator("list_jobs")
    for page in paginator.paginate(jobQueue=queue, jobStatus=status):
        out.extend(page.get("jobSummaryList", []))
    return out


def _fmt_ts(ms: int | None) -> str:
    if not ms:
        return ""
    return dt.datetime.fromtimestamp(ms / 1000, tz=dt.UTC).strftime("%H:%M:%S")


def jobs(*, queue: str = "", status: str = "") -> None:
    """List Batch jobs across the project's queues.

    :param queue: Restrict to one queue (e.g. `bwa-mem3-bench-c8g`). Empty = all.
    :param status: Restrict to one status (e.g. `RUNNING`). Empty = all active.
    """
    queues = (queue,) if queue else _ALL_QUEUES
    statuses = (status,) if status else _ACTIVE_STATES

    rows: list[tuple[str, str, str, str, str]] = []
    for q in queues:
        for s in statuses:
            for j in _list_jobs(q, s):
                rows.append(
                    (
                        j["jobId"],
                        j["jobName"],
                        q.replace("bwa-mem3-bench-", ""),
                        s,
                        _fmt_ts(j.get("createdAt")),
                    )
                )

    if not rows:
        _console.print("[dim]no matching jobs[/dim]")
        return

    table = Table(title=f"Batch jobs ({len(rows)})")
    table.add_column("jobId")
    table.add_column("jobName")
    table.add_column("queue")
    table.add_column("status")
    table.add_column("createdAt", justify="right")
    for r in sorted(rows, key=lambda row: row[4]):
        table.add_row(*r)
    _console.print(table)


def describe(job_id: str) -> None:
    """Show full details for a single Batch job.

    :param job_id: Batch jobId.
    """
    resp = _batch().describe_jobs(jobs=[job_id])
    jobs_resp = resp.get("jobs") or []
    if not jobs_resp:
        _console.print(f"[red]no such job: {job_id}[/red]")
        sys.exit(1)
    j = jobs_resp[0]

    container = j.get("container") or {}
    attempts = j.get("attempts") or []

    table = Table(title=j.get("jobName", job_id), show_header=False)
    table.add_column("field", style="bold")
    table.add_column("value")
    table.add_row("jobId", j.get("jobId", ""))
    table.add_row("queue", (j.get("jobQueue") or "").split("/")[-1])
    table.add_row("jobDefinition", (j.get("jobDefinition") or "").split("/")[-1])
    table.add_row("status", j.get("status", ""))
    table.add_row("statusReason", j.get("statusReason", "") or "")
    table.add_row("created", _fmt_ts(j.get("createdAt")))
    table.add_row("started", _fmt_ts(j.get("startedAt")))
    table.add_row("stopped", _fmt_ts(j.get("stoppedAt")))
    table.add_row("vcpus", str(container.get("vcpus", "")))
    table.add_row("memoryMB", str(container.get("memory", "")))
    table.add_row("image", container.get("image", "") or "")
    table.add_row("exitCode", str(container.get("exitCode", "") or ""))
    table.add_row("exitReason", container.get("reason", "") or "")
    table.add_row("logStream", container.get("logStreamName", "") or "")
    table.add_row("attempts", str(len(attempts)))
    _console.print(table)

    env = container.get("environment") or []
    if env:
        t = Table(title="environment")
        t.add_column("name", style="bold")
        t.add_column("value")
        for e in env:
            t.add_row(e.get("name", ""), e.get("value", ""))
        _console.print(t)


def kill(*job_ids: str, reason: str = "user-terminated via bwa-mem3-bench aws kill") -> None:
    """Terminate (cancel or stop) one or more Batch jobs.

    :param job_ids: Batch jobIds to terminate.
    :param reason: Termination reason recorded on the job.
    """
    if not job_ids:
        _console.print("[red]no job IDs given[/red]")
        sys.exit(2)

    client = _batch()
    for jid in job_ids:
        try:
            client.terminate_job(jobId=jid, reason=reason)
            _console.print(f"[green]terminated[/green] {jid}")
        except ClientError as e:
            _console.print(f"[red]failed[/red] {jid}: {e}")


def kill_all(
    *, queue: str = "", reason: str = "bulk terminate via bwa-mem3-bench aws kill-all"
) -> None:
    """Terminate every active Batch job in the project's queues.

    :param queue: Restrict to one queue. Empty = all project queues.
    :param reason: Termination reason recorded on each job.
    """
    queues = (queue,) if queue else _ALL_QUEUES
    total = 0
    for q in queues:
        for s in _ACTIVE_STATES:
            for j in _list_jobs(q, s):
                kill(j["jobId"], reason=reason)
                total += 1
    _console.print(f"[bold]terminated {total} job(s)[/bold]")


def logs(job_id: str, *, tail: int = 100) -> None:
    """Fetch the last N lines of a job's CloudWatch log stream.

    :param job_id: Batch jobId.
    :param tail: Number of most-recent log lines to show. Default 100.
    """
    resp = _batch().describe_jobs(jobs=[job_id])
    jobs_resp = resp.get("jobs") or []
    if not jobs_resp:
        _console.print(f"[red]no such job: {job_id}[/red]")
        sys.exit(1)

    container = jobs_resp[0].get("container") or {}
    stream = container.get("logStreamName")
    if not stream:
        _console.print("[yellow]job has no log stream yet (not started?)[/yellow]")
        return

    resp = _logs().get_log_events(
        logGroupName="/aws/batch/job",
        logStreamName=stream,
        limit=tail,
        startFromHead=False,
    )
    events = resp.get("events") or []
    for e in events:
        ts = _fmt_ts(e.get("timestamp"))
        msg = e.get("message", "")
        print(f"[{ts}] {msg}")


def _account() -> str:
    return str(boto3.client("sts", region_name=_REGION).get_caller_identity()["Account"])


def setup(*, skip_bootstrap: bool = False, dry_run: bool = False) -> None:
    """One-shot CDK deploy: bootstrap + deploy --all. Run once per account.

    :param skip_bootstrap: skip `cdk bootstrap` (e.g. already bootstrapped).
    :param dry_run: print commands without executing.
    """
    if not skip_bootstrap:
        run_cmd(
            ["cdk", "bootstrap", f"aws://{_account()}/{_REGION}"],
            dry_run=dry_run,
            cwd=REPO_ROOT / "cdk",
        )
    run_cmd(
        ["cdk", "deploy", "--all", "--require-approval", "never"],
        dry_run=dry_run,
        cwd=REPO_ROOT / "cdk",
    )


def teardown(*, force: bool = False, dry_run: bool = False) -> None:
    """Destroy all CDK stacks. Destructive. Requires --force.

    :param force: must be set to True to allow destruction.
    :param dry_run: print commands without executing.
    """
    if not force:
        _console.print("[red]refusing without --force; this deletes all infrastructure[/red]")
        sys.exit(2)
    run_cmd(
        ["cdk", "destroy", "--all", "--force"],
        dry_run=dry_run,
        cwd=REPO_ROOT / "cdk",
    )


def cost(*, days: int = 7) -> None:
    """Show Cost Explorer spend for Project=bwa-mem3-bench over the last N days.

    :param days: number of days to look back. Default 7.
    """
    ce = boto3.client("ce", region_name="us-east-1")
    end = dt.datetime.now(dt.UTC).date()
    start = end - dt.timedelta(days=days)
    resp = ce.get_cost_and_usage(
        TimePeriod={"Start": start.isoformat(), "End": end.isoformat()},
        Granularity="DAILY",
        Metrics=["UnblendedCost"],
        Filter={"Tags": {"Key": "Project", "Values": ["bwa-mem3-bench"]}},
    )
    table = Table(title=f"Cost (last {days} days, Project=bwa-mem3-bench)")
    table.add_column("date")
    table.add_column("amount (USD)", justify="right")
    total = 0.0
    for row in resp.get("ResultsByTime", []):
        amt = float(row["Total"]["UnblendedCost"]["Amount"])
        total += amt
        table.add_row(row["TimePeriod"]["Start"], f"{amt:.2f}")
    table.add_row("[bold]total[/bold]", f"[bold]{total:.2f}[/bold]")
    _console.print(table)


def cleanup(*, keep_latest: int = 10, dry_run: bool = False) -> None:
    """Deregister old Batch job definitions, keeping only the most recent N.

    :param keep_latest: number of active revisions to keep. Default 10.
    :param dry_run: print what would be deregistered without doing it.
    """
    client = _batch()
    resp = client.describe_job_definitions(
        jobDefinitionName="bwa-mem3-bench-coordinator",
        status="ACTIVE",
        maxResults=100,
    )
    defs = sorted(
        resp.get("jobDefinitions", []),
        key=lambda d: d["revision"],
        reverse=True,
    )
    to_remove = defs[keep_latest:]
    for d in to_remove:
        arn = d["jobDefinitionArn"]
        if dry_run:
            _console.print(f"[dry-run] deregister {arn}")
        else:
            client.deregister_job_definition(jobDefinition=arn)
            _console.print(f"[green]deregistered[/green] {arn}")
    _console.print(f"[bold]kept {min(len(defs), keep_latest)} / {len(defs)}[/bold]")


# Suffixes of the large per-run alignment artifacts that `cleanup_s3` removes.
# Everything else under runs/<sha>/ (timing.tsv, *.json compares, eval TSVs,
# meta.json — the small things `collect` ingests) is preserved.
_BAM_SUFFIXES = (".bam", ".bam.bai", ".bam.csi")
# S3 DeleteObjects caps a single request at 1000 keys.
_DELETE_BATCH = 1000
# How many failed-delete keys to name in the error summary before truncating.
_DELETE_ERROR_SAMPLE = 5


def _active_job_count() -> int:
    """Total Batch jobs in a non-terminal state across every project queue.

    A nonzero count means a worker may still be uploading into ``runs/``, so
    deleting run outputs then could race an in-flight upload (see the
    kill-then-wipe gotcha in CLAUDE.md).
    """
    return sum(len(_list_jobs(q, s)) for q in _ALL_QUEUES for s in _ACTIVE_STATES)


def _golden_shas(s3: Any, bucket: str) -> set[str]:
    """fg-labs SHAs that have a blessed golden under ``golden/fg-labs-<sha>/``.

    These are protected from run-BAM deletion so a blessed release's source run
    tree stays intact even when it is no longer among the most recent runs.
    """
    paginator = s3.get_paginator("list_objects_v2")
    shas: set[str] = set()
    # Paginate: a bucket with >1000 golden prefixes would otherwise drop some,
    # leaving a blessed release's run tree unprotected from deletion.
    for page in paginator.paginate(Bucket=bucket, Prefix="golden/fg-labs-", Delimiter="/"):
        for cp in page.get("CommonPrefixes", []):
            # "golden/fg-labs-<sha>/" -> "<sha>"
            name = cp["Prefix"].removeprefix("golden/fg-labs-").rstrip("/")
            if name:
                shas.add(name)
    return shas


_GOLDEN_REPORT_SUFFIX = "/compare/vs-golden.json"


def _run_bams_by_sha(s3: Any, bucket: str) -> dict[str, tuple[float, list[tuple[str, int]]]]:
    """Map each ``runs/<sha>/`` to its (newest-object-epoch, [(bam_key, size)]).

    The timestamp is the max ``LastModified`` over the run's objects, used to
    rank runs by recency, excluding ``compare/vs-golden.json`` reports, which the
    provenance backfill rewrites long after the run; the key list is restricted
    to the BAM artifacts.
    """
    paginator = s3.get_paginator("list_objects_v2")
    # Enumerate the immediate run-SHA subprefixes, paginating so a bucket with
    # >1000 run SHAs doesn't silently omit the older ones from cleanup selection.
    shas: list[str] = []
    for page in paginator.paginate(Bucket=bucket, Prefix="runs/", Delimiter="/"):
        shas.extend(
            cp["Prefix"].removeprefix("runs/").rstrip("/") for cp in page.get("CommonPrefixes", [])
        )
    out: dict[str, tuple[float, list[tuple[str, int]]]] = {}
    for sha in shas:
        newest = 0.0
        bams: list[tuple[str, int]] = []
        for page in paginator.paginate(Bucket=bucket, Prefix=f"runs/{sha}/"):
            for obj in page.get("Contents", []):
                # `aws backfill-golden-provenance` rewrites old runs' vs-golden
                # reports in place; counting those writes would rank a months-old
                # run as the newest and send a recent run's BAMs to deletion.
                if not obj["Key"].endswith(_GOLDEN_REPORT_SUFFIX):
                    newest = max(newest, obj["LastModified"].timestamp())
                if obj["Key"].endswith(_BAM_SUFFIXES):
                    bams.append((obj["Key"], int(obj["Size"])))
        out[sha] = (newest, bams)
    return out


def _select_run_bams_to_delete(
    runs: dict[str, tuple[float, list[tuple[str, int]]]],
    golden_shas: set[str],
    keep_latest: int,
) -> list[tuple[str, int]]:
    """The (bam_key, size) pairs to delete: BAMs of every run SHA that is neither
    among the ``keep_latest`` most-recent runs nor a blessed golden.

    Pure selection logic (no I/O) so the keep/protect policy is unit-testable.
    """
    ordered = sorted(runs, key=lambda sha: runs[sha][0], reverse=True)
    protected = set(ordered[: max(keep_latest, 0)]) | golden_shas
    return [pair for sha in ordered if sha not in protected for pair in runs[sha][1]]


def _workflow_source_keys(s3: Any, bucket: str) -> list[str]:
    """Root ``snakemake-workflow-sources.*.tar.xz`` bundles (per-run staging
    archives the executor uploads; orphaned once a run is done)."""
    paginator = s3.get_paginator("list_objects_v2")
    keys: list[str] = []
    for page in paginator.paginate(Bucket=bucket, Prefix="snakemake-workflow-sources."):
        for obj in page.get("Contents", []):
            if obj["Key"].endswith(".tar.xz"):
                keys.append(obj["Key"])
    return keys


def cleanup_s3(
    *,
    keep_latest: int = 3,
    workflow_sources: bool = False,
    force: bool = False,
) -> None:
    """Delete large aligned BAMs from old ``runs/<sha>/`` trees, keeping recent runs.

    Removes only ``*.bam`` / ``*.bam.bai`` / ``*.bam.csi`` under
    ``runs/<fg-labs-sha>/`` for the oldest run SHAs. Preserved: the
    ``keep_latest`` most-recent runs, every SHA with a blessed golden under
    ``golden/fg-labs-<sha>/``, all the small per-run artifacts ``collect``
    ingests (timing/compare/eval/meta), and the ``baseline/`` & ``minibwa/``
    caches (expensive, reused across runs). Optionally also removes the orphaned
    root ``snakemake-workflow-sources.*.tar.xz`` bundles.

    Safe by default: without ``force`` this only prints the deletion plan.
    Refuses to delete while any project Batch job is active, since a running
    worker may still be uploading into ``runs/``.

    :param keep_latest: number of most-recent run SHAs whose BAMs are kept.
    :param workflow_sources: also delete root ``snakemake-workflow-sources.*.tar.xz``.
    :param force: actually delete; without it this is a no-op preview.
    """
    bucket = _cfg.bucket
    s3 = _s3()
    golden = _golden_shas(s3, bucket)
    runs = _run_bams_by_sha(s3, bucket)
    victims = _select_run_bams_to_delete(runs, golden, keep_latest)
    ws_keys = _workflow_source_keys(s3, bucket) if workflow_sources else []

    n_keep = min(max(keep_latest, 0), len(runs))
    total_gb = sum(size for _, size in victims) / 1e9
    _console.print(
        f"[bold]cleanup-s3[/bold] bucket=s3://{bucket}\n"
        f"  run SHAs: {len(runs)} total — keeping {n_keep} most-recent "
        f"+ {len(golden)} golden-protected\n"
        f"  BAMs to delete: {len(victims)} ({total_gb:.1f} GB)\n"
        f"  workflow-source archives to delete: {len(ws_keys)}"
    )

    keys = [k for k, _ in victims] + ws_keys
    if not keys:
        _console.print("[green]nothing to clean[/green]")
        return
    if not force:
        _console.print("[yellow]preview only — re-run with --force to delete[/yellow]")
        return

    active = _active_job_count()
    if active:
        _console.print(
            f"[red]refusing to delete: {active} active Batch job(s) — a worker may "
            f"still be uploading into runs/. Wait for all jobs to reach a terminal "
            f"state (cli aws jobs) and retry.[/red]"
        )
        return

    deleted = 0
    errors: list[dict[str, Any]] = []
    for i in range(0, len(keys), _DELETE_BATCH):
        batch = keys[i : i + _DELETE_BATCH]
        resp = s3.delete_objects(
            Bucket=bucket,
            Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True},
        )
        # delete_objects can return HTTP 200 with per-key Errors; Quiet=True
        # omits the successful keys, so count successes as batch minus failures.
        batch_errors = resp.get("Errors", [])
        errors.extend(batch_errors)
        deleted += len(batch) - len(batch_errors)
    if errors:
        sample = ", ".join(
            f"{e.get('Key')} ({e.get('Code')})" for e in errors[:_DELETE_ERROR_SAMPLE]
        )
        suffix = " …" if len(errors) > _DELETE_ERROR_SAMPLE else ""
        _console.print(
            f"[red]deleted {deleted} objects, but {len(errors)} failed: {sample}{suffix}[/red]"
        )
        sys.exit(1)
    _console.print(f"[green]deleted {deleted} objects ({total_gb:.1f} GB freed)[/green]")


# Coordinator log-stream prefixes: the bench's own Batch coordinator, and
# biffix's in its member account. biffix registers a fresh job definition per
# run (`biffix-benchmarks-coordinator-rt-<run>/default/<id>`), so its prefix has
# no trailing slash. Run `golden-provenance-evidence` once with each account's
# credentials.
_COORDINATOR_STREAM_PREFIXES = ("bwa-mem3-bench-coordinator/", "biffix-benchmarks-coordinator")
_BATCH_LOG_GROUP = "/aws/batch/job"
_EVIDENCE_WORKERS = 8
# Reads of one log listing before giving up on a stable, complete result, and the
# pause between them, so a short-lived service condition is less likely to cover
# two reads in a row.
_LOG_READ_ATTEMPTS = 4
# The first line of an evidence file records when its gather stopped reading, so
# the backfill can refuse to prove reports a later, unseen job could have written.
_EVIDENCE_END_KEY = "evidence_end_ms"
_LOG_REREAD_DELAY_SECONDS = 2.0
_REPORT_READ_WORKERS = 16


class UnstableLogReadError(RuntimeError):
    """Repeated reads of a CloudWatch Logs listing never settled on a complete result."""


def _read_until_stable(read: Callable[[], list[_T]], what: str) -> list[_T]:
    """Call ``read`` until two consecutive results agree and miss nothing seen before.

    CloudWatch Logs has returned a partial result with no error: one evidence
    gather got 178 of a coordinator stream's 190 comparison jobs, and a missing
    job can hide one that contradicts a proof. A result is accepted only when it
    equals the previous one and holds every item any earlier read returned (as a
    multiset), since a finished listing does not shrink between reads. This makes
    a silent partial read much less likely to pass, not impossible: the same
    truncation on every read would still pass.

    :param read: one full read of the listing; callers pin its time window, so a
        source still being written to gives the same answer each time.
    :param what: names the listing in the error.
    :raises UnstableLogReadError: if no read is accepted in `_LOG_READ_ATTEMPTS` reads.
    """
    previous = read()
    seen = Counter(previous)
    for _ in range(_LOG_READ_ATTEMPTS - 1):
        time.sleep(_LOG_REREAD_DELAY_SECONDS)
        current = read()
        if current == previous and not seen - Counter(current):
            return current
        seen |= Counter(current)
        previous = current
    raise UnstableLogReadError(
        f"{what} did not return the same complete result twice in a row in "
        f"{_LOG_READ_ATTEMPTS} reads; re-run the gather"
    )


def _coordinator_streams(logs_client: Any, prefix: str) -> list[str]:
    """Names of the log streams under ``prefix``, read until stable."""

    def read() -> list[str]:
        streams: list[str] = []
        paginator = logs_client.get_paginator("describe_log_streams")
        for page in paginator.paginate(logGroupName=_BATCH_LOG_GROUP, logStreamNamePrefix=prefix):
            streams.extend(stream["logStreamName"] for stream in page.get("logStreams", []))
        return sorted(streams)

    return _read_until_stable(read, f"log streams under {prefix!r}")


def _stream_events(
    logs_client: Any, stream: str, end_ms: int | None = None
) -> list[tuple[int, str]]:
    """The events of ``stream`` that match `golden_backfill.EVIDENCE_FILTER`, oldest first.

    Every read covers events up to ``end_ms`` (default: now, fixed before the first
    read), so a coordinator still logging gives each read the same window.
    """
    end = int(time.time() * 1000) if end_ms is None else end_ms

    def read() -> list[tuple[int, str]]:
        events: list[tuple[int, str]] = []
        paginator = logs_client.get_paginator("filter_log_events")
        for page in paginator.paginate(
            logGroupName=_BATCH_LOG_GROUP,
            logStreamNames=[stream],
            filterPattern=golden_backfill.EVIDENCE_FILTER,
            endTime=end,
        ):
            events.extend((e["timestamp"], e["message"]) for e in page.get("events", []))
        return events

    return _read_until_stable(read, f"log stream {stream!r}")


def golden_provenance_evidence(
    *,
    out: Path,
    bucket: str = "",
    stream_prefixes: list[str] = list(_COORDINATOR_STREAM_PREFIXES),  # noqa: B006
) -> None:
    """Record, from coordinator logs, which golden each past vs-golden comparison read.

    Reads the Batch coordinator log streams visible to the current credentials and
    writes a first line recording the gather's start (``evidence_end_ms``: no later
    job is in the file), then one JSON line per scheduled vs-golden comparison job (its bucket,
    output key, golden SHA, account, stream, jobid and run window; unfinished
    jobs have no finish time). Reads only; run it once per account that ran
    coordinators, then pass every output to `aws backfill-golden-provenance`.
    Any stream that cannot be read fails the command, since a partial evidence
    file would hide jobs that could contradict a proof. CloudWatch has returned
    partial reads with no error, so the stream listing and each stream are read
    until two consecutive reads agree and miss nothing an earlier read returned;
    a listing that never settles fails the command, as does a comparison reading a
    golden whose directory name is not a SHA, since dropping it could hide a
    contradicting job. Every stream is read up to
    the moment the gather starts, so a coordinator still logging does not stop it
    settling, but its later jobs are not recorded.

    :param out: JSONL file to write.
    :param bucket: the bench bucket; defaults to the configured one.
    :param stream_prefixes: coordinator log-stream name prefixes to scan.
    """
    bucket = bucket or _cfg.bucket
    account = _account()
    end_ms = int(time.time() * 1000)
    logs_client = boto3.client(
        "logs",
        region_name=_REGION,
        config=BotoConfig(retries={"mode": "adaptive", "max_attempts": 10}),
    )
    try:
        streams = [
            stream
            for prefix in stream_prefixes
            for stream in _coordinator_streams(logs_client, prefix)
        ]
    except UnstableLogReadError as e:
        raise SystemExit(str(e)) from e
    _console.print(f"account {account}: {len(streams)} coordinator streams to scan")

    def parse(stream: str) -> list[golden_backfill.CompareJob]:
        return golden_backfill.parse_coordinator_log(
            _stream_events(logs_client, stream, end_ms),
            bucket=bucket,
            log_stream=stream,
            account=account,
        )

    jobs: list[golden_backfill.CompareJob] = []
    with ThreadPoolExecutor(max_workers=_EVIDENCE_WORKERS) as pool:
        try:
            for done, found in enumerate(pool.map(parse, streams), start=1):
                jobs.extend(found)
                if done % 25 == 0 or done == len(streams):
                    _console.print(f"  {done}/{len(streams)} streams, {len(jobs)} comparison jobs")
        except (UnstableLogReadError, golden_backfill.UnrecognizedGoldenError) as e:
            pool.shutdown(wait=False, cancel_futures=True)
            raise SystemExit(str(e)) from e
    out.parent.mkdir(parents=True, exist_ok=True)
    header = json.dumps({_EVIDENCE_END_KEY: end_ms}) + "\n"
    out.write_text(header + "".join(json.dumps(asdict(job)) + "\n" for job in jobs))
    unfinished = sum(job.finished_ms is None for job in jobs)
    _console.print(
        f"[green]{len(jobs)} comparison jobs ({unfinished} unfinished) from account "
        f"{account} -> {out}[/]"
    )
    if not jobs:
        _console.print(
            f"[yellow]no vs-golden comparison jobs found: check the account, the stream "
            f"prefixes ({', '.join(stream_prefixes)}) and the bucket ({bucket})[/]"
        )


def _stored_golden_reports(s3: Any, bucket: str) -> list[golden_backfill.StoredReport]:
    """Every ``runs/**/compare/vs-golden.json`` in ``bucket``."""
    reports: list[golden_backfill.StoredReport] = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="runs/"):
        for obj in page.get("Contents", []):
            if obj["Key"].endswith(_GOLDEN_REPORT_SUFFIX):
                reports.append(
                    golden_backfill.StoredReport(
                        key=obj["Key"],
                        last_modified_ms=int(obj["LastModified"].timestamp() * 1000),
                        etag=obj["ETag"],
                    )
                )
    return reports


def _load_evidence(
    paths: list[Path], bucket: str
) -> tuple[list[golden_backfill.CompareJob], int | None]:
    """Read evidence JSONL files, refusing malformed lines and jobs from another bucket.

    :returns: the jobs, and the earliest cutoff any file records (its gather saw no
        job submitted after it), or ``None`` if no file records one.
    """
    jobs: list[golden_backfill.CompareJob] = []
    cutoffs: list[int] = []
    for path in paths:
        for lineno, line in enumerate(path.read_text().splitlines(), start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                if isinstance(record, dict) and set(record) == {_EVIDENCE_END_KEY}:
                    cutoffs.append(int(record[_EVIDENCE_END_KEY]))
                    continue
                job = golden_backfill.CompareJob(**record)
            except (ValueError, TypeError) as err:
                raise SystemExit(f"{path}:{lineno}: not a comparison-job record: {err}") from err
            if job.bucket != bucket:
                raise SystemExit(
                    f"{path}:{lineno}: evidence is for bucket {job.bucket}, not {bucket}; "
                    f"gather evidence with --bucket {bucket}"
                )
            jobs.append(job)
    return jobs, min(cutoffs, default=None)


@dataclass(frozen=True)
class _ReportState:
    """What a stored report records now: its golden, or why it could not be read."""

    recorded: str | None = None
    error: str | None = None


def _read_report_state(s3: Any, bucket: str, report: golden_backfill.StoredReport) -> _ReportState:
    try:
        body = s3.get_object(Bucket=bucket, Key=report.key, IfMatch=report.etag)["Body"].read()
        return _ReportState(recorded=golden_backfill.recorded_golden(body, report.key))
    except golden_backfill.UnreadableReportError as err:
        return _ReportState(error=str(err))
    except ClientError as err:
        return _ReportState(error=f"{report.key}: {err}")


def _row_status(a: golden_backfill.Attribution, state: _ReportState) -> str:
    """One report's status for the summary: what it records now and what the logs prove."""
    if state.error is not None:
        return "unreadable"
    if state.recorded is None:
        return a.verdict.value
    if a.verdict is golden_backfill.Verdict.PROVEN and a.golden_sha != state.recorded:
        return "recorded_conflict"
    return "recorded"


_STATUS_COLUMNS = (
    "proven",
    "ambiguous",
    "no_evidence",
    "recorded",
    "recorded_conflict",
    "unreadable",
)


def backfill_golden_provenance(
    *, evidence: list[Path], bucket: str = "", report: Path | None = None, apply: bool = False
) -> None:
    """Stamp historical vs-golden reports with the golden the coordinator logs prove they used.

    Attributes every stored ``vs-golden.json`` against the jobs in ``evidence``
    (see `bwa_mem3_bench.golden_backfill.attribute`), reads each report to see
    what it already records, and prints per run how many are ``proven`` (and
    unstamped, so ``--apply`` would stamp them), ``ambiguous``, without evidence,
    already ``recorded``, recorded with a golden the logs contradict
    (``recorded_conflict``), or ``unreadable``. Only ``proven`` reports are ever
    written; the write is conditional on the ETag seen when listing, so a report
    rewritten meanwhile is skipped. Stamping changes a report's LastModified, so
    re-running the preview afterwards shows those reports as ``recorded``.

    :param evidence: JSONL files from `aws golden-provenance-evidence`.
    :param bucket: the bench bucket; defaults to the configured one.
    :param report: optional TSV of every report's attribution and status.
    :param apply: write the stamps; without it this only previews.
    """
    bucket = bucket or _cfg.bucket
    jobs, evidence_end_ms = _load_evidence(evidence, bucket)
    s3 = _s3()
    attributions = golden_backfill.attribute(
        _stored_golden_reports(s3, bucket), jobs, evidence_end_ms=evidence_end_ms
    )
    with ThreadPoolExecutor(max_workers=_REPORT_READ_WORKERS) as pool:
        states = list(pool.map(lambda a: _read_report_state(s3, bucket, a.report), attributions))
    statuses = [_row_status(a, state) for a, state in zip(attributions, states, strict=True)]

    per_run: dict[str, Counter[str]] = defaultdict(Counter)
    goldens: dict[str, set[str]] = defaultdict(set)
    for a, status in zip(attributions, statuses, strict=True):
        run = a.report.key.split("/")[1]
        per_run[run][status] += 1
        if a.golden_sha:
            goldens[run].add(a.golden_sha)
    table = Table(title=f"vs-golden provenance in s3://{bucket}")
    for column in ("run", *_STATUS_COLUMNS, "goldens"):
        table.add_column(column)
    for run, counts in sorted(per_run.items()):
        table.add_row(
            run,
            *(str(counts[column]) for column in _STATUS_COLUMNS),
            ", ".join(sorted(goldens[run])),
        )
    _console.print(table)
    for state in states:
        if state.error is not None:
            _console.print(f"[red]unreadable:[/] {state.error}")
    if report is not None:
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(
            "key\tstatus\tgolden_sha\trecorded_sha\tlog_stream\tjobid\n"
            + "".join(
                f"{a.report.key}\t{status}\t{a.golden_sha or ''}\t{state.recorded or ''}\t"
                f"{a.job.log_stream if a.job else ''}\t{a.job.jobid if a.job else ''}\n"
                for a, state, status in zip(attributions, states, statuses, strict=True)
            )
        )
    if not apply:
        _console.print("[yellow]preview only — re-run with --apply to stamp proven reports[/]")
        return

    outcome: Counter[str] = Counter()
    for a, status in zip(attributions, statuses, strict=True):
        if status != "proven" or a.job is None:
            continue
        outcome[_stamp_one(s3, bucket, a.report, a.job)] += 1
    _console.print(
        f"[green]stamped {outcome['stamped']}[/]; changed since listing "
        f"{outcome['changed']}; failed {outcome['failed']}"
    )
    if outcome["failed"]:
        raise SystemExit(1)


def _stamp_one(
    s3: Any,
    bucket: str,
    stored: golden_backfill.StoredReport,
    job: golden_backfill.CompareJob,
) -> str:
    """Stamp one report, conditional on its listed ETag; return the outcome's name."""
    try:
        body = s3.get_object(Bucket=bucket, Key=stored.key, IfMatch=stored.etag)
        stamped = golden_backfill.stamp_report(body["Body"].read(), job)
        s3.put_object(
            Bucket=bucket,
            Key=stored.key,
            Body=stamped,
            ContentType="application/json",
            IfMatch=stored.etag,
        )
    except ClientError as err:
        code = err.response.get("Error", {}).get("Code", "")
        if code in ("PreconditionFailed", "412"):
            _console.print(f"[yellow]changed since listing, skipped:[/] {stored.key}")
            return "changed"
        _console.print(f"[red]failed:[/] {stored.key}: {err}")
        return "failed"
    except ValueError as err:  # changed between preview read and stamp
        _console.print(f"[red]failed:[/] {err}")
        return "failed"
    return "stamped"
