"""Split anchored arena work into Batch jobs of bounded length.

`submit-arena-anchor` plans here, prints the result and submits it. A plan is a list of
blocks. A *repeated* block times the same arms on several hosts (bwa and minibwa, or a
new release); a *packed* block times each arm on one host, filling jobs up to a target
length. Every job's length is estimated from the schedule it will run.
"""

from __future__ import annotations

import csv
import hashlib
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from bwa_mem3_bench import REPO_ROOT
from bwa_mem3_bench.arena_anchor import (
    CANDIDATE,
    CANDIDATE_FAST,
    FAST_SUFFIX,
    NULL_SUFFIX,
    ROLE_REPEAT,
    UPSTREAM,
    AnchorJob,
    AnchorRun,
    AnchorSchedule,
    Ladder,
    Unit,
    build_anchor_schedule,
    check_pair,
    completed_rounds,
)
from bwa_mem3_bench.arena_arms import DENSE_SA_MIN_LABEL, FAMILY_BWA_MEM2_DENSE, DenseSaPolicy
from bwa_mem3_bench.workflow_config import STOCK_SA_SHIFT, ArenaAnchor, WorkflowConfig

ESTIMATES_PATH = Path(REPO_ROOT) / "config" / "arena_anchor_estimates.yaml"

X86_PLATFORM = "linux/amd64"
"""The only platform upstream bwa-mem2 v2.2.1 runs on."""

BLOCK_COMPARATORS = "comparators"
BLOCK_RELEASE = "release"
BLOCK_DENSE = "dense"
BLOCK_STOCK = "stock"

Group = tuple[Unit, ...]
"""Units that must share a job, such as a release's two modes."""


@dataclass(frozen=True)
class Estimates:
    """Expected run times on one arch (`config/arena_anchor_estimates.yaml`).

    :param arm_seconds: wall seconds of one run on the anchored sample, by label.
    :param run_overhead_seconds: untimed work around each run.
    :param index_switch_seconds: extra seconds when a run's index family differs from
        the previous run's, by the family being read.
    :param fixed_seconds: work once per job.
    :param dollars_per_hour: the host's on-demand price.
    """

    arm_seconds: Mapping[str, float]
    run_overhead_seconds: float
    index_switch_seconds: Mapping[str, float]
    fixed_seconds: float
    dollars_per_hour: float

    def schedule_seconds(self, schedule: AnchorSchedule) -> float:
        """Expected length of a job that runs `schedule`."""
        return self.fixed_seconds + self.runs_seconds(schedule.runs(), loaded=None)

    def runs_seconds(self, runs: Iterable[AnchorRun], *, loaded: str | None) -> float:
        """Expected length of consecutive runs.

        :param loaded: the index family in memory before them.
        """
        total = 0.0
        for run in runs:
            total += self.arm_seconds[run.arm.label] + self.run_overhead_seconds
            if run.arm.family != loaded:
                total += self.index_switch_seconds[run.arm.family]
            loaded = run.arm.family
        return total


def load_estimates(
    arch: str,
    ladder: Ladder,
    *,
    sample: str,
    time_factor: float = 1.0,
    path: Path = ESTIMATES_PATH,
) -> Estimates:
    """Read one arch's estimates, covering every arm the ladder allows.

    :param sample: the sample the jobs time, which the file's `scale` must be for.
    :param time_factor: multiplies every time, to correct the estimates after a campaign
        ran slower or faster than they said.
    :raises ValueError: if the factor is not positive, the file is for another sample,
        the arch has no estimates, or a release no newer than the newest estimated one
        lacks any.
    """
    if not time_factor > 0:
        raise ValueError(f"time factor must be > 0; got {time_factor}")
    raw: dict[str, Any] = yaml.safe_load(path.read_text())
    if raw["sample"] != sample:
        raise ValueError(f"{path.name} is for {raw['sample']}, not {sample}: update its `scale`")
    if arch not in raw["arches"] or arch not in raw["wgs_5m_seconds"]:
        raise ValueError(f"{path.name} has no estimates for arch {arch!r}")
    measured: dict[str, float] = raw["wgs_5m_seconds"][arch]
    seconds = {label: value * raw["scale"] * time_factor for label, value in measured.items()}

    estimated = [i for i, label in enumerate(ladder.releases) if label in seconds]
    if not estimated:
        raise ValueError(f"{path.name} has no release estimates for arch {arch!r}")
    newest = ladder.releases[estimated[-1]]
    for index, label in enumerate(ladder.releases):
        for suffix in ("", FAST_SUFFIX) if ladder.has_fast(label) else ("",):
            if label + suffix in seconds:
                continue
            if index <= estimated[-1]:
                raise ValueError(f"{path.name} has no {arch} estimate for {label + suffix}")
            seconds[label + suffix] = seconds[newest + suffix]
    seconds[CANDIDATE] = seconds[newest]
    seconds[CANDIDATE_FAST] = seconds[newest + FAST_SUFFIX]
    seconds.update({label + NULL_SUFFIX: value for label, value in list(seconds.items())})

    costs = raw["arches"][arch]
    return Estimates(
        arm_seconds=seconds,
        run_overhead_seconds=costs["run_overhead_seconds"] * time_factor,
        index_switch_seconds={
            family: value * time_factor for family, value in raw["index_switch_seconds"].items()
        },
        fixed_seconds=raw["fixed_seconds"] * time_factor,
        dollars_per_hour=costs["dollars_per_hour"],
    )


@dataclass(frozen=True)
class Planner:
    """Everything needed to schedule, time and name one arch's jobs of one campaign."""

    arch: str
    campaign: str
    config: ArenaAnchor
    ladder: Ladder
    estimates: Estimates

    def __post_init__(self) -> None:
        for label in (self.config.anchor, *self.config.sentinels):
            if label not in self.ladder.releases:
                raise ValueError(f"arena_anchor names {label!r}, which is not on the ladder")

    def schedule(self, job: AnchorJob) -> AnchorSchedule:
        """The job's runs, in an order that differs between jobs and campaigns."""
        return build_anchor_schedule(
            job,
            self.ladder,
            anchor=self.config.anchor,
            seed=f"{self.campaign}/{self.arch}/{job.name}",
            arm_seconds=self.estimates.arm_seconds,
            gap_seconds=self.config.anchor_gap_minutes * 60,
        )

    def minutes(self, job: AnchorJob) -> float:
        """Expected length of `job`, rounds included."""
        return self.estimates.schedule_seconds(self.schedule(job)) / 60

    def round_seconds(self, job: AnchorJob) -> float:
        """Expected length of the job's first round, after the warmup."""
        schedule = self.schedule(job)
        return self.estimates.runs_seconds(schedule.rounds[0], loaded=schedule.anchor.family)

    def dollars(self, job: AnchorJob) -> float:
        """Expected instance cost of `job`."""
        return self.minutes(job) / 60 * self.estimates.dollars_per_hour

    def job(
        self, block: str, number: int, units: Sequence[Unit], rounds: int, *, checks: bool = False
    ) -> AnchorJob:
        """Build a job named after its block, number and contents.

        The hash keeps a re-planned job from being mistaken for an earlier one that held
        different arms: outputs are keyed by name, and existing outputs are not re-run.
        """
        draft = AnchorJob(self.arch, f"{block}-{number}-{'0' * 6}", rounds, tuple(units), checks)
        digest = hashlib.sha256(draft.to_spec().encode()).hexdigest()[:6]
        return replace(draft, name=f"{block}-{number}-{digest}")

    def check_length(self, job: AnchorJob) -> None:
        """Refuse a job expected to run longer than `max_minutes`.

        :raises ValueError: naming the job and its expected length.
        """
        minutes = self.minutes(job)
        if minutes > self.config.max_minutes:
            raise ValueError(
                f"{self.arch} job {job.name} would take about {minutes:.0f} min, above the "
                f"{self.config.max_minutes} min limit: {'+'.join(job.labels)}, {job.rounds} "
                "rounds. For a retime, split --labels over several campaigns; otherwise change "
                "`arena_anchor` in config/defaults.yaml and rebuild the image"
            )


def make_planner(
    config: WorkflowConfig,
    arch: str,
    releases: Iterable[str],
    *,
    campaign: str,
    time_factor: float = 1.0,
) -> Planner:
    """The planner `submit-arena-anchor` and the workflow both use.

    :param releases: every ladder release label, oldest first.
    :raises ValueError: as `load_estimates`, or if an aligner that runs on the arch has no
        estimate.
    """
    ladder = Ladder(
        DenseSaPolicy(
            tuple(releases), DENSE_SA_MIN_LABEL, config.arena.dense_sa_shift, STOCK_SA_SHIFT
        )
    )
    anchored = config.arena_anchor
    estimates = load_estimates(arch, ladder, sample=anchored.sample, time_factor=time_factor)
    runs_upstream = config.archs[arch].platform == X86_PLATFORM
    for label in ("bwa", "minibwa", *([UPSTREAM] if runs_upstream else [])):
        if label not in estimates.arm_seconds:
            raise ValueError(f"{ESTIMATES_PATH.name} has no {arch} estimate for {label}")
    return Planner(arch, campaign, anchored, ladder, estimates)


@dataclass(frozen=True)
class Block:
    """Arms to time the same number of rounds.

    :param name: prefix of its jobs' names.
    :param groups: the arms; see `Group`.
    :param rounds: measured rounds per arm.
    :param hosts: how many hosts each time every arm, or None to time each arm on one
        host and pack them into as few jobs as fit the target length.
    :param checks: give the block's first job the method checks (`AnchorJob.checks`).
    """

    name: str
    groups: tuple[Group, ...]
    rounds: int
    hosts: int | None = None
    checks: bool = False

    @property
    def units(self) -> tuple[Unit, ...]:
        """Every unit of every group."""
        return tuple(unit for group in self.groups for unit in group)


Observed = Mapping[str, Mapping[str, int]]
"""Usable runs by arm label (see `completed_rounds`), by job name."""


def backfill_blocks(planner: Planner) -> list[Block]:
    """Every past release, bwa, minibwa and, on x86, upstream bwa-mem2."""
    config, ladder = planner.config, planner.ladder
    by_family: dict[str, list[Group]] = {BLOCK_DENSE: [], BLOCK_STOCK: []}
    for release in ladder.releases:
        labels = [] if release == config.anchor else [release]
        labels += [release + FAST_SUFFIX] if ladder.has_fast(release) else []
        dense = ladder.arm(release).family == FAMILY_BWA_MEM2_DENSE
        if labels:
            by_family[BLOCK_DENSE if dense else BLOCK_STOCK].append(
                tuple((label,) for label in labels)
            )
    if UPSTREAM in planner.estimates.arm_seconds:
        by_family[BLOCK_STOCK].append(((UPSTREAM,),))
    comparators = tuple(((label,),) for label in ("bwa", "minibwa", *config.sentinels))
    return [
        Block(
            BLOCK_COMPARATORS,
            comparators,
            config.comparator_rounds,
            hosts=config.comparator_hosts,
            checks=True,
        ),
        *(Block(name, tuple(g), config.backfill_rounds) for name, g in by_family.items() if g),
    ]


def release_blocks(planner: Planner, new: str, previous: str) -> list[Block]:
    """A new release beside the one before it, in both modes, on several hosts.

    When `previous` is the anchor, nothing else in the jobs could show that the anchor
    had moved, so the newest sentinel older than it joins them.

    :param new: `CANDIDATE`, or the release's label once it is on the ladder.
    """
    config, ladder = planner.config, planner.ladder
    units = _side_by_side(ladder, new, previous)
    if new == CANDIDATE or ladder.has_fast(new):
        new_fast = CANDIDATE_FAST if new == CANDIDATE else new + FAST_SUFFIX
        if ladder.has_fast(previous):
            units += _side_by_side(ladder, new_fast, previous + FAST_SUFFIX)
        else:
            units.append((new_fast,))
    if previous == config.anchor:
        anchor_at = ladder.releases.index(config.anchor)
        older = [s for s in config.sentinels if ladder.releases.index(s) < anchor_at]
        units += [(max(older, key=ladder.releases.index),)] if older else []
    return [
        Block(
            BLOCK_RELEASE,
            tuple((unit,) for unit in units),
            config.release_rounds,
            hosts=config.release_hosts,
        )
    ]


def _side_by_side(ladder: Ladder, new: str, previous: str) -> list[Unit]:
    """A pair that runs back to back, or two units if the arms read different indexes."""
    if ladder.arm(new).family == ladder.arm(previous).family:
        return [(new, previous)]
    return [(new,), (previous,)]


def retime_blocks(planner: Planner, labels: Sequence[str]) -> list[Block]:
    """The named arms again, on as many hosts and rounds as bwa and minibwa get.

    :raises ValueError: if a label names no arm, or one that does not run on the arch.
    """
    config = planner.config
    for label in labels:
        planner.ladder.arm(label)
        if label not in planner.estimates.arm_seconds:
            raise ValueError(f"{label} does not run on {planner.arch}; choose others with --archs")
    groups = tuple(((label,),) for label in labels)
    return [Block("retime", groups, config.comparator_rounds, hosts=config.comparator_hosts)]


def plan_jobs(
    planner: Planner, blocks: Sequence[Block], observed: Observed | None = None
) -> list[AnchorJob]:
    """The jobs still needed to complete `blocks`.

    With nothing observed this is the whole plan. An arm counts as timed on a host once
    one job of its block completed all the block's rounds for it, so a job that stopped
    early is replaced by one holding only its short arms, with an anchor of its own. The
    method checks count as an arm of their block's first job, done once one job has every
    round of the file-versus-/dev/null pair and as many repeated anchor runs. New
    jobs are numbered after every observed one.

    :param observed: usable runs per arm of the campaign's existing jobs.
    :raises ValueError: if an arm cannot fit a job of `max_minutes`.
    """
    observed = observed or {}
    jobs: list[AnchorJob] = []
    for block in blocks:
        pattern = re.compile(rf"{re.escape(block.name)}-([0-9]+)-[0-9a-f]{{6}}")
        seen = [
            (int(m[1]), rounds)
            for name, rounds in observed.items()
            if (m := pattern.fullmatch(name))
        ]
        number = max((n for n, _ in seen), default=0) + 1
        timed_on = Counter(
            label for _, rounds in seen for label, count in rounds.items() if count >= block.rounds
        )

        def missing(
            unit: Unit, hosts: int = block.hosts or 1, timed_on: Counter[str] = timed_on
        ) -> int:
            return max(hosts - timed_on[label] for label in unit)

        if block.hosts is None:
            groups = [tuple(u for u in group if missing(u) > 0) for group in block.groups]
            jobs += _pack(planner, block, [group for group in groups if group], number)
            continue
        hosts = max(0, *(missing(unit) for unit in block.units))
        contents = [[u for u in block.units if missing(u) > host] for host in range(hosts)]
        measured = (*check_pair(planner.config.anchor), ROLE_REPEAT)
        checks = block.checks and not any(
            all(rounds.get(label, 0) >= block.rounds for label in measured) for _, rounds in seen
        )
        if checks:
            first = contents[0] if contents else []
            contents[:1] = [_with_index_switch(planner, block, first)]
        for index, units in enumerate(contents):
            jobs.append(
                planner.job(
                    block.name, number + index, units, block.rounds, checks=checks and index == 0
                )
            )
    for job in jobs:
        planner.check_length(job)
    return jobs


def _with_index_switch(planner: Planner, block: Block, units: list[Unit]) -> list[Unit]:
    """`units`, plus the block's quickest one on another index than the anchor if none is.

    One of the method checks measures the anchor after such a switch.
    """
    ladder = planner.ladder
    anchor_family = ladder.arm(planner.config.anchor).family

    def switches(unit: Unit) -> bool:
        return ladder.arm(unit[0]).family != anchor_family

    if any(switches(unit) for unit in units):
        return units
    quickest = min(
        filter(switches, block.units),
        key=lambda unit: sum(planner.estimates.arm_seconds[label] for label in unit),
    )
    return [*units, quickest]


def _pack(
    planner: Planner, block: Block, groups: Sequence[Group], first_number: int
) -> list[AnchorJob]:
    """Fill jobs to the target length, longest group first."""

    def length(group: Group) -> float:
        return planner.minutes(planner.job(block.name, 1, group, block.rounds))

    jobs: list[AnchorJob] = []
    for group in sorted(groups, key=lambda g: (-length(g), g)):
        for index, job in enumerate(jobs):
            units = (*job.units, *group)
            fuller = planner.job(block.name, first_number + index, units, block.rounds)
            if planner.minutes(fuller) <= planner.config.target_minutes:
                jobs[index] = fuller
                break
        else:
            number = first_number + len(jobs)
            jobs.append(planner.job(block.name, number, group, block.rounds))
    return jobs


def observed_rounds(directory: Path) -> dict[str, dict[str, int]]:
    """Usable runs (`completed_rounds`) per arm of every job in one arch's directory.

    Reads each `<job>/arena.tsv`; for a job that never finished, the fullest of the
    copies it saved after each round (`<job>/partial/<attempt>/arena.tsv`).
    """
    observed: dict[str, dict[str, int]] = {}
    for job_dir in sorted(path for path in directory.iterdir() if path.is_dir()):
        final = job_dir / "arena.tsv"
        tables = [final] if final.is_file() else sorted(job_dir.glob("partial/*/arena.tsv"))
        counts = [_table_rounds(table) for table in tables]
        observed[job_dir.name] = dict(max(counts, key=lambda c: sum(c.values()), default={}))
    return observed


def _table_rounds(table: Path) -> Counter[str]:
    with table.open(newline="") as handle:
        return completed_rounds(csv.DictReader(handle, delimiter="\t"))
