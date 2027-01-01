"""Jobs, arms and run order of the anchored arena (`workflow/rules/arena_anchor.smk`).

The anchored arena times every aligner against ONE fixed bwa-mem3 release (the
*anchor*) instead of fitting the whole ladder into one job. Each job times a few
arms with the anchor run between them on the same host, so each run becomes a
ratio to the anchor runs either side of it. Those ratios are comparable between
jobs, hosts and campaigns; raw wall times are not.

A job's arms travel from the planner (`arena_plan`) to the workflow as a compact
text spec, because Snakemake workers re-parse the workflow and only see `--config`::

    <arch>/<name>/<rounds>/<unit>[+<unit>...][/checks]

A unit is one arm label, or two joined by `~` that run back to back in every round.
"""

from __future__ import annotations

import random
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from bwa_mem3_bench.arena_arms import (
    FAMILY_BWA,
    FAMILY_MINIBWA,
    DenseSaPolicy,
    index_family,
    output_writer,
)

FAST_SUFFIX = "-fast"
NULL_SUFFIX = "-null"
"""Label suffix of a check arm whose output goes to /dev/null instead of a file."""

CANDIDATE = "fg-labs-default"
CANDIDATE_FAST = "fg-labs-fast"
CANDIDATE_BINARY = "bwa-mem2.fg-labs"
UPSTREAM = "bwa-mem2-upstream"
UPSTREAM_BINARY = "bwa-mem2.upstream"

FAST_MIN_LABEL = "v050"
"""The first release with `--fast`."""

ROLE_WARMUP = "warmup"
ROLE_ANCHOR = "anchor"
ROLE_ARM = "arm"
ROLE_REPEAT = "anchor-repeat"
"""A second anchor run straight after an index switch, in a job with `checks`: it
shows whether the first one still paid for the switch. Never part of a ratio."""

STATUS_OK = "ok"
STATUS_FAILED = "failed"

CHECKS_FIELD = "checks"
CAMPAIGN_PATTERN = r"[A-Za-z][A-Za-z0-9._-]*"
_ARCH = re.compile(r"[a-z][a-z0-9]*")
JOB_NAME_PATTERN = r"[a-z][a-z0-9]*-[0-9]+-[0-9a-f]{6}"
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")
_MAX_UNIT = 2
_SPEC_FIELDS = 4

Unit = tuple[str, ...]
"""One arm label, or two that run back to back."""


@dataclass(frozen=True)
class AnchorArm:
    """One thing the anchored arena times.

    :param label: the arm's label (`v180`, `v180-fast`, `bwa`, `fg-labs-default` ...).
    :param binary: the executable.
    :param mode: `default` or `fast`.
    :param family: the index family it reads (`arena_arms.FAMILY_*`).
    :param dense: whether it reads the densified index copy.
    :param writer: `arena_arms.WRITER_BAM` or `WRITER_SAM`.
    :param null_sink: whether its output is discarded rather than written to a file.
    """

    label: str
    binary: str
    mode: str
    family: str
    dense: bool
    writer: str
    null_sink: bool = False


@dataclass(frozen=True)
class Ladder:
    """The releases an anchored job may name, and which index each reads.

    :param dense: every release label, oldest first, and which read the densified index.
    """

    dense: DenseSaPolicy

    @property
    def releases(self) -> tuple[str, ...]:
        """Every release label, oldest first."""
        return self.dense.release_labels

    def has_fast(self, release: str) -> bool:
        """Whether `release` supports `--fast`."""
        return self.releases.index(release) >= self.releases.index(FAST_MIN_LABEL)

    def arm(self, label: str) -> AnchorArm:
        """The arm `label` names.

        :raises ValueError: if no such arm exists.
        """
        base = label.removesuffix(NULL_SUFFIX)
        release = base.removesuffix(FAST_SUFFIX)
        mode = "fast" if base.endswith(FAST_SUFFIX) else "default"
        if base in ("bwa", "minibwa"):
            binary = base
        elif base == UPSTREAM:
            binary = UPSTREAM_BINARY
        elif base in (CANDIDATE, CANDIDATE_FAST):
            binary = CANDIDATE_BINARY
        elif release not in self.releases:
            raise ValueError(f"{label!r} names no arena arm")
        elif mode == "fast" and not self.has_fast(release):
            raise ValueError(f"{label!r}: {release} predates --fast ({FAST_MIN_LABEL})")
        else:
            binary = f"bwa-mem3.{release}"
        dense = self.dense.uses_dense_sa(base, binary)
        return AnchorArm(
            label=label,
            binary=binary,
            mode=mode,
            family=index_family(binary, dense=dense),
            dense=dense,
            writer=output_writer(base, binary),
            null_sink=label != base,
        )


@dataclass(frozen=True)
class AnchorJob:
    """One Batch job of the anchored arena.

    :param arch: the arena arch it runs on.
    :param name: `<block>-<number>-<hash>`, unique within a campaign and arch.
    :param rounds: measured rounds per arm.
    :param units: the arms, grouped into `Unit`s.
    :param checks: also run the method checks: `--fast` to a file and to /dev/null,
        and a repeated anchor run after every index switch.
    """

    arch: str
    name: str
    rounds: int
    units: tuple[Unit, ...]
    checks: bool = False

    def __post_init__(self) -> None:
        if not _ARCH.fullmatch(self.arch):
            raise ValueError(f"anchored arena job: bad arch {self.arch!r}")
        if not re.fullmatch(JOB_NAME_PATTERN, self.name):
            raise ValueError(f"anchored arena job: bad name {self.name!r}")
        if self.rounds < 1:
            raise ValueError(f"{self.name}: rounds must be >= 1; got {self.rounds}")
        if not self.units or any(not 1 <= len(unit) <= _MAX_UNIT for unit in self.units):
            raise ValueError(f"{self.name}: each unit must be one label or a pair")
        for label in self.labels:
            if not _LABEL.fullmatch(label):
                raise ValueError(f"{self.name}: bad label {label!r}")
        if len(set(self.labels)) != len(self.labels):
            raise ValueError(f"{self.name}: a label appears twice: {list(self.labels)}")

    @property
    def labels(self) -> tuple[str, ...]:
        """Every label the job was asked to time, without the check arms."""
        return tuple(label for unit in self.units for label in unit)

    @property
    def runs_candidate(self) -> bool:
        """Whether the job times the image's own build."""
        return times_candidate(self.labels)

    def to_spec(self) -> str:
        """The job as text; `from_spec` reads it back."""
        units = "+".join("~".join(unit) for unit in self.units)
        spec = f"{self.arch}/{self.name}/{self.rounds}/{units}"
        return f"{spec}/{CHECKS_FIELD}" if self.checks else spec

    @classmethod
    def from_spec(cls, spec: str) -> AnchorJob:
        """Parse `to_spec`'s text.

        :raises ValueError: if it is malformed.
        """
        fields = spec.split("/")
        checks = fields[_SPEC_FIELDS:] == [CHECKS_FIELD]
        if checks:
            fields.pop()
        if len(fields) != _SPEC_FIELDS or not fields[2].isdecimal():
            raise ValueError(
                f"bad anchored arena job {spec!r}; expected "
                "<arch>/<name>/<rounds>/<label>[~<label>][+...][/checks]"
            )
        arch, name, rounds, units = fields
        return cls(
            arch=arch,
            name=name,
            rounds=int(rounds),
            units=tuple(tuple(unit.split("~")) for unit in units.split("+")),
            checks=checks,
        )


def parse_jobs(text: str) -> tuple[AnchorJob, ...]:
    """Parse a comma-separated list of job specs.

    :raises ValueError: if a spec is malformed or an (arch, name) repeats.
    """
    jobs = tuple(AnchorJob.from_spec(spec) for spec in text.split(",") if spec)
    keys = [(job.arch, job.name) for job in jobs]
    if len(set(keys)) != len(keys):
        raise ValueError(f"anchored arena jobs repeat a name: {sorted(keys)}")
    return jobs


def times_candidate(labels: Iterable[str]) -> bool:
    """Whether any of the labels is the image's own build."""
    return any(label.removesuffix(NULL_SUFFIX) in (CANDIDATE, CANDIDATE_FAST) for label in labels)


def completed_rounds(rows: Iterable[Mapping[str, str]]) -> Counter[str]:
    """Usable runs per arm in a job's table, and of the repeated anchor (`ROLE_REPEAT`).

    A run is usable if it succeeded and so did the anchor runs on both sides of it, as
    its result is a ratio to them. The last arms of a table saved before the job ended
    have no anchor run after them, so they do not count. A repeated anchor run is
    compared with the anchor run before it, so only that one must have succeeded too.

    :param rows: `arena.tsv` rows, in order.
    """
    usable: Counter[str] = Counter()
    since_anchor: list[str] = []
    anchored = False
    for row in rows:
        ok = row["status"] == STATUS_OK
        if row["role"] == ROLE_ANCHOR:
            if ok and anchored:
                usable.update(since_anchor)
            since_anchor, anchored = [], ok
        elif row["role"] == ROLE_ARM and ok:
            since_anchor.append(row["label"])
        elif row["role"] == ROLE_REPEAT and ok and anchored:
            usable[ROLE_REPEAT] += 1
    return usable


def check_campaign(campaign: str, labels: Iterable[str], sha: str) -> None:
    """Refuse a campaign name that could mix up results.

    A campaign that times the image's own build must carry that build's SHA: its
    outputs are keyed by campaign, so a second candidate under the same name would
    find the first one's outputs and be skipped as already done.

    :param labels: every arm the campaign times.
    :param sha: the fg-labs SHA whose image runs the jobs.
    :raises ValueError: if the name is malformed or lacks the SHA.
    """
    if not re.fullmatch(CAMPAIGN_PATTERN, campaign):
        raise ValueError(
            f"bad anchored arena campaign {campaign!r}: use letters, digits, '.', '_' and '-', "
            "starting with a letter"
        )
    if times_candidate(labels) and not campaign.endswith(f"-{sha[:12]}"):
        raise ValueError(
            f"anchored arena campaign {campaign!r} times the candidate build, so its name must "
            f"end with -{sha[:12]}"
        )


@dataclass(frozen=True)
class AnchorRun:
    """One invocation in an anchored job.

    :param round: 0 for the discarded warmup; round N+1, position 1 is the closing anchor.
    :param position: 1-based position within the round.
    :param role: one of the `ROLE_*` constants.
    :param arm: what runs.
    """

    round: int
    position: int
    role: str
    arm: AnchorArm


@dataclass(frozen=True)
class AnchorSchedule:
    """An anchored job's runs, in order.

    Every round starts with an anchor run, which also closes the round before it.

    :param anchor: the anchor arm.
    :param rounds: each measured round's runs.
    :param checks: whether the job runs the method checks (`AnchorJob.checks`).
    """

    anchor: AnchorArm
    rounds: tuple[tuple[AnchorRun, ...], ...]
    checks: bool = False

    @property
    def warmup(self) -> AnchorRun:
        """The discarded first run."""
        return AnchorRun(0, 1, ROLE_WARMUP, self.anchor)

    def closing(self, rounds_done: int) -> list[AnchorRun]:
        """What closes a job after `rounds_done` rounds: an anchor run, as opens a round.

        Nothing if no round ran, as there is then no arm to compare with it.
        """
        if not rounds_done:
            return []
        loaded = self.rounds[rounds_done - 1][-1].arm.family
        steps = _anchor_steps(self.anchor, loaded, repeat=self.checks)
        return [AnchorRun(rounds_done + 1, i, *step) for i, step in enumerate(steps, start=1)]

    def runs(self) -> list[AnchorRun]:
        """Every run of a job that completes all its rounds."""
        measured = [run for runs in self.rounds for run in runs]
        return [self.warmup, *measured, *self.closing(len(self.rounds))]


def check_pair(anchor: str) -> Unit:
    """The anchor's `--fast` mode writing to a file and to /dev/null."""
    fast = f"{anchor}{FAST_SUFFIX}"
    return (fast, f"{fast}{NULL_SUFFIX}")


def job_units(job: AnchorJob, anchor: str) -> tuple[Unit, ...]:
    """The job's units plus, for a job with `checks`, the file-versus-/dev/null pair."""
    if not job.checks:
        return job.units
    pair = check_pair(anchor)
    if repeated := set(pair) & set(job.labels):
        raise ValueError(f"{job.name}: a job with checks already times {sorted(repeated)}")
    return (*job.units, pair)


def _anchor_steps(anchor: AnchorArm, loaded: str, *, repeat: bool) -> list[tuple[str, AnchorArm]]:
    """An anchor run, and a second one if `repeat` and the last run read another index."""
    steps = [(ROLE_ANCHOR, anchor)]
    if repeat and loaded != anchor.family:
        steps.append((ROLE_REPEAT, anchor))
    return steps


def build_anchor_schedule(  # noqa: PLR0913 -- every knob is a distinct scheduling input
    job: AnchorJob,
    ladder: Ladder,
    *,
    anchor: str,
    seed: str,
    arm_seconds: Mapping[str, float],
    gap_seconds: float,
) -> AnchorSchedule:
    """Order a job's runs.

    Each round runs the anchor, then every unit once. Units are grouped by index
    family, since switching index means re-reading ~28 GB from disk; the order of
    the families, and of the units within one, is a fresh seeded shuffle each round.
    The two arms of a pair swap the lead every round. Another anchor run is inserted
    once `gap_seconds` of arm time has passed since the last one, except at the end
    of a round, where the next round's anchor follows anyway.

    :param anchor: the anchor's label.
    :param seed: shuffle seed; the same arguments always give the same schedule.
    :param arm_seconds: expected seconds per run, by label.
    :param gap_seconds: arm time after which the anchor runs again.
    :raises ValueError: on an unknown label, or a pair spanning two index families.
    """
    rng = random.Random(seed)
    anchor_arm = ladder.arm(anchor)
    families: dict[str, list[tuple[AnchorArm, ...]]] = {}
    for unit in job_units(job, anchor):
        arms = tuple(ladder.arm(label) for label in unit)
        if len({arm.family for arm in arms}) != 1:
            raise ValueError(f"{job.name}: {'~'.join(unit)} do not read the same index")
        families.setdefault(arms[0].family, []).append(arms)

    lead_flip = rng.random() < 0.5  # noqa: PLR2004 -- a fair coin
    rounds: list[tuple[AnchorRun, ...]] = []
    loaded = anchor_arm.family
    for number in range(1, job.rounds + 1):
        order: list[tuple[AnchorArm, ...]] = []
        family_order = rng.sample(sorted(families), len(families))
        if job.checks and family_order[-1] == anchor_arm.family:
            # End the round on another index, so that the next anchor run follows a switch.
            family_order.reverse()
        for family in family_order:
            units = sorted(families[family], key=lambda arms: arms[0].label)
            order += rng.sample(units, len(units))

        steps = _anchor_steps(anchor_arm, loaded, repeat=job.checks)
        since_anchor = 0.0
        for index, arms in enumerate(order):
            swap = (number % 2 == 1) != lead_flip
            steps += [(ROLE_ARM, arm) for arm in (arms[::-1] if swap else arms)]
            since_anchor += sum(arm_seconds[arm.label] for arm in arms)
            loaded = arms[0].family
            if since_anchor >= gap_seconds and index < len(order) - 1:
                steps += _anchor_steps(anchor_arm, loaded, repeat=job.checks)
                since_anchor = 0.0
        rounds.append(
            tuple(AnchorRun(number, i, role, arm) for i, (role, arm) in enumerate(steps, start=1))
        )
    return AnchorSchedule(anchor=anchor_arm, rounds=tuple(rounds), checks=job.checks)


def index_files(arm: AnchorArm, ref: str, dense_ref: str) -> list[str]:
    """The index files an arm reads, as the untimed prewarm before its run reads them."""
    if arm.family == FAMILY_BWA:
        return [f"{ref}.bwt", f"{ref}.sa", f"{ref}.pac"]
    if arm.family == FAMILY_MINIBWA:
        return [f"{ref}.l2b", f"{ref}.mbw"]
    base = dense_ref if arm.dense else ref
    return [f"{base}.0123", f"{base}.bwt.2bit.64", f"{base}.pac"]
