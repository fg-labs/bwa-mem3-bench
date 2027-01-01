"""Job specs, arms and run order of the anchored arena, and how its jobs are planned."""

from __future__ import annotations

import csv
from collections.abc import Mapping
from dataclasses import replace
from itertools import pairwise
from pathlib import Path

import pytest

from bwa_mem3_bench import REPO_ROOT, arena_plan
from bwa_mem3_bench.arena_anchor import (
    CANDIDATE,
    ROLE_ANCHOR,
    ROLE_ARM,
    ROLE_REPEAT,
    AnchorJob,
    AnchorSchedule,
    Ladder,
    build_anchor_schedule,
    check_campaign,
    completed_rounds,
    parse_jobs,
    times_candidate,
)
from bwa_mem3_bench.arena_arms import DENSE_SA_MIN_LABEL, FAMILY_BWA_MEM2_DENSE, DenseSaPolicy
from bwa_mem3_bench.arena_ladder import arena_releases
from bwa_mem3_bench.arena_plan import (
    Estimates,
    Planner,
    backfill_blocks,
    load_estimates,
    make_planner,
    observed_rounds,
    plan_jobs,
    release_blocks,
    retime_blocks,
)
from bwa_mem3_bench.workflow_config import STOCK_SA_SHIFT, load_config

CONFIG = load_config(Path(REPO_ROOT) / "config")
RELEASES = tuple(label for label, _ in arena_releases())
LADDER = Ladder(DenseSaPolicy(RELEASES, DENSE_SA_MIN_LABEL, 1, STOCK_SA_SHIFT))
ANCHOR = CONFIG.arena_anchor.anchor
SAMPLE = CONFIG.arena_anchor.sample
SHA = "abc1234def5678"


def _planner(arch: str = "m8a", time_factor: float = 1.0) -> Planner:
    return make_planner(CONFIG, arch, RELEASES, campaign="backfill", time_factor=time_factor)


def _job(*units: tuple[str, ...], rounds: int = 3, checks: bool = False) -> AnchorJob:
    return AnchorJob("m8a", "dense-1-0a1b2c", rounds, units, checks)


def _schedule(
    job: AnchorJob, seed: str = "s", gap: float = 1e9, seconds: Mapping[str, float] | None = None
) -> AnchorSchedule:
    times = seconds or _planner().estimates.arm_seconds
    return build_anchor_schedule(
        job, LADDER, anchor=ANCHOR, seed=seed, arm_seconds=times, gap_seconds=gap
    )


# --- specs -------------------------------------------------------------------


@pytest.mark.parametrize("checks", [False, True])
def test_a_job_survives_its_text_form(checks: bool) -> None:
    job = _job(("v180",), ("fg-labs-fast", "v190-fast"), checks=checks)
    assert AnchorJob.from_spec(job.to_spec()) == job


@pytest.mark.parametrize(
    "spec",
    [
        "m8a/dense-1-0a1b2c/3",
        "m8a/dense-1-0a1b2c/three/v180",
        "m8a/dense-1-0a1b2c/0/v180",
        "m8a/dense-1-0a1b2c/3/",
        "m8a/dense-1-0a1b2c/3/v180~v170~v160",
        "m8a/dense-1-0a1b2c/3/v180+v180",
        "m8a/dense-1-0a1b2c/3/v180;ls",
        "m8a/dense-1-0a1b2c/3/v180/check",
        "m8a/dense-1-0a1b2c/3/v180/checks/checks",
        "m8a/../3/v180",
        "M8A/dense-1-0a1b2c/3/v180",
    ],
)
def test_a_malformed_job_is_refused(spec: str) -> None:
    with pytest.raises(ValueError):  # noqa: PT011 -- each part has its own message
        AnchorJob.from_spec(spec)


def test_two_jobs_cannot_share_a_name_on_one_arch() -> None:
    spec = _job(("v180",)).to_spec()
    with pytest.raises(ValueError, match="repeat a name"):
        parse_jobs(f"{spec},{spec}")
    assert len(parse_jobs(f"{spec},{spec.replace('m8a', 'm8g')}")) == len({"m8a", "m8g"})


def test_a_candidate_campaign_must_name_the_sha() -> None:
    candidate = [CANDIDATE, "v190"]
    check_campaign(f"release-{SHA[:12]}", candidate, SHA)
    check_campaign("backfill", ["v180"], SHA)
    with pytest.raises(ValueError, match="must end with"):
        check_campaign("release", candidate, SHA)
    with pytest.raises(ValueError, match="bad anchored arena campaign"):
        check_campaign("a/b", ["v180"], SHA)
    assert times_candidate(["v180", "fg-labs-fast-null"])


# --- arms --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "binary", "mode", "dense", "writer"),
    [
        ("v120", "bwa-mem3.v120", "default", False, "bam"),
        ("v130-fast", "bwa-mem3.v130", "fast", True, "bam"),
        ("fg-labs-default", "bwa-mem2.fg-labs", "default", True, "bam"),
        ("fg-labs-fast", "bwa-mem2.fg-labs", "fast", True, "bam"),
        ("bwa", "bwa", "default", False, "sam"),
        ("minibwa", "minibwa", "default", False, "sam"),
        ("bwa-mem2-upstream", "bwa-mem2.upstream", "default", False, "sam"),
    ],
)
def test_arm_runs_the_right_binary_and_index(
    label: str, binary: str, mode: str, dense: bool, writer: str
) -> None:
    arm = LADDER.arm(label)
    assert (arm.binary, arm.mode, arm.dense, arm.writer) == (binary, mode, dense, writer)
    assert not arm.null_sink


def test_null_arm_differs_only_in_its_sink() -> None:
    assert LADDER.arm("v190-fast-null") == replace(
        LADDER.arm("v190-fast"), label="v190-fast-null", null_sink=True
    )


@pytest.mark.parametrize("label", ["v999", "bwa-fast", "v040-fast", "nope"])
def test_unknown_arms_are_refused(label: str) -> None:
    with pytest.raises(ValueError, match=label):
        LADDER.arm(label)


# --- schedule ----------------------------------------------------------------


def test_every_arm_run_sits_between_two_anchor_runs() -> None:
    schedule = _schedule(_job(("bwa",), ("v040",), ("v180",)), gap=600)
    runs = schedule.runs()
    assert runs[0] == schedule.warmup
    assert runs[-1].role == ROLE_ANCHOR
    for runs_in_round in schedule.rounds:
        assert runs_in_round[0].role == ROLE_ANCHOR
        arms = sorted(run.arm.label for run in runs_in_round if run.role == ROLE_ARM)
        assert arms == ["bwa", "v040", "v180"]
        assert [run.position for run in runs_in_round] == list(range(1, len(runs_in_round) + 1))


def test_the_anchor_reruns_once_the_gap_has_passed_but_never_twice_in_a_row() -> None:
    labels = ("v130", "v140", "v150", "v160")
    seconds = dict.fromkeys(labels, 100.0)
    for gap, anchors in ((1000, 1), (200, 2), (100, 4), (1, 4)):
        schedule = _schedule(_job(*((x,) for x in labels)), gap=gap, seconds=seconds)
        for runs in schedule.rounds:
            roles = [run.role for run in runs]
            assert roles.count(ROLE_ANCHOR) == anchors
            assert roles[-1] == ROLE_ARM
            assert (ROLE_ANCHOR, ROLE_ANCHOR) not in pairwise(roles)


def test_pairs_stay_adjacent_and_swap_their_lead_each_round() -> None:
    job = _job((CANDIDATE, "v190"), ("fg-labs-fast", "v190-fast"), ("v180",), rounds=4)
    leads = []
    for runs in _schedule(job, gap=1).rounds:
        labels = [run.arm.label for run in runs if run.role == ROLE_ARM]
        positions = {run.arm.label: run.position for run in runs if run.role == ROLE_ARM}
        assert abs(positions[CANDIDATE] - positions["v190"]) == 1
        assert abs(positions["fg-labs-fast"] - positions["v190-fast"]) == 1
        leads.append(labels.index(CANDIDATE) < labels.index("v190"))
    assert leads in ([True, False] * 2, [False, True] * 2)


def test_a_release_equal_to_the_anchor_is_still_timed_as_an_arm() -> None:
    runs = _schedule(_job((CANDIDATE, ANCHOR))).rounds[0]
    assert [run.role for run in runs if run.arm.label == ANCHOR] == [ROLE_ANCHOR, ROLE_ARM]


def test_arms_sharing_an_index_run_together() -> None:
    job = _job(("v040",), ("bwa",), ("v050",), ("minibwa",), ("v060",), rounds=6)
    for runs in _schedule(job).rounds:
        families = [run.arm.family for run in runs if run.role == ROLE_ARM]
        changes = sum(a != b for a, b in pairwise(families))
        assert changes == len(set(families)) - 1


def test_order_is_reproducible_and_depends_on_the_seed() -> None:
    job = _job(*((label,) for label in ("v130", "v140", "v150", "v160", "v170")))
    assert _schedule(job, seed="a") == _schedule(job, seed="a")
    assert _schedule(job, seed="a") != _schedule(job, seed="b")
    orders = {tuple(run.arm.label for run in runs) for runs in _schedule(job).rounds}
    assert len(orders) > 1


def test_a_pair_must_share_an_index() -> None:
    with pytest.raises(ValueError, match="same index"):
        _schedule(_job(("v120", "v130")))


@pytest.mark.parametrize("seed", [str(n) for n in range(8)])
def test_every_round_with_checks_is_followed_by_a_repeated_anchor(seed: str) -> None:
    schedule = _schedule(_job(("bwa",), ("v180",), checks=True), seed=seed)
    repeats = [(run.round, run.position) for run in schedule.runs() if run.role == ROLE_REPEAT]
    assert repeats == [(2, 2), (3, 2), (4, 2)]


def test_checks_repeat_the_anchor_after_an_index_switch_and_compare_sinks() -> None:
    runs = _schedule(_job(("bwa",), ("v180",), checks=True)).runs()
    repeats = 0
    for before, run, after in zip(runs, runs[1:], runs[2:], strict=False):
        if run.role == ROLE_ANCHOR:
            switched = before.arm.family != FAMILY_BWA_MEM2_DENSE
            assert (after.role == ROLE_REPEAT) == switched
            repeats += switched
    assert repeats
    arms = [run.arm.label for run in runs if run.role == ROLE_ARM]
    assert arms.count("v190-fast") == arms.count("v190-fast-null") == arms.count("bwa")


# --- planning ----------------------------------------------------------------


@pytest.mark.parametrize("arch", ["m8a", "m8g"])
def test_backfill_times_everything_within_the_length_limits(arch: str) -> None:
    planner = _planner(arch)
    config = CONFIG.arena_anchor
    jobs = plan_jobs(planner, backfill_blocks(planner))
    assert len({job.name for job in jobs}) == len(jobs)
    assert all(planner.minutes(job) <= config.target_minutes for job in jobs)

    rounds: dict[str, list[int]] = {}
    for job in jobs:
        for label in job.labels:
            rounds.setdefault(label, []).append(job.rounds)
    expected = {r for r in RELEASES if r != ANCHOR}
    expected |= {f"{r}-fast" for r in RELEASES[RELEASES.index("v050") :]}
    expected |= {"bwa", "minibwa"} | ({"bwa-mem2-upstream"} if arch == "m8a" else set())
    assert set(rounds) == expected
    comparators = [config.comparator_rounds] * config.comparator_hosts
    for label, counts in rounds.items():
        if label in ("bwa", "minibwa"):
            assert counts == comparators
        elif label in config.sentinels:
            assert counts == [*comparators, config.backfill_rounds]
        else:
            assert counts == [config.backfill_rounds]


def test_only_the_first_comparator_job_runs_the_checks() -> None:
    planner = _planner()
    jobs = plan_jobs(planner, backfill_blocks(planner))
    assert [job.name.rsplit("-", 1)[0] for job in jobs if job.checks] == ["comparators-1"]


def test_both_modes_of_a_release_share_a_job() -> None:
    planner = _planner("m8g")
    for job in plan_jobs(planner, backfill_blocks(planner)):
        if job.name.startswith(("dense", "stock")):
            for label in job.labels:
                if label.endswith("-fast") and label != f"{ANCHOR}-fast":
                    assert label.removesuffix("-fast") in job.labels


def test_a_release_after_the_anchor_brings_a_sentinel() -> None:
    planner = _planner()
    jobs = plan_jobs(planner, release_blocks(planner, CANDIDATE, ANCHOR))
    assert len(jobs) == CONFIG.arena_anchor.release_hosts
    assert {job.units for job in jobs} == {
        ((CANDIDATE, "v190"), ("fg-labs-fast", "v190-fast"), ("v180",))
    }


def test_a_later_release_needs_no_sentinel() -> None:
    releases = (*RELEASES, "v200")
    planner = make_planner(CONFIG, "m8a", releases, campaign="release")
    jobs = plan_jobs(planner, release_blocks(planner, CANDIDATE, "v200"))
    assert {job.units for job in jobs} == {((CANDIDATE, "v200"), ("fg-labs-fast", "v200-fast"))}


def test_a_release_whose_predecessor_has_no_fast_mode_or_other_index() -> None:
    planner = _planner()

    def units(new: str, previous: str) -> tuple[tuple[str, ...], ...]:
        (block,) = release_blocks(planner, new, previous)
        return block.units

    assert units("v040", "v030") == (("v040", "v030"),)
    assert units("v050", "v040") == (("v050", "v040"), ("v050-fast",))
    # v130 is the first release on the dense index, so the two cannot run back to back.
    assert units("v130", "v120") == (("v130",), ("v120",), ("v130-fast",), ("v120-fast",))


def test_a_job_that_cannot_fit_is_refused() -> None:
    planner = _planner(time_factor=3)
    with pytest.raises(ValueError, match="above the 150 min limit"):
        plan_jobs(planner, backfill_blocks(planner))


def test_a_slower_estimate_splits_work_into_differently_named_jobs() -> None:
    planner, slower = _planner(), _planner(time_factor=1.2)
    before = plan_jobs(planner, backfill_blocks(planner))
    after = plan_jobs(slower, backfill_blocks(slower))
    assert len(after) > len(before)
    by_name = {job.name: job.units for job in before}
    assert all(by_name.get(job.name, job.units) == job.units for job in after)


def test_estimates_cover_new_releases_but_not_gaps(tmp_path: Path) -> None:
    releases = (*RELEASES, "v200")
    ladder = Ladder(replace(LADDER.dense, release_labels=releases))
    seconds = load_estimates("m8a", ladder, sample=SAMPLE).arm_seconds
    assert seconds["v200"] == seconds["v190"]
    source = Path(REPO_ROOT) / "config" / "arena_anchor_estimates.yaml"
    path = tmp_path / "estimates.yaml"
    for line, label in (("    v110: 41.6\n", "v110"), ("    v190-fast: 8.5\n", "v190-fast")):
        path.write_text(source.read_text().replace(line, ""))
        with pytest.raises(ValueError, match=f"no m8a estimate for {label}"):
            load_estimates("m8a", LADDER, sample=SAMPLE, path=path)
    with pytest.raises(ValueError, match="is for wgs-20M, not wgs-40M"):
        load_estimates("m8a", LADDER, sample="wgs-40M")


def test_an_aligner_that_runs_on_the_arch_needs_an_estimate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = Path(REPO_ROOT) / "config" / "arena_anchor_estimates.yaml"
    path = tmp_path / "estimates.yaml"
    path.write_text(source.read_text().replace("    bwa-mem2-upstream: 90.1\n", ""))
    full = load_estimates

    def from_copy(arch: str, ladder: Ladder, **options: object) -> Estimates:
        return full(arch, ladder, path=path, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(arena_plan, "load_estimates", from_copy)
    with pytest.raises(ValueError, match="no m8a estimate for bwa-mem2-upstream"):
        _planner("m8a")
    assert "bwa-mem2-upstream" not in _planner("m8g").estimates.arm_seconds


def test_a_jobs_length_adds_up_every_run_and_index_switch() -> None:
    estimates = Estimates(
        arm_seconds={"v190": 10.0, "v180": 20.0, "bwa": 100.0},
        run_overhead_seconds=1.0,
        index_switch_seconds={"bwa-mem2-dense": 1000.0, "bwa": 2000.0},
        fixed_seconds=60.0,
        dollars_per_hour=2.0,
    )
    planner = replace(_planner(), estimates=estimates)
    job = _job(("bwa",), ("v180",), rounds=1)
    # Warmup, opening and closing anchor; v180; bwa: five runs. The index is first read by
    # the warmup, then changes to bwa's and back, whichever of the two arms is first.
    seconds = 60 + 3 * 10 + 20 + 100 + 5 * 1 + 2 * 1000 + 2000
    assert planner.minutes(job) == pytest.approx(seconds / 60)
    assert planner.dollars(job) == pytest.approx(seconds / 3600 * 2)


# --- resuming ----------------------------------------------------------------


def _write_table(path: Path, rows: list[tuple[str, str, str]]) -> None:
    path.parent.mkdir(parents=True)
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t")
        writer.writerow(["label", "role", "status"])
        writer.writerows(rows)


def _table(runs: str) -> list[dict[str, str]]:
    """Table rows from their roles in order; `!` marks a failed run."""
    return [
        {
            "label": "bwa" if run.startswith("arm") else "v190",
            "role": run.rstrip("!"),
            "status": "failed" if run.endswith("!") else "ok",
        }
        for run in runs.split()
    ]


def _complete(planner: Planner, jobs: list[AnchorJob]) -> dict[str, dict[str, int]]:
    """What `observed_rounds` reports once every job has finished, check arms included."""
    return {
        job.name: dict(
            completed_rounds(
                {"label": run.arm.label, "role": run.role, "status": "ok"}
                for run in planner.schedule(job).runs()
            )
        )
        for job in jobs
    }


def test_a_finished_campaign_has_nothing_left_to_run() -> None:
    planner = _planner()
    blocks = backfill_blocks(planner)
    assert plan_jobs(planner, blocks, _complete(planner, plan_jobs(planner, blocks))) == []


def test_jobs_of_different_plans_count_together_even_with_the_same_number() -> None:
    planner = _planner()
    bwa, minibwa = (retime_blocks(planner, [label]) for label in ("bwa", "minibwa"))
    jobs = [*plan_jobs(planner, bwa), *plan_jobs(planner, minibwa)]
    done = _complete(planner, jobs)
    assert len(done) == len(jobs) > len({name.rsplit("-", 1)[0] for name in done})
    assert plan_jobs(planner, bwa, done) == plan_jobs(planner, minibwa, done) == []


def test_resuming_runs_only_the_short_arms_under_new_names() -> None:
    planner = _planner()
    blocks = backfill_blocks(planner)
    jobs = plan_jobs(planner, blocks)
    done = _complete(planner, jobs)
    comparators, dense = (
        next(job.name for job in jobs if job.name.startswith(block))
        for block in ("comparators-2", "dense-1")
    )
    done[comparators]["bwa"] = 1
    done[dense]["v150-fast"] = 2
    left = plan_jobs(planner, blocks, done)
    assert [(job.units, job.rounds) for job in left] == [((("bwa",),), 2), ((("v150-fast",),), 3)]
    assert not {job.name for job in left} & set(done)
    assert not any(job.checks for job in left)


@pytest.mark.parametrize("lost", ["the job", "its rounds", "the null arm", "the repeats"])
def test_resuming_plans_checks_that_never_completed(lost: str) -> None:
    planner = _planner()
    blocks = backfill_blocks(planner)
    jobs = plan_jobs(planner, blocks)
    done = _complete(planner, jobs)
    first = jobs[0]
    if lost == "the job":
        del done[first.name]
    elif lost == "its rounds":
        done[first.name] = {}
    else:
        done[first.name]["v190-fast-null" if lost == "the null arm" else ROLE_REPEAT] = 1
    (again,) = plan_jobs(planner, blocks, done)
    assert again.checks
    # With every arm timed, one that switches index still has to carry the checks.
    assert again.units == (first.units if lost in ("the job", "its rounds") else (("minibwa",),))
    done |= _complete(planner, [again])
    assert plan_jobs(planner, blocks, done) == []


def test_resumed_checks_keep_an_arm_that_switches_index() -> None:
    planner = _planner()
    blocks = backfill_blocks(planner)
    jobs = plan_jobs(planner, blocks)
    done = _complete(planner, jobs)
    done[jobs[0].name] |= {"v180": 1, "v190-fast-null": 1}
    (again,) = plan_jobs(planner, blocks, done)
    assert again.checks
    assert again.units == (("v180",), ("minibwa",))
    assert any(run.role == ROLE_REPEAT for run in planner.schedule(again).runs())


def test_resuming_a_pair_runs_both_of_its_arms() -> None:
    planner = _planner()
    blocks = release_blocks(planner, CANDIDATE, ANCHOR)
    jobs = plan_jobs(planner, blocks)
    done = _complete(planner, jobs)
    done[jobs[0].name]["v190"] = 4
    assert [job.units for job in plan_jobs(planner, blocks, done)] == [((CANDIDATE, "v190"),)]


def test_observed_rounds_read_the_final_table_or_the_fullest_partial(tmp_path: Path) -> None:
    ok, anchor = ("bwa", "arm", "ok"), ("v190", "anchor", "ok")
    _write_table(tmp_path / "a" / "arena.tsv", [anchor, ok, anchor])
    _write_table(tmp_path / "a" / "partial" / "x-1" / "arena.tsv", [anchor, ok, ok, anchor])
    _write_table(tmp_path / "b" / "partial" / "x-1" / "arena.tsv", [anchor, ok, anchor])
    _write_table(tmp_path / "b" / "partial" / "x-2" / "arena.tsv", [anchor, ok, ok, anchor])
    (tmp_path / "c").mkdir()
    assert observed_rounds(tmp_path) == {"a": {"bwa": 1}, "b": {"bwa": 2}, "c": {}}


@pytest.mark.parametrize(
    ("runs", "usable"),
    [
        ("warmup anchor arm anchor", 1),
        ("warmup anchor arm! anchor", 0),
        ("warmup arm anchor", 0),
        ("anchor! arm anchor arm anchor", 1),
        ("anchor arm anchor! arm anchor arm anchor", 1),
        # A table saved before the closing anchor ran.
        ("anchor arm anchor arm", 1),
        # The repeated anchor is a check, not a reference.
        ("anchor! anchor-repeat arm anchor", 0),
        ("anchor anchor-repeat! arm anchor", 1),
    ],
)
def test_an_arm_run_counts_only_between_two_good_anchor_runs(runs: str, usable: int) -> None:
    assert completed_rounds(_table(runs))["bwa"] == usable


@pytest.mark.parametrize(
    ("runs", "usable"),
    [
        ("warmup anchor arm anchor anchor-repeat", 1),
        ("anchor anchor-repeat arm anchor anchor-repeat", 2),
        ("anchor anchor-repeat! arm anchor anchor-repeat", 1),
        # Nothing to compare the repeat with.
        ("anchor! anchor-repeat arm anchor", 0),
    ],
)
def test_a_repeated_anchor_counts_only_after_a_good_anchor_run(runs: str, usable: int) -> None:
    assert completed_rounds(_table(runs))[ROLE_REPEAT] == usable


def test_retime_uses_the_comparator_hosts_and_rounds() -> None:
    planner = _planner()
    jobs = plan_jobs(planner, retime_blocks(planner, ["minibwa"]))
    config = CONFIG.arena_anchor
    assert [(job.units, job.rounds) for job in jobs] == [
        ((("minibwa",),), config.comparator_rounds)
    ] * config.comparator_hosts


def test_an_arm_that_does_not_run_on_the_arch_cannot_be_retimed() -> None:
    with pytest.raises(ValueError, match="bwa-mem2-upstream does not run on m8g"):
        retime_blocks(_planner("m8g"), ["bwa-mem2-upstream"])
    with pytest.raises(ValueError, match="'nope' names no arena arm"):
        retime_blocks(_planner("m8a"), ["nope"])


def test_planner_refuses_an_anchor_off_the_ladder() -> None:
    config = replace(CONFIG.arena_anchor, anchor="v999")
    with pytest.raises(ValueError, match="'v999', which is not on the ladder"):
        Planner("m8a", "backfill", config, LADDER, _planner().estimates)
