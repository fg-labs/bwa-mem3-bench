"""The anchored arena: a few arms per job, each timed against one fixed release.

`align_arena` (arena.smk) times every release in one job on `arena.sample`, where the
fastest arms now finish in under 10 s and the whole ladder takes hours per bless. This
rule times arms on a longer sample and splits them over jobs: the anchor release runs
between the arms, every result is a ratio to it, and a new release needs only its own
jobs. See `arena_anchor` in config/defaults.yaml.

Jobs come from `submit-arena-anchor`, which plans them (`bwa_mem3_bench.arena_plan`) and
passes them as `--config arena_anchor_jobs=`. The run order is
`arena_anchor.build_anchor_schedule`'s; `bwa_mem3_bench.arena_anchor_job` carries it out.

Outputs are keyed by campaign, not by SHA, because most jobs time only releases baked
into the image. A job whose outputs exist is skipped, so submitting a campaign again
runs what is missing.
"""

import re
import shlex

from bwa_mem3_bench.arena_arms import FAMILY_BWA, FAMILY_BWA_MEM2_STOCK, FAMILY_MINIBWA
from bwa_mem3_bench.arena_anchor import (
    CAMPAIGN_PATTERN,
    JOB_NAME_PATTERN,
    check_campaign,
    parse_jobs,
)
from bwa_mem3_bench.arena_anchor_job import JobSettings, dump_job, partial_prefix
from bwa_mem3_bench.arena_plan import Planner, make_planner

ANCHOR_CONFIG = CONFIG.arena_anchor
ANCHOR_JOBS = parse_jobs(str(config.get("arena_anchor_jobs", "")))
ANCHOR_CAMPAIGN = str(config.get("arena_anchor_campaign", ""))
ANCHOR_TIME_FACTOR = float(config.get("arena_anchor_time_factor", 1))
_ANCHOR_WC = _ArenaSampleWildcards(sample=ANCHOR_CONFIG.sample)


def _anchor_planner(arch: str) -> Planner:
    return make_planner(
        CONFIG,
        arch,
        [label for label, _ in ARENA_RELEASES],
        campaign=ANCHOR_CAMPAIGN,
        time_factor=ANCHOR_TIME_FACTOR,
    )


def _anchor_dir(arch: str, job: str) -> str:
    return (
        f"arena-anchor/{ANCHOR_CONFIG.anchor}/{ANCHOR_CONFIG.sample}/{ANCHOR_CAMPAIGN}/{arch}/{job}"
    )


def _anchor_targets(wildcards) -> list[str]:
    """Every requested job's table, after checking that the jobs can run."""
    if not ANCHOR_JOBS:
        raise WorkflowError("arena_anchor has no jobs: submit it with `submit-arena-anchor`")
    labels = [label for job in ANCHOR_JOBS for label in job.labels]
    check_campaign(ANCHOR_CAMPAIGN, labels, str(FG_LABS_SHA))
    for job in ANCHOR_JOBS:
        if job.arch not in CONFIG.arena.archs:
            raise WorkflowError(f"{job.name}: {job.arch} is not in arena.archs")
        if job.runs_candidate:
            check_candidate_not_on_ladder(str(FG_LABS_SHA), ARENA_RELEASES, _ARENA_LEDGER)
        _anchor_planner(job.arch).check_length(job)
    return [f"{_anchor_dir(job.arch, job.name)}/arena.tsv" for job in ANCHOR_JOBS]


def _anchor_schedule(wildcards):
    """The wildcards' job and its schedule."""
    for job in ANCHOR_JOBS:
        if (job.arch, job.name) == (wildcards.arch, wildcards.job):
            return job, _anchor_planner(job.arch).schedule(job)
    raise WorkflowError(f"no anchored arena job {wildcards.arch}/{wildcards.job} was requested")


def _anchor_ref_inputs(wildcards) -> list[str]:
    """The stock index files the job's arms read; the plain FASTA is always first."""
    arms = [run.arm for run in _anchor_schedule(wildcards)[1].runs()]
    families = {arm.family for arm in arms}
    stock = _ref_inputs(_ANCHOR_WC, meth_index="d3")
    paths = list(stock) if FAMILY_BWA_MEM2_STOCK in families else stock[:1]
    paths += _bwa_ref_inputs(_ANCHOR_WC) if FAMILY_BWA in families else []
    paths += _minibwa_ref_inputs(_ANCHOR_WC) if FAMILY_MINIBWA in families else []
    return list(dict.fromkeys(paths))


def _anchor_job_json(wildcards, input, threads) -> str:
    """The job for `arena_anchor_job --job`, quoted for the shell."""
    job, schedule = _anchor_schedule(wildcards)
    sample = CONFIG.samples[ANCHOR_CONFIG.sample]
    settings = JobSettings(
        campaign=ANCHOR_CAMPAIGN,
        job=job.name,
        sample=ANCHOR_CONFIG.sample,
        ref=str(input.ref[0]),
        dense_ref=str(input.ref_dense[0]),
        fastqs=tuple(str(path) for path in input.fastqs),
        threads=threads,
        mem_flags=f"{ARENA_BATCH_FLAG} {_mem_flags(ANCHOR_CONFIG.sample)}".strip(),
        minibwa_flags=" ".join(sample.minibwa_flags),
        prewarm_passes=CONFIG.arena.prewarm_passes,
        balloon_mb=CONFIG.arena.balloon_mb,
        probe_seconds=CONFIG.arena.host_probe_seconds,
        round_probe_seconds=CONFIG.arena.label_probe_seconds,
        round_seconds=_anchor_planner(job.arch).round_seconds(job),
        stop_seconds=ANCHOR_CONFIG.stop_minutes * 60,
        partial_uri=partial_prefix(
            workflow.storage_settings.default_storage_prefix, _anchor_dir(job.arch, job.name)
        ),
        pairs=tuple(unit for unit in job.units if len(unit) == 2),
    )
    return shlex.quote(dump_job(settings, schedule))


localrules:
    arena_anchor,


rule arena_anchor:
    """Every job in `arena_anchor_jobs`. Submit with `submit-arena-anchor`."""
    input:
        _anchor_targets,


rule align_arena_anchor:
    """One anchored arena job on a host of its own."""
    input:
        ref = _anchor_ref_inputs,
        ref_dense = lambda wc: _ref_inputs(
            _ANCHOR_WC, meth_index="d3", reference=ARENA_DENSE_REFERENCE
        ),
        fastqs = lambda wc: _query_fastqs(_ANCHOR_WC),
    output:
        tsv = "arena-anchor/{anchor}/{sample}/{campaign}/{arch}/{job}/arena.tsv",
        status = "arena-anchor/{anchor}/{sample}/{campaign}/{arch}/{job}/status.json",
        identity = "arena-anchor/{anchor}/{sample}/{campaign}/{arch}/{job}/identity.json",
        provenance = "arena-anchor/{anchor}/{sample}/{campaign}/{arch}/{job}/provenance.json",
        meta = "arena-anchor/{anchor}/{sample}/{campaign}/{arch}/{job}/meta.json",
        host_probe = "arena-anchor/{anchor}/{sample}/{campaign}/{arch}/{job}/host-probe.jsonl",
        meminfo = "arena-anchor/{anchor}/{sample}/{campaign}/{arch}/{job}/meminfo.jsonl",
        profile = "arena-anchor/{anchor}/{sample}/{campaign}/{arch}/{job}/runtime-profiles.tar.gz",
    wildcard_constraints:
        anchor = re.escape(ANCHOR_CONFIG.anchor),
        sample = re.escape(ANCHOR_CONFIG.sample),
        campaign = CAMPAIGN_PATTERN,
        arch = ARENA_ARCH_PATTERN,
        job = JOB_NAME_PATTERN,
    threads: CONFIG.arena.threads
    # Snakemake reads `retries: 0` as unset and uses the profile's 3. These are hours-long
    # on-demand jobs that save their rounds as they go, so allow as few re-runs as it can.
    retries: 1
    resources:
        batch_queue = lambda wc: arena_queue_for(wc.arch),
        mem_mb = ARENA_MEM_MB,
        aws_batch_container_image = lambda wc: image_for_arch(wc.arch),
        runtime = 14400,
    params:
        job = _anchor_job_json,
        sample = ANCHOR_CONFIG.sample,
        sha = lambda wc: shlex.quote(str(FG_LABS_SHA)),
    shell:
        r"""
        set -euo pipefail
        emit-host-meta {params.sha} {params.sample} {wildcards.arch} 0 > {output.meta}
        python3 -m bwa_mem3_bench.arena_anchor_job --job {params.job} --out-dir "$(dirname {output.tsv})"
        """
