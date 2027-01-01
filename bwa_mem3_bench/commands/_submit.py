"""`submit` — launch a coordinator Batch job that drives snakemake remotely."""

from __future__ import annotations

import json
import re
from pathlib import Path

from bwa_mem3_bench import REPO_ROOT, aws_config
from bwa_mem3_bench.commands._run import run_cmd
from bwa_mem3_bench.release_allowances import (
    DEFAULT_ALLOWANCES_PATH,
    canonical_golden_sha,
    load_allowances,
)
from bwa_mem3_bench.workflow_config import load_config

_cfg = aws_config.load()
COORDINATOR_QUEUE = _cfg.coordinator_queue
COORDINATOR_JOB_DEF = _cfg.coordinator_job_definition

# Targets whose `rule <target>` definition iterates over ARCHS (the Snakefile's
# user-overridable arch list, defaulting to `core_arch`). Without explicit
# --archs these silently shrink to a one-arch sweep, which is almost never the
# intent for these targets — they are all "every arch" rules. The minibwa
# targets iterate MINIBWA_ARCHS (= ARCHS minus m7i), so passing full_archs is
# correct: m7i is filtered out in the Snakefile.
# `compat_bwa` and `alt` belong here for the same reason `compat` does,
# and `compat_bwa` more acutely: the bwa arm exists to compare ARM against an
# ARM upstream directly, which a `core_arch`-only fallback cannot do at all. The
# `*_smoke` compat targets are absent on purpose -- they name c6a and c8g
# literally rather than iterating.
_FULL_SWEEP_TARGETS = frozenset(
    {
        "all",
        "baseline_all",
        "bless_release",
        "minibwa",
        "minibwa_smoke",
        "compat",
        "compat_bwa",
        "alt",
    }
)


def submit(  # noqa: PLR0913
    *,
    fg_labs_sha: str,
    target: str = "smoke",
    samples: str = "",
    archs: str = "",
    reps: int = 0,
    make_target: str = "",
    golden_ref_sha: str = "",
    ladder: str = "",
    forcerun: str = "",
    portable_images: bool = False,
    job_name: str | None = None,
    dry_run: bool = False,
) -> None:
    """Submit a coordinator job to AWS Batch that runs snakemake targeting `target`.

    The coordinator job runs snakemake inside the Docker image; it in turn submits
    child Batch jobs for each alignment rule.  Developer only needs `batch:SubmitJob`
    — no `iam:PassRole` required.

    :param fg_labs_sha: fg-labs/bwa-mem3 SHA. Must already be built + pushed to ECR.
    :param target: Snakemake target (e.g. ``smoke``, ``all``, ``baseline_all``,
        ``bless_release`` — the full candidate-release matrix: all + fast + accuracy).
    :param samples: comma-separated sample subset (empty = all).
    :param archs: comma-separated arch subset. Empty falls back to
        ``full_archs`` for ``all`` / ``baseline_all`` (so "full benchmark"
        actually sweeps every arch), and to ``core_arch`` for everything else
        (so ad-hoc rule invocations stay cheap).
    :param reps: replicate count. ``0`` (default) leaves it to the workflow's
        ``reps_default`` -- except for ``bless_release``, which is auto-set to
        ``reps_release`` because a release must be measured with a spread.
    :param make_target: fg-labs/bwa-mem3 Makefile target used at build time.
        Must match the ``--make-target`` passed to ``build`` for the same SHA.
        Empty (default) selects the vanilla image tag ``<sha>`` and writes
        results to ``s3://.../runs/<sha>/``. Non-empty propagates as the
        ``BUILD_VARIANT`` env var to the coordinator entrypoint, which
        derives both the worker image tag (``<sha>-<make_target>``) and the
        snakemake ``fg_labs_sha`` config (``<sha>-<make_target>``) — so the
        S3 output namespace becomes ``s3://.../runs/<sha>-<make_target>/``
        and a same-SHA default-build run cannot clobber the variant run's
        BAMs (or vice versa).
    :param golden_ref_sha: pinned previous-release fg-labs SHA to compare against
        for the vs-golden (Gate #2) dimension. Empty (default) disables vs-golden
        comparison. When set, ``compare_vs_golden`` reads
        ``golden/fg-labs-<golden_ref_sha>/`` rather than the run's own SHA.
    :param ladder: ad-hoc thread-scaling ladder as ``threads:reps`` pairs, e.g.
        ``16:3,32:3,64:3``. Empty (default) uses ``thread_scaling.ladder`` from
        config. Omitting the 1-thread rung makes efficiency uncomputable, so
        Gate #3 no-ops for that run — intended for diagnostics, not for a bless.
    :param forcerun: space-separated rule names to re-run even though their
        outputs already exist, e.g. ``"compare_vs_baseline compare_vs_golden"``.
        Snakemake's rerun-triggers watch a rule's own definition, not the
        binaries inside the image, so re-deriving artifacts for a SHA that is
        already aligned (after a compare-bams change, say) needs the rules named
        or the coordinator does nothing. Rules, never a bare flag: forcing
        everything on an aligned SHA re-runs the whole alignment sweep.
    :param portable_images: make every arch pull the portable ``<sha>`` image,
        ignoring the ``baseline_arch`` host-locked variants in
        ``config/archs.yaml``. Required for an fg-labs SHA older than v0.10.0,
        whose Makefile cannot build the ``neoverse-v2`` variant c8g and c8g64
        otherwise pull (the build refuses it, so the pull would fail). The c8g
        numbers are then generic-build numbers, like every pre-tuning run's.
    :param job_name: Batch job name; defaults to ``<target>-<sha>`` (or
        ``<target>-<sha>-<make_target>`` when make_target is set).
    :param dry_run: print the ``aws batch submit-job`` command without executing.
    :raises ValueError: if ``target`` is ``bless_release`` and ``golden_ref_sha``
        is empty, or if ``golden_ref_sha`` cannot be resolved against the
        release-allowances registry (ambiguous SHA prefix, or a missing/unreadable
        allowances file). ``defopt`` renders documented raises as a message-only
        CLI error rather than a traceback.
    """
    if target == "bless_release" and not golden_ref_sha:
        # Gate #2 (vs-golden concordance against the last blessed release) is
        # one of the three named gates a release bless exists to check --
        # `rule bless_release`'s own docstring lists it alongside Gate #1
        # (vs-upstream) and Gate #3 (thread scaling). Unlike a missing/bad
        # --archs, an omitted --golden-ref-sha does not fail loudly: `all`'s
        # GOLDEN_SAMPLES resolves to an empty frozenset and every
        # compare_vs_golden target simply never gets requested, so the whole
        # run "succeeds" with zero vs-golden data and no error anywhere in the
        # Snakefile, the coordinator log, or `bench regression`'s output.
        # Caught only by noticing the absence after a multi-hour run finished.
        raise ValueError(
            "bless_release requires --golden-ref-sha (Gate #2: concordance vs "
            "the last blessed release). Omitting it does not fail the run -- "
            "it silently produces a bless run with no vs-golden data at all, "
            "which is unusable for a release bless. Pass the previous "
            "release's fg-labs SHA (see docs/release-allowances.yaml for the "
            "last blessed to_sha), or use --target all if you deliberately "
            "want a golden-free run."
        )
    if not archs and target in _FULL_SWEEP_TARGETS:
        archs = ",".join(load_config(Path(REPO_ROOT) / "config").full_archs)
        print(f"[submit] target={target}: auto-set --archs={archs}")
    if not reps and target == "bless_release":
        reps = load_config(Path(REPO_ROOT) / "config").reps_release
        print(f"[submit] target={target}: auto-set --reps={reps}")
    env_overrides: list[dict[str, str]] = [
        {"name": "FG_LABS_SHA", "value": fg_labs_sha},
        {"name": "TARGET", "value": target},
    ]
    if samples:
        env_overrides.append({"name": "SAMPLES", "value": samples})
    if archs:
        env_overrides.append({"name": "ARCHS", "value": archs})
    if reps:
        env_overrides.append({"name": "REPS", "value": str(reps)})
    if ladder:
        env_overrides.append({"name": "LADDER", "value": ladder})
    if portable_images:
        env_overrides.append({"name": "PORTABLE_IMAGES", "value": "true"})
    if forcerun:
        env_overrides.append({"name": "FORCERUN", "value": forcerun})
    if golden_ref_sha:
        # Resolve an aliased golden SHA (e.g. a squash-merged release tag) to the
        # canonical SHA its golden BAMs live under, so the coordinator's
        # vs-golden path finds them without any BAM re-copy. A non-aliased SHA
        # passes through unchanged. Resolving here (locally, with the allowances
        # file at hand) keeps the coordinator image free of an allowances-file
        # dependency — it just receives the store SHA.
        #
        # `submit` is a defopt entrypoint, so an uncaught OSError (missing or
        # unreadable allowances file) or ValueError (ambiguous SHA prefix) would
        # surface as a raw traceback. Re-raise one clear CLI error that names the
        # SHA, the allowances file, and the underlying cause.
        try:
            golden_ref_sha = canonical_golden_sha(
                load_allowances(DEFAULT_ALLOWANCES_PATH), golden_ref_sha
            )
        except (OSError, ValueError) as exc:
            raise ValueError(
                f"could not resolve --golden-ref-sha {golden_ref_sha!r} against "
                f"{DEFAULT_ALLOWANCES_PATH}: {exc}"
            ) from exc
        env_overrides.append({"name": "GOLDEN_REF_SHA", "value": golden_ref_sha})
    if make_target:
        # Coordinator entrypoint derives both `image_tag` (worker image to pull)
        # and a suffixed `fg_labs_sha` (S3 output namespace + DB primary key)
        # from `BUILD_VARIANT`. Sending just the variant — not the composed
        # tag — keeps the two derived values guaranteed-consistent: a future
        # refactor can change the composition rule in one place instead of
        # auditing every caller.
        #
        # Concretely the coordinator composes:
        #   IMAGE_TAG     = <fg_labs_sha>-<build_variant>   (tag only, no ECR prefix)
        #   fg_labs_sha   = <fg_labs_sha>-<build_variant>   (snakemake config)
        # so workers pull the right image AND write to a non-colliding
        # `s3://.../runs/<sha>-<variant>/` prefix (otherwise the LTO run
        # would clobber the baseline run's BAMs for the same SHA).
        env_overrides.append({"name": "BUILD_VARIANT", "value": make_target})

    default_name = (
        f"{target}-{fg_labs_sha}-{make_target}" if make_target else f"{target}-{fg_labs_sha}"
    )
    submit_coordinator(job_name or default_name, env_overrides, dry_run=dry_run)


def submit_coordinator(name: str, env: list[dict[str, str]], *, dry_run: bool) -> None:
    """Submit the coordinator Batch job with the given environment overrides.

    :param name: Batch job name; characters Batch rejects are replaced.
    :param env: ``{"name": ..., "value": ...}`` overrides, read by
        ``docker/coordinator-entrypoint.sh``.
    :param dry_run: print the ``aws batch submit-job`` command without executing.
    """
    # AWS Batch job names allow only [A-Za-z0-9_-] (max 128 chars). Any other
    # character — most commonly the dots in an upstream tag like "v2.2.1" — makes
    # `submit-job` reject the request with exit 254. Sanitize defensively so a
    # dotted identifier (e.g. from bless-baseline) can't break submission.
    name = re.sub(r"[^A-Za-z0-9_-]", "-", name)[:128]

    cmd = [
        "aws",
        "batch",
        "submit-job",
        "--job-name",
        name,
        "--job-queue",
        COORDINATOR_QUEUE,
        "--job-definition",
        COORDINATOR_JOB_DEF,
        "--container-overrides",
        json.dumps({"environment": env}),
    ]
    run_cmd(cmd, dry_run=dry_run)
