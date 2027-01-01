"""`submit-arena-anchor`: plan anchored arena jobs and submit them."""

from __future__ import annotations

from enum import Enum
from pathlib import Path

from bwa_mem3_bench import REPO_ROOT
from bwa_mem3_bench.arena_anchor import (
    CANDIDATE,
    AnchorJob,
    check_campaign,
    times_candidate,
)
from bwa_mem3_bench.arena_arms import check_candidate_not_on_ladder
from bwa_mem3_bench.arena_ladder import arena_releases
from bwa_mem3_bench.arena_plan import (
    Block,
    Planner,
    backfill_blocks,
    make_planner,
    observed_rounds,
    plan_jobs,
    release_blocks,
    retime_blocks,
)
from bwa_mem3_bench.commands._submit import submit_coordinator
from bwa_mem3_bench.release_allowances import DEFAULT_ALLOWANCES_PATH, load_allowances
from bwa_mem3_bench.workflow_config import load_config


class AnchorWork(Enum):
    """What `submit-arena-anchor` measures."""

    backfill = "backfill"
    release = "release"
    retime = "retime"


def submit_arena_anchor(  # noqa: PLR0913 -- each is an independent CLI option
    *,
    fg_labs_sha: str,
    work: AnchorWork,
    campaign: str = "",
    archs: str = "",
    only: str = "",
    new: str = CANDIDATE,
    labels: str = "",
    resume_from: Path | None = None,
    time_factor: float = 1.0,
    dry_run: bool = False,
) -> None:
    """Plan anchored arena jobs, print the plan, and submit it to AWS Batch.

    Every job times its arms against the anchor release (``arena_anchor.anchor`` in
    ``config/defaults.yaml``) on one on-demand host. Use ``--dry-run`` first: it prints
    each job with its expected length and cost and submits nothing.

    :param fg_labs_sha: fg-labs/bwa-mem3 SHA whose image runs the jobs. Must already be
        built and pushed, from a checkout whose arena ladder includes the anchor.
    :param work: ``backfill`` times every past release, bwa, minibwa and bwa-mem2;
        ``release`` times a new release beside the one before it; ``retime`` times
        ``--labels`` again, for example minibwa after its pin changes.
    :param campaign: name the results are stored under. Jobs whose results already exist
        under the name are not run again, so a new measurement needs a new name, for
        example after minibwa's pin changes. Defaults to ``backfill``, or to
        ``release-<first 12 characters of the SHA>``; required for ``retime``.
    :param archs: comma-separated arena archs (empty = all of ``arena.archs``).
    :param only: comma-separated jobs to submit, as ``<block>-<number>`` from the printed
        plan (e.g. ``comparators-1``). Empty submits them all.
    :param new: for ``release``: the release's ladder label. The default is the build
        ``--fg-labs-sha`` names, for a release that is not on the ladder yet.
    :param labels: for ``retime``: comma-separated arm labels.
    :param resume_from: a local copy of ``arena-anchor/<anchor>/<sample>/``, holding at
        least this campaign's directory. Plans only the arms still short of rounds,
        including those of jobs that stopped early.
    :param time_factor: multiplies the expected run times, if jobs run slower or faster
        than planned.
    :param dry_run: print the plan and the submit command without submitting.
    :raises ValueError: if an option does not fit the work, a name is unknown, or a job
        would exceed ``arena_anchor.max_minutes``.
    """
    config = load_config(Path(REPO_ROOT) / "config")
    arm_labels = _split(labels)
    if (work is AnchorWork.retime) != bool(arm_labels):
        raise ValueError("--labels is required for retime, and used only there")
    if new != CANDIDATE and work is not AnchorWork.release:
        raise ValueError("--new is used only for release")
    selected = _split(archs) or config.arena.archs
    if unknown := set(selected) - set(config.arena.archs):
        raise ValueError(f"not arena archs: {sorted(unknown)}; choose from {config.arena.archs}")
    if not campaign:
        if work is AnchorWork.retime:
            raise ValueError(
                "--campaign is required for retime: a new name for a new measurement, or an "
                "earlier one to finish it"
            )
        campaign = "backfill" if work is AnchorWork.backfill else f"release-{fg_labs_sha[:12]}"

    ladder_releases = arena_releases()
    planned: list[tuple[Planner, AnchorJob]] = []
    for arch in selected:
        planner = make_planner(
            config,
            arch,
            [label for label, _ in ladder_releases],
            campaign=campaign,
            time_factor=time_factor,
        )
        blocks = _blocks(planner, work, new, arm_labels)
        timed = [label for block in blocks for unit in block.units for label in unit]
        check_campaign(campaign, timed, fg_labs_sha)
        if times_candidate(timed):
            allowances = load_allowances(DEFAULT_ALLOWANCES_PATH)
            check_candidate_not_on_ladder(fg_labs_sha, ladder_releases, allowances)
        observed = _observed(resume_from, campaign, arch) if resume_from else {}
        planned += [(planner, job) for job in plan_jobs(planner, blocks, observed)]
    planned = _only(planned, _split(only))
    if not planned:
        print("nothing to submit")
        return

    for planner, job in planned:
        arms = " ".join("~".join(unit) for unit in job.units)
        print(
            f"{job.arch}  {job.name:<22}{planner.minutes(job):>4.0f} min  "
            f"${planner.dollars(job):.2f}  {job.rounds} rounds: {arms}"
            f"{' + checks' if job.checks else ''}"
        )
    jobs = [job for _, job in planned]
    hours = sum(planner.minutes(job) for planner, job in planned) / 60
    dollars = sum(planner.dollars(job) for planner, job in planned)
    print(
        f"campaign {campaign}: {len(jobs)} jobs, {hours:.1f} instance-hours, "
        f"about ${dollars:.2f} plus disks and start-up"
    )
    submit_coordinator(
        f"arena-anchor-{campaign}",
        [
            {"name": "FG_LABS_SHA", "value": fg_labs_sha},
            {"name": "TARGET", "value": "arena_anchor"},
            {"name": "ARENA_ANCHOR_JOBS", "value": ",".join(job.to_spec() for job in jobs)},
            {"name": "ARENA_ANCHOR_CAMPAIGN", "value": campaign},
            {"name": "ARENA_ANCHOR_TIME_FACTOR", "value": str(time_factor)},
        ],
        dry_run=dry_run,
    )


def _split(text: str) -> list[str]:
    """The distinct comma-separated parts, in order."""
    return list(dict.fromkeys(part.strip() for part in text.split(",") if part.strip()))


def _blocks(planner: Planner, work: AnchorWork, new: str, labels: list[str]) -> list[Block]:
    if work is AnchorWork.backfill:
        return backfill_blocks(planner)
    if work is AnchorWork.retime:
        return retime_blocks(planner, labels)
    releases = planner.ladder.releases
    if new == CANDIDATE:
        return release_blocks(planner, new, releases[-1])
    if new not in releases[1:]:
        raise ValueError(f"--new {new!r} is not a release with one before it on the ladder")
    return release_blocks(planner, new, releases[releases.index(new) - 1])


def _observed(results: Path, campaign: str, arch: str) -> dict[str, dict[str, int]]:
    """The campaign's completed rounds on one arch; none if no job of it saved any."""
    directory = results / campaign
    if not directory.is_dir():
        raise ValueError(
            f"--resume-from: no {directory}; it must be a local copy of "
            "arena-anchor/<anchor>/<sample>/"
        )
    if not (directory / arch).is_dir():
        print(f"{arch}: no results in {directory}, planning all of its jobs")
        return {}
    return observed_rounds(directory / arch)


def _only(
    planned: list[tuple[Planner, AnchorJob]], wanted: list[str]
) -> list[tuple[Planner, AnchorJob]]:
    """The jobs named `<block>-<number>` in `wanted`, or all of them if it is empty."""
    if not wanted:
        return planned
    names = {job.name.rsplit("-", 1)[0] for _, job in planned}
    if unknown := set(wanted) - names:
        raise ValueError(f"--only names no planned job: {sorted(unknown)}; have {sorted(names)}")
    return [(planner, job) for planner, job in planned if job.name.rsplit("-", 1)[0] in wanted]
