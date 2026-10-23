"""Helpers for the pinned previous-release golden (Gate #2).

The vs-golden comparison runs every aligned cell against a fixed, previously
blessed reference under ``s3://<bucket>/golden/fg-labs-<sha>/``. A golden blessed
before a sample existed does not contain that sample, so requesting vs-golden for
it makes ``rule all`` unsatisfiable (a ``MissingInputException`` on the absent
golden BAM). These helpers let the workflow request vs-golden only for the
samples the pinned golden actually contains.

That scoping cannot tell a sample the golden legitimately predates from one an
interrupted `bless-golden` failed to copy, so the module also checks a golden
against its own run tree (:func:`missing_golden_cells`), which `bless-golden`
and the `bless-release` preflight use to catch a partial copy.
"""

from __future__ import annotations

import os
import queue
import re
import threading
from collections.abc import Callable, Iterable
from pathlib import PurePosixPath
from typing import Any, TypeVar

import boto3
import botocore.config

from bwa_mem3_bench import REPO_ROOT, aws_config
from bwa_mem3_bench.workflow_config import load_config

# Wall-clock cap on the whole golden listing. It runs while the Snakefile parses
# (on the coordinator and again on every worker), so a stalled S3 endpoint must
# fail the parse promptly rather than hold it. Socket timeouts alone cannot give
# this bound: they apply per read and per attempt, and not to DNS resolution.
_LS_WALL_CLOCK_SECONDS = 30

# Per-attempt socket limits, kept well inside the wall-clock cap so a transient
# failure can still be retried within it.
_LS_CONNECT_TIMEOUT_SECONDS = 5
_LS_READ_TIMEOUT_SECONDS = 10
_LS_TOTAL_ATTEMPTS = 2

# The optional `-<build_variant>` suffix of a golden's directory name, shared
# with the provenance backfill's reader (`golden_backfill`).
GOLDEN_VARIANT_SUFFIX = r"(?:-[A-Za-z0-9._-]+)?"
# A new golden pin is the full 40-hex SHA it blessed, optionally with a
# `-<build_variant>` suffix. One legacy golden is stored under an abbreviated
# SHA (`golden/fg-labs-9dd30dd0/`); the backfill reads it, but new pins must be
# full SHAs.
_GOLDEN_SHA_RE = re.compile(rf"[0-9a-f]{{40}}{GOLDEN_VARIANT_SUFFIX}")


def _s3_client(total_max_attempts: int = _LS_TOTAL_ATTEMPTS) -> Any:
    """An S3 client for the golden and run-tree listings.

    Each attempt is bounded by the connect and read timeouts below;
    ``total_max_attempts`` sets how many attempts a request gets. The default is
    sized for the parse-time golden listing's wall-clock cap; the recursive
    run-tree listing passes a larger budget (see :func:`list_recursive`).

    The region is resolved like the ``aws`` CLI this replaced (``AWS_REGION``, then
    ``AWS_DEFAULT_REGION`` and the profile via boto3), falling back to the
    configured deploy region. Empty values count as unset.
    """
    config = botocore.config.Config(
        connect_timeout=_LS_CONNECT_TIMEOUT_SECONDS,
        read_timeout=_LS_READ_TIMEOUT_SECONDS,
        retries={"total_max_attempts": total_max_attempts, "mode": "standard"},
    )
    region = (
        os.environ.get("AWS_REGION")
        or boto3.session.Session().region_name
        or aws_config.load().region
    )
    return boto3.client("s3", region_name=region, config=config)


def _list_sample_prefixes(bucket: str, prefix: str) -> frozenset[str]:
    """The immediate sub-prefix names of ``s3://<bucket>/<prefix>``."""
    samples: set[str] = set()
    pages = (
        _s3_client()
        .get_paginator("list_objects_v2")
        .paginate(Bucket=bucket, Prefix=prefix, Delimiter="/")
    )
    for page in pages:
        for entry in page.get("CommonPrefixes", []):
            name = PurePosixPath(entry.get("Prefix", "")).name
            if name:
                samples.add(name)
    return frozenset(samples)


# A TypeVar, not PEP 695 `def f[T]`: the bench image runs Debian bookworm's Python
# 3.11, and the Snakefile imports this module, so 3.12-only syntax breaks in-image
# snakemake at parse time.
T = TypeVar("T")


def _with_wall_clock(listing: Callable[[], T], *, uri: str, seconds: float) -> T:
    """Run an S3 ``listing`` of ``uri``, failing if it does not finish within ``seconds``.

    Socket timeouts bound each read and attempt but not DNS resolution or a whole
    paginated call, so the listing runs on a daemon thread (one still stalled when
    the caller gives up cannot hold the interpreter open at exit) and is abandoned
    at the deadline. Any failure, including a timeout, is raised as a ``RuntimeError``
    naming ``uri``.
    """
    result: queue.Queue[T | BaseException] = queue.Queue(maxsize=1)

    def _run() -> None:
        try:
            result.put(listing())
        except BaseException as exc:  # noqa: BLE001 - re-raised on the calling thread
            result.put(exc)

    threading.Thread(target=_run, name="s3-listing", daemon=True).start()
    try:
        outcome = result.get(timeout=seconds)
    except queue.Empty:
        raise RuntimeError(f"listing {uri} did not finish within {seconds}s") from None
    if isinstance(outcome, BaseException):
        raise RuntimeError(f"listing {uri} failed: {outcome}") from outcome
    return outcome


def golden_backed_samples(bucket: str, golden_ref_sha: str) -> frozenset[str]:
    """Sample names that have a blessed golden under ``golden/fg-labs-<sha>/``.

    Lists one level of the prefix with boto3 rather than the ``aws`` CLI: this runs
    while the Snakefile parses, and a coordinator need not ship the CLI (a
    control plane's Snakemake runtime carries boto3 but no ``aws`` binary).

    Returns an empty set when the golden prefix has no entries (e.g. an
    unblessed SHA) -- that is a benign "nothing to compare against", not an error.
    Everything else is raised, since silently treating it as "no samples" would
    skip Gate #2 without anyone noticing: a ``golden_ref_sha`` that is not a full
    SHA (a short SHA or a tag can never match a golden prefix), any S3 failure
    (credentials, missing bucket, region), and a listing that does not finish
    within ``_LS_WALL_CLOCK_SECONDS``.
    """
    if not _GOLDEN_SHA_RE.fullmatch(golden_ref_sha):
        raise RuntimeError(
            f"golden_ref_sha {golden_ref_sha!r} is not a full 40-hex SHA (optionally "
            f"with a -<build_variant> suffix); a golden is keyed by the full SHA, so "
            f"this would silently match no golden and skip the vs-golden gate"
        )
    prefix = f"golden/fg-labs-{golden_ref_sha}/"
    return _with_wall_clock(
        lambda: _list_sample_prefixes(bucket, prefix),
        uri=f"s3://{bucket}/{prefix}",
        seconds=_LS_WALL_CLOCK_SECONDS,
    )


# A full `runs/<sha>/` listing covers every sample x arch x rep of a bless sweep,
# thousands of keys over many pages; give it more headroom than the one-level
# golden listing.
_LS_RECURSIVE_TIMEOUT_SECONDS = 300

# Attempts per request for that listing: one throttled page must not fail a long
# multi-page listing, so it gets the `aws` CLI's retry budget rather than the
# parse-time listing's two.
_LS_RECURSIVE_TOTAL_ATTEMPTS = 5

_S3_URI_RE = re.compile(r"s3://([^/]+)/(.*)")

# An aligned-BAM key relative to runs/<sha>/ is <sample>/<arch>/rep-<N>/aligned.bam.
_RUN_BAM_PARTS = 4

# A rep's meta.json key relative to runs/<sha>/ is
# <sample>/<arch>/rep-<N>/benchmarks/meta.json.
_RUN_META_PARTS = 5

# A golden BAM key relative to golden/fg-labs-<sha>/ is <sample>/<arch>/aligned.bam.
_GOLDEN_BAM_PARTS = 3


# A replicate directory is `rep-<N>` for a positive integer N with no leading zero.
_REP_DIR_RE = re.compile(r"rep-[1-9][0-9]*")


def is_rep_dir(name: str) -> bool:
    """Whether ``name`` is a replicate directory (``rep-<N>``, ``N >= 1``).

    Rejects look-alikes such as ``rep-backup`` or ``rep-0`` so a stray directory
    cannot inflate a cell's rep count past the release minimum.
    """
    return _REP_DIR_RE.fullmatch(name) is not None


def parse_run_reps(keys: Iterable[str], fg_labs_sha: str) -> dict[tuple[str, str], int]:
    """Map the object keys under ``runs/<sha>/`` to ``{(sample, arch): rep count}``.

    Counts only ``<sample>/<arch>/rep-<N>/aligned.bam`` keys (see :func:`is_rep_dir`),
    so compare JSONs, timing files, and stray non-replicate directories do not
    inflate the count.
    """
    prefix = f"runs/{fg_labs_sha}/"
    reps: dict[tuple[str, str], int] = {}
    for key in keys:
        if not key.startswith(prefix) or not key.endswith("/aligned.bam"):
            continue
        rel = key[len(prefix) :].split("/")
        if len(rel) != _RUN_BAM_PARTS or not (rel[0] and rel[1]) or not is_rep_dir(rel[2]):
            continue
        cell = (rel[0], rel[1])
        reps[cell] = reps.get(cell, 0) + 1
    return reps


def parse_run_cells(keys: Iterable[str], fg_labs_sha: str) -> frozenset[tuple[str, str]]:
    """Map the object keys under ``runs/<sha>/`` to the ``(sample, arch)`` cells it aligned.

    Reads ``<sample>/<arch>/rep-<N>/benchmarks/meta.json`` rather than ``aligned.bam``.
    The align rule writes both, but ``aws cleanup-s3`` deletes older runs' BAMs,
    while the small per-rep artifacts are kept for good.
    """
    prefix = f"runs/{fg_labs_sha}/"
    cells: set[tuple[str, str]] = set()
    for key in keys:
        if not key.startswith(prefix) or not key.endswith("/benchmarks/meta.json"):
            continue
        rel = key[len(prefix) :].split("/")
        if len(rel) == _RUN_META_PARTS and rel[0] and rel[1] and is_rep_dir(rel[2]):
            cells.add((rel[0], rel[1]))
    return frozenset(cells)


def parse_golden_cells(keys: Iterable[str], golden_ref_sha: str) -> frozenset[tuple[str, str]]:
    """Map the object keys under ``golden/fg-labs-<sha>/`` to its ``(sample, arch)`` cells."""
    prefix = f"golden/fg-labs-{golden_ref_sha}/"
    cells: set[tuple[str, str]] = set()
    for key in keys:
        if not key.startswith(prefix) or not key.endswith("/aligned.bam"):
            continue
        rel = key[len(prefix) :].split("/")
        if len(rel) == _GOLDEN_BAM_PARTS and rel[0] and rel[1]:
            cells.add((rel[0], rel[1]))
    return frozenset(cells)


def _list_keys(bucket: str, prefix: str) -> list[str]:
    """Every object key under ``s3://<bucket>/<prefix>``, across all pages."""
    pages = (
        _s3_client(total_max_attempts=_LS_RECURSIVE_TOTAL_ATTEMPTS)
        .get_paginator("list_objects_v2")
        .paginate(Bucket=bucket, Prefix=prefix)
    )
    return [entry["Key"] for page in pages for entry in page.get("Contents", [])]


def list_recursive(uri: str) -> list[str]:
    """Every object key under ``uri`` (``s3://<bucket>/<prefix>``), raising on S3 failure.

    Lists with boto3 rather than the ``aws`` CLI, so the bless commands need no
    ``aws`` binary for it. An absent prefix is an empty list, not an error -- the
    same contract :func:`golden_backed_samples` keeps. Any S3 failure (credentials,
    missing bucket, region), or a listing that does not finish within
    ``_LS_RECURSIVE_TIMEOUT_SECONDS``, is raised rather than returned as a partial
    or empty listing.

    :raises ValueError: if ``uri`` is not of the form ``s3://<bucket>/<prefix>``.
    """
    match = _S3_URI_RE.fullmatch(uri)
    if match is None:
        raise ValueError(f"{uri!r} is not an s3://<bucket>/<prefix> URI")
    bucket, prefix = match.groups()
    return _with_wall_clock(
        lambda: _list_keys(bucket, prefix), uri=uri, seconds=_LS_RECURSIVE_TIMEOUT_SECONDS
    )


def missing_golden_cells(bucket: str, golden_ref_sha: str) -> list[tuple[str, str]]:
    """The ``(sample, arch)`` cells the run produced but its golden lacks, sorted.

    ``bless-golden`` copies each cell's ``rep-1`` BAM one ``aws s3 cp`` at a time,
    so an interrupted bless leaves a golden that is silently partial. Gate #2
    scopes vs-golden to the samples the golden contains (:func:`golden_backed_samples`),
    so the missing samples are then never compared at all -- the v0.12.0 golden
    lost every sample after ``sim-wgs-vars-compat`` this way, and v0.13.0 shipped
    with no vs-golden check on wgs-5M or wes-5M. The run tree is the reference for
    "complete": a cell counts if any rep has an ``aligned.bam`` or a
    ``benchmarks/meta.json``. The ``meta.json`` (:func:`parse_run_cells`) lets the
    check outlive the run's BAMs; the BAM covers an older run that lacks one.

    ``sweep: false`` samples are not part of a bless, so one run ad hoc under the
    golden's SHA is never reported missing.

    :raises RuntimeError: if the run tree holds neither file for any rep, since there
        is then nothing to check the golden against -- reporting "nothing missing"
        would pass a golden that was never verified.
    """
    run_uri = f"s3://{bucket}/runs/{golden_ref_sha}/"
    run_keys = list_recursive(run_uri)
    run_cells = (
        parse_run_cells(run_keys, golden_ref_sha) | parse_run_reps(run_keys, golden_ref_sha).keys()
    )
    if not run_cells:
        raise RuntimeError(
            f"no aligned.bam or benchmarks/meta.json files under {run_uri} "
            "to check the golden against"
        )
    golden_cells = parse_golden_cells(
        list_recursive(f"s3://{bucket}/golden/fg-labs-{golden_ref_sha}/"), golden_ref_sha
    )
    opt_in = {name for name, s in load_config(REPO_ROOT / "config").samples.items() if not s.sweep}
    return sorted(cell for cell in run_cells - golden_cells if cell[0] not in opt_in)
