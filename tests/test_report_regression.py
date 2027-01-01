"""Test bench regression: pass/fail gating vs fg-labs golden + vs-upstream budget."""

import json
from pathlib import Path

import pandas as pd
import pytest

from bwa_mem3_bench.registry import DivergenceEntry
from bwa_mem3_bench.report import regression
from bwa_mem3_bench.report.regression import _baseline_budget, _gate1_failures, check_regression
from bwa_mem3_bench.storage.sqlite import (
    connect,
    upsert_accuracy,
    upsert_comparison,
    upsert_run,
    upsert_trial,
)


def _seed(db: Path, golden_pct: float, perf_delta_pct: float) -> None:
    conn = connect(db)
    upsert_run(conn, fg_labs_sha="new", status="complete")
    upsert_run(conn, fg_labs_sha="old", status="complete")
    upsert_trial(
        conn,
        fg_labs_sha="old",
        sample="smoke-1M",
        arch="c7g",
        rep=1,
        wall_seconds=100.0,
        max_rss_mb=1000.0,
        cpu_time=400.0,
        io_read_mb=10.0,
        io_write_mb=5.0,
        mean_load=300.0,
        reads_processed=2000,
        instance_type=None,
        availability_zone=None,
        spot_price=None,
        status="ok",
    )
    new_trial = upsert_trial(
        conn,
        fg_labs_sha="new",
        sample="smoke-1M",
        arch="c7g",
        rep=1,
        wall_seconds=100.0 * (1 + perf_delta_pct / 100.0),
        max_rss_mb=1000.0,
        cpu_time=400.0,
        io_read_mb=10.0,
        io_write_mb=5.0,
        mean_load=300.0,
        reads_processed=2000,
        instance_type=None,
        availability_zone=None,
        spot_price=None,
        status="ok",
    )
    upsert_comparison(
        conn,
        trial_id=new_trial,
        kind="vs-golden",
        concordant=int(2000 * golden_pct / 100),
        total=2000,
        concordance_pct=golden_pct,
        by_class_json=json.dumps({}),
    )
    conn.close()


def test_regression_passes_when_concordant_and_fast(tmp_path: Path) -> None:
    db = tmp_path / "b.db"
    _seed(db, golden_pct=99.9995, perf_delta_pct=-3.0)
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is True
    assert "PASS" in report


def test_regression_fails_on_concordance_below_threshold(tmp_path: Path) -> None:
    db = tmp_path / "b.db"
    _seed(db, golden_pct=99.99, perf_delta_pct=-1.0)
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is False
    assert "FAIL" in report


def test_regression_fails_on_perf_regression_over_5_percent(tmp_path: Path) -> None:
    """A real >5% regression fails -- but only with enough reps to form a range.

    Uses multiple, non-overlapping reps (~7% over): a single-rep delta is now
    correctly `noisy`, see `test_single_rep_cell_is_noisy_not_regression`.
    """
    db = tmp_path / "b.db"
    _seed_multi(db, new_walls=[107, 108, 109], prev_walls=[100, 100.5, 101])
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is False
    assert "FAIL" in report
    assert "REGRESSION" in report


def _seed_multi(  # noqa: PLR0913 — a fixture builder; each axis is exercised
    db: Path,
    *,
    new_walls: list[float],
    prev_walls: list[float],
    golden_pct: float = 99.9999,
    new_variant: str | None = None,
    prev_variant: str | None = None,
    golden_reps: set[int] | None = None,
    golden_reference: str | None | dict[int, str | None] = None,
    golden_pcts: dict[int, float] | None = None,
) -> None:
    """Seed multi-rep wall_seconds for one (sample, arch) cell on each SHA.

    ``golden_reps`` names the new-SHA reps that get a vs-golden comparison
    (default: every rep). ``golden_reference`` is the golden SHA each of those
    comparisons records (or a per-rep mapping); ``None`` seeds legacy comparisons
    that record none. ``golden_pcts`` overrides ``golden_pct`` per rep.
    """
    conn = connect(db)
    upsert_run(conn, fg_labs_sha="new", status="complete")
    upsert_run(conn, fg_labs_sha="old", status="complete")
    for rep, wall in enumerate(prev_walls, start=1):
        upsert_trial(
            conn,
            fg_labs_sha="old",
            sample="wgs-5M",
            arch="c6a",
            rep=rep,
            wall_seconds=wall,
            max_rss_mb=1.0,
            cpu_time=1.0,
            io_read_mb=1.0,
            io_write_mb=1.0,
            mean_load=1.0,
            reads_processed=1,
            instance_type=None,
            availability_zone=None,
            spot_price=None,
            image_variant=prev_variant,
            status="ok",
        )
    for rep, wall in enumerate(new_walls, start=1):
        trial_id = upsert_trial(
            conn,
            fg_labs_sha="new",
            sample="wgs-5M",
            arch="c6a",
            rep=rep,
            wall_seconds=wall,
            max_rss_mb=1.0,
            cpu_time=1.0,
            io_read_mb=1.0,
            io_write_mb=1.0,
            mean_load=1.0,
            reads_processed=1,
            instance_type=None,
            availability_zone=None,
            spot_price=None,
            image_variant=new_variant,
            status="ok",
        )
        if golden_reps is not None and rep not in golden_reps:
            continue
        pct = (golden_pcts or {}).get(rep, golden_pct)
        upsert_comparison(
            conn,
            trial_id=trial_id,
            kind="vs-golden",
            concordant=int(pct * 100),
            total=10000,
            concordance_pct=pct,
            by_class_json=json.dumps({}),
            reference_sha=(
                golden_reference.get(rep)
                if isinstance(golden_reference, dict)
                else golden_reference
            ),
        )
    conn.close()


_FLAT = {"new_walls": [100.0, 100.5, 101.0], "prev_walls": [100.0, 100.5, 101.0]}


def _add_graded_sim_meth(
    db: Path, *, sample: str = "sim-meth-place", arch: str = "m7i", reps: int = 1
) -> None:
    """An identically graded truth meth cell in both runs, on reps ``1..reps``.

    Gate #1b fails a truth meth cell whose trials lack grades, and (with
    `golden_ref_sha`, a bless) a candidate with no graded truth meth cell, so
    tests of other gates that expect an overall PASS grade their sim cells.
    """
    blob = json.dumps(
        {
            "bins": {"60+": {"total": 100, "correct": 99, "mismapped": 1}},
            "all": {"total": 100, "correct": 99, "mismapped": 1},
        }
    )
    conn = connect(db)
    for sha, rep in ((sha, rep) for sha in ("old", "new") for rep in range(1, reps + 1)):
        upsert_accuracy(
            conn,
            fg_labs_sha=sha,
            sample=sample,
            arch=arch,
            rep=rep,
            tool="fg-labs",
            placement_total=100,
            placement_correct_pct=None,
            placement_mismapped_pct=None,
            placement_unmapped_pct=None,
            placement_json=blob,
            variant_bearing_reads=None,
            md_concordant_pct=None,
            nm_concordant_pct=None,
            by_class_json=None,
            meth_n_cpg=None,
            meth_pearson_r=None,
            meth_rmse=None,
        )
    conn.close()


def test_gate2_summary_is_printed_when_it_passes(tmp_path: Path) -> None:
    """A passing Gate #2 still reports how much it checked."""
    db = tmp_path / "b.db"
    _seed_multi(db, **_FLAT)
    _add_graded_sim_meth(db)
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old", golden_ref_sha="old")
    assert ok is True
    assert "## Gate #2 — vs golden" in report
    assert "1 cell, 3 compares, min concordance 99.9999%." in report


def test_gate2_fails_closed_when_an_expected_golden_has_no_comparisons(tmp_path: Path) -> None:
    """A pinned golden with no vs-golden comparison at all fails the gate."""
    db = tmp_path / "b.db"
    _seed_multi(db, **_FLAT, golden_reps=set())
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old", golden_ref_sha="old")
    assert ok is False
    assert "# Regression gate: FAIL" in report
    assert "no vs-golden comparisons against golden `old` for `new`" in report


def test_gate2_without_a_golden_ref_does_not_fail_on_missing_comparisons(tmp_path: Path) -> None:
    """Without a pinned golden, missing comparisons are reported but not gated."""
    db = tmp_path / "b.db"
    _seed_multi(db, **_FLAT, golden_reps=set())
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is True
    assert "Gate #2 not evaluated" in report


def test_gate2_fails_closed_on_a_rep_missing_its_comparison(tmp_path: Path) -> None:
    """One rep missing its comparison fails the cell, with the missing count."""
    db = tmp_path / "b.db"
    _seed_multi(db, **_FLAT, golden_reps={1, 3})
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old", golden_ref_sha="old")
    assert ok is False
    assert "## Gate #2 failures — missing vs-golden comparisons" in report
    assert "| wgs-5M | c6a | 1 |" in report


def test_gate2_fails_on_comparisons_made_against_a_different_golden(tmp_path: Path) -> None:
    """A comparison that records another golden cannot vouch for the requested one."""
    db = tmp_path / "b.db"
    _seed_multi(db, **_FLAT, golden_reference="older")
    _add_graded_sim_meth(db)
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old", golden_ref_sha="old")
    assert ok is False
    assert "no vs-golden comparisons against golden `old`" in report
    assert "| wgs-5M | c6a | 3 | older |" in report
    assert "nan" not in report


def test_gate2_passes_comparisons_that_record_the_requested_golden(tmp_path: Path) -> None:
    """Recorded provenance that matches the golden passes with no unverified warning."""
    db = tmp_path / "b.db"
    _seed_multi(db, **_FLAT, golden_reference="old")
    _add_graded_sim_meth(db)
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old", golden_ref_sha="old")
    assert ok is True
    assert "**WARNING:**" not in report
    assert "## Gate #2 failures" not in report


def test_gate2_accepts_legacy_comparisons_without_provenance_but_warns(tmp_path: Path) -> None:
    """Comparisons written before provenance was recorded still count, flagged unverified."""
    db = tmp_path / "b.db"
    _seed_multi(db, **_FLAT, golden_reference=None)
    _add_graded_sim_meth(db)
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old", golden_ref_sha="old")
    assert ok is True
    assert "**WARNING:** 3 of 3 vs-golden compares (1 cell) record no golden" in report
    assert "--forcerun compare_vs_golden" in report


def test_gate2_judges_each_rep_of_a_mixed_cell_by_its_own_provenance(tmp_path: Path) -> None:
    """A wrong-golden rep is treated as missing and kept out of the concordance summary."""
    db = tmp_path / "b.db"
    _seed_multi(
        db,
        **_FLAT,
        golden_reference={1: "old", 2: None, 3: "older"},
        golden_pcts={3: 90.0},
    )
    _add_graded_sim_meth(db)
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old", golden_ref_sha="old")
    assert ok is False
    assert "1 cell, 2 compares, min concordance 99.9999%." in report
    assert "| wgs-5M | c6a | 1 | older |" in report
    assert "**WARNING:** 1 of 2 vs-golden compares (1 cell) record no golden" in report
    assert "## Concordance failures" not in report


def test_gate2_ignores_a_wrong_golden_comparison_the_golden_does_not_hold(tmp_path: Path) -> None:
    """A stale comparison on a cell outside the requested golden is not gated: the workflow
    never asks for that cell under this golden, so no re-run could clear it."""
    db = tmp_path / "b.db"
    _seed_multi(db, **_FLAT, golden_reference="old")
    _add_graded_sim_meth(db)
    conn = connect(db)
    trial_id = upsert_trial(
        conn,
        fg_labs_sha="new",
        sample="wes-5M",
        arch="c6a",
        rep=1,
        wall_seconds=1.0,
        max_rss_mb=1.0,
        cpu_time=1.0,
        io_read_mb=1.0,
        io_write_mb=1.0,
        mean_load=1.0,
        reads_processed=1,
        instance_type=None,
        availability_zone=None,
        spot_price=None,
        status="ok",
    )
    upsert_comparison(
        conn,
        trial_id=trial_id,
        kind="vs-golden",
        concordant=1,
        total=100,
        concordance_pct=1.0,
        by_class_json="{}",
        reference_sha="older",
    )
    conn.close()
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old", golden_ref_sha="old")
    assert ok is True, report
    assert "older" not in report


def test_gate2_accepts_a_comparison_stamped_with_the_canonical_sha_of_an_alias(
    tmp_path: Path,
) -> None:
    """`submit` stamps an aliased golden's canonical SHA; the gate given the alias accepts it."""
    alias = "e722ed06dd71d0186c401ce2f0e163d32b0a7ad7"
    canonical = "394f8f8110f7d15be7ef2ca38c335590aa1e0284"
    db = tmp_path / "b.db"
    _seed_multi(db, **_FLAT, golden_reference=canonical)
    conn = connect(db)
    upsert_run(conn, fg_labs_sha=alias, status="complete")
    conn.close()
    _add_cell(db, sha=alias, sample="wgs-5M")
    _add_graded_sim_meth(db)
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old", golden_ref_sha=alias)
    assert ok is True, report
    assert "## Gate #2 failures" not in report


def test_concordance_threshold_applies_to_recorded_comparisons_without_a_golden_ref(
    tmp_path: Path,
) -> None:
    """Without `--golden-ref-sha`, a stamped comparison below threshold still fails the gate."""
    db = tmp_path / "b.db"
    _seed_multi(db, **_FLAT, golden_reference="anything", golden_pct=99.0)
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is False
    assert "## Concordance failures" in report


def _add_cell(db: Path, *, sha: str, sample: str, arch: str = "c6a", reps: int = 3) -> None:
    """Seed flat-wall trials for one (sample, arch) cell on ``sha``, with no comparisons."""
    conn = connect(db)
    for rep in range(1, reps + 1):
        upsert_trial(
            conn,
            fg_labs_sha=sha,
            sample=sample,
            arch=arch,
            rep=rep,
            wall_seconds=100.0,
            max_rss_mb=1.0,
            cpu_time=1.0,
            io_read_mb=1.0,
            io_write_mb=1.0,
            mean_load=1.0,
            reads_processed=1,
            instance_type=None,
            availability_zone=None,
            spot_price=None,
            status="ok",
        )
    conn.close()


def test_gate2_fails_closed_on_a_golden_backed_sample_with_no_comparisons(tmp_path: Path) -> None:
    """A sample the golden holds must be compared even when no rep of it was."""
    db = tmp_path / "b.db"
    _seed_multi(db, **_FLAT)
    _add_cell(db, sha="old", sample="wes-5M")
    _add_cell(db, sha="new", sample="wes-5M")
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old", golden_ref_sha="old")
    assert ok is False
    assert "| wes-5M | c6a | 3 |" in report


def test_gate2_expects_only_sweep_cells_the_golden_holds(tmp_path: Path) -> None:
    """Cells absent from the golden, and samples outside the default sweep, are not gated."""
    db = tmp_path / "b.db"
    _seed_multi(db, **_FLAT)
    _add_cell(db, sha="new", sample="wes-5M")  # the golden predates this sample
    _add_cell(db, sha="old", sample="wgs-5M", arch="c7g", reps=1)  # this arch was not run
    for sample in ("sim-wgs-vars", "wgs-5M-fast", "wgs-5M-compat", "wgs-5M-alt", "wgs-40M"):
        _add_cell(db, sha="old", sample=sample, reps=1)
        _add_cell(db, sha="new", sample=sample, reps=1)
    _add_graded_sim_meth(db)
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old", golden_ref_sha="old")
    assert "## Gate #2 failures" not in report
    assert ok is True


def test_gate2_fails_closed_when_the_golden_run_was_not_ingested(tmp_path: Path) -> None:
    """Without the golden run's trials there is no scope to check the comparisons against."""
    db = tmp_path / "b.db"
    _seed_multi(db, **_FLAT)
    ok, report = check_regression(
        db_path=db, new_sha="new", prev_sha="old", golden_ref_sha="unknown"
    )
    assert ok is False
    assert "no trials for golden `unknown`" in report


def test_regression_fails_on_clean_multi_rep_regression(tmp_path: Path) -> None:
    """Non-overlapping ranges + median >threshold → REGRESSION → gate fails."""
    db = tmp_path / "b.db"
    _seed_multi(db, new_walls=[110, 112, 115, 118, 120], prev_walls=[100, 101, 102])
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is False
    assert "FAIL" in report
    assert "REGRESSION" in report


def test_regression_does_not_fail_on_noisy_overlapping_ranges(tmp_path: Path) -> None:
    """Median delta > threshold but ranges overlap → `noisy`, gate passes.

    Catches the m7i / c7i spot-noise case: the per-rep median can drift 20-40%
    SHA-to-SHA purely from where reps landed in the bimodal distribution,
    but the wall_s ranges fully overlap so there's no real evidence.
    """
    db = tmp_path / "b.db"
    _seed_multi(
        db,
        new_walls=[110, 220, 165, 180, 200],
        prev_walls=[100, 180, 140, 170, 150],
    )
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is True
    assert "PASS" in report
    assert "noisy" in report


def test_regression_reports_improvement_when_ranges_strictly_better(tmp_path: Path) -> None:
    """Symmetric to the regression case on the fast side. Gate still passes."""
    db = tmp_path / "b.db"
    _seed_multi(db, new_walls=[80, 82, 85, 88, 90], prev_walls=[100, 101, 102])
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is True
    assert "PASS" in report
    assert "improvement" in report


def test_single_rep_cell_is_noisy_not_regression(tmp_path: Path) -> None:
    """A cell with one rep per side cannot support a range-overlap test, so a big
    delta must read `noisy`, not `REGRESSION`.

    The old classifier compared single points (`new_min > prev_max`), so a lone
    +20% draw on a high-CV pool (m7i / c7i) auto-failed the bless -- exactly the
    0.11.0 false FAIL on the 1-rep `wgs-5M-alt-compat` c7i/m7i cells (spot
    scarcity had landed only one rep). Same walls at >= 2 reps DO fail, per
    `test_regression_fails_on_clean_multi_rep_regression`.
    """
    db = tmp_path / "b.db"
    _seed_multi(db, new_walls=[120], prev_walls=[100])  # 1 rep each, +20%
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is True, "a single-rep delta is not evidence of a regression"
    assert "PASS" in report
    assert "noisy" in report
    assert "REGRESSION" not in report.replace("`REGRESSION`", "")  # only the legend


def _seed_sample_cell(
    db: Path, *, sample: str, arch: str, new_walls: list[float], prev_walls: list[float]
) -> None:
    """Seed one (sample, arch) cell's wall_seconds on each SHA, no comparisons
    (truth samples have no vs-golden row -- they're graded by holodeck)."""
    conn = connect(db)
    upsert_run(conn, fg_labs_sha="new", status="complete")
    upsert_run(conn, fg_labs_sha="old", status="complete")
    for sha, walls in (("old", prev_walls), ("new", new_walls)):
        for rep, wall in enumerate(walls, start=1):
            upsert_trial(
                conn,
                fg_labs_sha=sha,
                sample=sample,
                arch=arch,
                rep=rep,
                wall_seconds=wall,
                max_rss_mb=1.0,
                cpu_time=1.0,
                io_read_mb=1.0,
                io_write_mb=1.0,
                mean_load=1.0,
                reads_processed=1,
                instance_type=None,
                availability_zone=None,
                spot_price=None,
                status="ok",
            )
    conn.close()


def test_truth_sample_is_excluded_from_the_perf_gate(tmp_path: Path) -> None:
    """A `truth: true` accuracy sample (graded by holodeck, run one rep by design)
    must not perf-gate: a clean, multi-rep, non-overlapping regression on it does
    NOT fail the bless, and it does not appear in the perf table at all.

    This is the 0.11.0 `sim-meth-place`/m7i false FAIL: a +33% m7i pool-shift on
    an accuracy sample that is not a wall-time target. Truth samples are already
    excluded from Gate #1 (`_missing_baseline_cells`); this extends that to perf.
    """
    db = tmp_path / "b.db"
    # A delta that WOULD fail on a perf sample (non-overlapping ranges, +50%).
    _seed_sample_cell(
        db,
        sample="sim-meth-place",
        arch="m7i",
        new_walls=[150, 155, 160],
        prev_walls=[100, 101, 102],
    )
    _add_graded_sim_meth(db, reps=3)  # so Gate #1b, which does grade it, passes
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is True, "truth (accuracy) samples are not perf targets"
    perf_table = report.split("## Per-cell summary", 1)[1].split("\n## ", 1)[0]
    assert "sim-meth-place" not in perf_table, "truth sample must not appear in the perf table"


def test_non_truth_sample_with_the_same_delta_still_fails(tmp_path: Path) -> None:
    """Control for the truth-exclusion test: the identical clean regression on a
    NON-truth perf sample DOES fail, so the exclusion above is what spares the
    truth sample -- not an accidentally-forgiving delta."""
    db = tmp_path / "b.db"
    _seed_sample_cell(
        db, sample="wgs-5M", arch="c6a", new_walls=[150, 155, 160], prev_walls=[100, 101, 102]
    )
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is False
    assert "REGRESSION" in report


# ── Gate #1: vs-upstream drift vs registry budget ──────────────────────────


def _entry(drift: float, samples: tuple[str, ...]) -> DivergenceEntry:
    return DivergenceEntry(
        id="X",
        pr="p",
        date="2026-06-07",
        summary="s",
        affected="primary_alignment",
        expected_drift_pct=drift,
        samples=samples,
    )


def test_baseline_budget_flags_only_over_budget_cells() -> None:
    conc = pd.DataFrame(
        {
            "sample": ["wgs-5M", "meth-twist-emseq-trim-5M"],
            "arch": ["c6a", "m7i"],
            "baseline_concordance": [99.80, 99.00],  # drift 0.20%, 1.00%
        }
    )
    registry = [_entry(0.10, ("wgs-5M",)), _entry(1.50, ("meth-twist-emseq-trim-5M",))]
    out = _baseline_budget(conc, registry)
    verdicts = dict(zip(out["sample"], out["verdict"], strict=True))
    assert verdicts["wgs-5M"] == "over_budget"  # 0.20 > 0.10
    assert verdicts["meth-twist-emseq-trim-5M"] == "ok"  # 1.00 <= 1.50 (meth tier)


def test_baseline_budget_scores_each_sample_on_its_declared_metric() -> None:
    conc = pd.DataFrame(
        {
            "sample": ["wgs-5M", "meth"],
            "arch": ["c6a", "m7i"],
            "baseline_concordance": [99.95, 70.0],
            "placement_relocated_pct": [5.0, 0.2],
        }
    )
    registry = [
        _entry(0.10, ("wgs-5M",)),
        DivergenceEntry(
            id="M",
            pr="p",
            date="d",
            summary="s",
            affected="meth_alignment",
            expected_drift_pct=0.25,
            samples=("meth",),
            metric="confident_relocation",
        ),
    ]
    out = _baseline_budget(conc, registry).set_index("sample")
    # wgs-5M: concordance drift 0.05 <= 0.10 (its placement number is ignored).
    assert out.loc["wgs-5M", "metric"] == "concordance"
    assert out.loc["wgs-5M", "verdict"] == "ok"
    # meth: relocation 0.2 <= 0.25 (its 30% concordance drift is ignored).
    assert out.loc["meth", "metric"] == "confident_relocation"
    assert out.loc["meth", "observed_drift_pct"] == pytest.approx(0.2)
    assert out.loc["meth", "verdict"] == "ok"


def _meth_relocation_registry() -> list[DivergenceEntry]:
    return [
        DivergenceEntry(
            id="M",
            pr="p",
            date="d",
            summary="s",
            affected="meth_alignment",
            expected_drift_pct=0.25,
            samples=("meth",),
            metric="confident_relocation",
        )
    ]


def test_baseline_budget_fails_a_cell_with_any_rep_missing_placement() -> None:
    """MAX over reps skips NULLs, so a measured rep can hide an unmeasured one.
    The per-cell missing count must fail the cell on its own."""
    conc = pd.DataFrame(
        {
            "sample": ["meth", "meth"],
            "arch": ["m7i", "c7i"],
            "baseline_concordance": [96.0, 96.0],
            "placement_relocated_pct": [0.1, 0.1],
            "placement_missing": [1, 0],
        }
    )
    out = _baseline_budget(conc, _meth_relocation_registry()).set_index("arch")
    assert out.loc["m7i", "verdict"] == "missing_placement"
    assert out.loc["c7i", "verdict"] == "ok"


# The shipped meth relocation entry is report-only, so the fail-closed and
# over-budget paths of a GATING relocation budget are exercised against a
# registry that declares one.
_GATING_METH_SAMPLE = "meth-gated"


@pytest.fixture
def gating_meth_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Point Gate #1 at a registry with a GATING relocation budget; return its sample."""
    reg = tmp_path / "reg.yaml"
    reg.write_text(
        f"""
divergences:
  - id: M
    pr: p
    date: d
    summary: s
    affected: meth_alignment
    metric: confident_relocation
    expected_drift_pct: 0.25
    samples: [{_GATING_METH_SAMPLE}]
"""
    )
    monkeypatch.setattr(regression, "DEFAULT_REGISTRY_PATH", reg)
    return _GATING_METH_SAMPLE


def test_gate1_meth_with_null_relocation_fails_closed(
    tmp_path: Path, gating_meth_registry: str
) -> None:
    """compare-bams writes `relocated_pct: null` when no read was confident on
    either side; that cell measured nothing and must not pass."""
    db = tmp_path / "b.db"
    _seed_baseline(db, sample=gating_meth_registry, arch="m7i", baseline_pct=100.0)
    conn = connect(db)
    conn.execute(
        "UPDATE comparisons SET placement_json = ? WHERE kind = 'vs-baseline'",
        (json.dumps({"confident_reads": 0, "relocated": 0, "relocated_pct": None}),),
    )
    conn.commit()
    conn.close()
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is False
    assert "missing_placement" in report


def test_gate1_meth_fails_when_one_rep_lacks_placement(
    tmp_path: Path, gating_meth_registry: str
) -> None:
    db = tmp_path / "b.db"
    _seed_baseline(
        db, sample=gating_meth_registry, arch="m7i", baseline_pct=96.0, relocated_pct=0.1
    )
    conn = connect(db)
    second = upsert_trial(
        conn,
        fg_labs_sha="new",
        sample=gating_meth_registry,
        arch="m7i",
        rep=2,
        wall_seconds=100.0,
        max_rss_mb=1.0,
        cpu_time=1.0,
        io_read_mb=1.0,
        io_write_mb=1.0,
        mean_load=1.0,
        reads_processed=1,
        instance_type=None,
        availability_zone=None,
        spot_price=None,
        status="ok",
    )
    upsert_comparison(
        conn,
        trial_id=second,
        kind="vs-baseline",
        concordant=9600,
        total=10000,
        concordance_pct=96.0,
        by_class_json=json.dumps({}),
    )
    conn.close()
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is False
    assert "missing_placement" in report


def test_baseline_budget_empty_in_empty_out() -> None:
    out = _baseline_budget(pd.DataFrame(columns=["sample", "arch", "baseline_concordance"]), [])
    assert out.empty


def _seed_baseline(
    db: Path,
    *,
    sample: str,
    arch: str,
    baseline_pct: float,
    relocated_pct: float | None = None,
) -> None:
    """One flat-perf, golden-clean cell with a vs-baseline comparison at baseline_pct.

    ``relocated_pct`` adds a compare-bams ``placement`` block; omitted, the
    comparison looks like one written before that axis existed.
    """
    conn = connect(db)
    upsert_run(conn, fg_labs_sha="new", status="complete")
    upsert_run(conn, fg_labs_sha="old", status="complete")
    common = dict(
        sample=sample,
        arch=arch,
        rep=1,
        wall_seconds=100.0,
        max_rss_mb=1.0,
        cpu_time=1.0,
        io_read_mb=1.0,
        io_write_mb=1.0,
        mean_load=1.0,
        reads_processed=1,
        instance_type=None,
        availability_zone=None,
        spot_price=None,
        status="ok",
    )
    upsert_trial(conn, fg_labs_sha="old", **common)
    new_trial = upsert_trial(conn, fg_labs_sha="new", **common)
    # Gate #2 clean so only the budget gate decides the outcome.
    upsert_comparison(
        conn,
        trial_id=new_trial,
        kind="vs-golden",
        concordant=10000,
        total=10000,
        concordance_pct=100.0,
        by_class_json=json.dumps({}),
    )
    upsert_comparison(
        conn,
        trial_id=new_trial,
        kind="vs-baseline",
        concordant=int(10000 * baseline_pct / 100),
        total=10000,
        concordance_pct=baseline_pct,
        by_class_json=json.dumps({}),
        placement_json=(
            None if relocated_pct is None else json.dumps({"relocated_pct": relocated_pct})
        ),
    )
    conn.close()


def test_gate1_passes_within_budget(tmp_path: Path) -> None:
    db = tmp_path / "b.db"
    # wgs-5M non-meth budget is 0.10%; 0.05% drift is within it.
    _seed_baseline(db, sample="wgs-5M", arch="c6a", baseline_pct=99.95)
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is True
    assert "PASS" in report


def test_gate1_fails_over_budget(tmp_path: Path) -> None:
    db = tmp_path / "b.db"
    # 0.20% drift exceeds wgs-5M's 0.10% budget → unexplained upstream divergence.
    _seed_baseline(db, sample="wgs-5M", arch="c6a", baseline_pct=99.80)
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is False
    assert "FAIL" in report
    assert "Gate #1 failures" in report


def test_gate1_meth_is_scored_on_confident_placement_not_concordance(
    tmp_path: Path, gating_meth_registry: str
) -> None:
    db = tmp_path / "b.db"
    # 27.77% concordance drift (the v0.13.0 figure, dominated by XS and repeat
    # choice) is irrelevant; 0.13% confident relocation is within the budget.
    _seed_baseline(
        db, sample=gating_meth_registry, arch="m7i", baseline_pct=72.23, relocated_pct=0.13
    )
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is True, report
    assert "confident_relocation" in report


def test_gate1_gating_relocation_entry_fails_over_budget(
    tmp_path: Path, gating_meth_registry: str
) -> None:
    """A gating relocation budget still fails an over-budget cell."""
    db = tmp_path / "b.db"
    _seed_baseline(
        db, sample=gating_meth_registry, arch="m7i", baseline_pct=99.9, relocated_pct=1.0
    )
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is False
    assert "over_budget" in report
    assert "Gate #1 failures" in report


def test_gate1_meth_without_placement_fails_closed(
    tmp_path: Path, gating_meth_registry: str
) -> None:
    """A meth comparison predating the placement axis has not been measured on
    the metric its budget is expressed in, so it must fail rather than pass."""
    db = tmp_path / "b.db"
    _seed_baseline(db, sample=gating_meth_registry, arch="m7i", baseline_pct=100.0)
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is False
    assert "missing_placement" in report


@pytest.mark.parametrize("sample", ["meth-twist-emseq-trim-5M", "smoke-meth-trim"])
def test_shipped_meth_relocation_is_report_only(sample: str, tmp_path: Path) -> None:
    """The shipped meth relocation budget is `gating: false`: an over-budget
    cell (v0.17.0's ~0.8% against 0.25%) is shown, labeled, and does not fail."""
    db = tmp_path / "b.db"
    _seed_baseline(db, sample=sample, arch="m7i", baseline_pct=94.3, relocated_pct=0.8)
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is True, report
    row = next(
        line
        for line in report.splitlines()
        if line.startswith(f"| {sample} | m7i | confident_relocation |")
    )
    assert "over_budget" in row
    assert "report-only" in row
    assert "Gate #1 failures" not in report
    assert "FG-METH-DIVERGENCE" in report  # the note names the entry


def test_report_only_rows_never_fail_but_gating_rows_do() -> None:
    """Report-only rows never fail, whatever their verdict; gating rows do."""
    conc = pd.DataFrame(
        {
            "sample": ["shown", "gated", "shown"],
            "arch": ["m7i", "m7i", "c7i"],
            "baseline_concordance": [90.0, 90.0, 90.0],
            "placement_relocated_pct": [1.0, 1.0, None],
            "placement_missing": [0, 0, 1],
        }
    )

    def reloc(id_: str, sample: str, *, gating: bool) -> DivergenceEntry:
        """A confident_relocation entry scoped to ``sample``."""
        return DivergenceEntry(
            id=id_,
            pr="p",
            date="d",
            summary="s",
            affected="meth_alignment",
            expected_drift_pct=0.25,
            samples=(sample,),
            metric="confident_relocation",
            gating=gating,
        )

    registry = [reloc("R", "shown", gating=False), reloc("G", "gated", gating=True)]
    out = _baseline_budget(conc, registry)
    gating = dict(zip(zip(out["sample"], out["arch"], strict=True), out["gating"], strict=True))
    assert gating[("shown", "m7i")] == "report-only"
    assert gating[("gated", "m7i")] == "gate"
    fails = _gate1_failures(out)
    # Over budget AND missing placement on the report-only sample: neither fails.
    assert list(zip(fails["sample"], fails["verdict"], strict=True)) == [("gated", "over_budget")]


def _seed_missing(
    db: Path,
    *,
    new_arch: str,
    baseline_arch: str,
    add_vs_baseline: bool,
    sample: str = "wgs-5M",
) -> None:
    conn = connect(db)
    for sha in ("new", "old"):
        upsert_run(conn, fg_labs_sha=sha, status="complete")
    upsert_run(conn, fg_labs_sha="baseline-bwa-mem2-v2.2.1", status="baseline")
    common = dict(
        sample=sample,
        rep=1,
        wall_seconds=100.0,
        max_rss_mb=1.0,
        cpu_time=1.0,
        io_read_mb=1.0,
        io_write_mb=1.0,
        mean_load=1.0,
        reads_processed=1,
        instance_type=None,
        availability_zone=None,
        spot_price=None,
        status="ok",
    )
    upsert_trial(conn, fg_labs_sha="baseline-bwa-mem2-v2.2.1", arch=baseline_arch, **common)
    upsert_trial(conn, fg_labs_sha="old", arch=new_arch, **common)
    tid = upsert_trial(conn, fg_labs_sha="new", arch=new_arch, **common)
    upsert_comparison(
        conn,
        trial_id=tid,
        kind="vs-golden",
        concordant=1,
        total=1,
        concordance_pct=100.0,
        by_class_json="{}",
    )
    if add_vs_baseline:
        upsert_comparison(
            conn,
            trial_id=tid,
            kind="vs-baseline",
            concordant=1,
            total=1,
            concordance_pct=100.0,
            by_class_json="{}",
        )
    conn.close()


def test_gate1_fails_closed_on_missing_baseline_comparison(tmp_path: Path) -> None:
    db = tmp_path / "b.db"
    # x86 cell with a baseline counterpart but no vs-baseline comparison → must fail.
    _seed_missing(db, new_arch="c6a", baseline_arch="c6a", add_vs_baseline=False)
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is False
    assert "missing vs-baseline" in report


def test_gate1_does_not_false_fail_arm_without_baseline(tmp_path: Path) -> None:
    db = tmp_path / "b.db"
    # ARM cell (c8g) has no baseline counterpart (baseline is x86 c6a) → not expected,
    # so a missing vs-baseline for ARM must NOT fail the gate.
    _seed_missing(db, new_arch="c8g", baseline_arch="c6a", add_vs_baseline=False)
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is True
    assert "PASS" in report


@pytest.mark.parametrize(
    "sample", ["sim-wgs-place", "sim-wgs-vars", "sim-meth-place", "sim-meth-vars"]
)
def test_gate1_does_not_false_fail_truth_samples(sample: str, tmp_path: Path) -> None:
    """A `truth: true` sample never runs compare-bams, so it cannot be missing one.

    `sim-*` samples are graded by holodeck against simulated truth, not against
    upstream: `SWEEP_SAMPLES` excludes them and `_accuracy_targets` requests only
    `eval/*`, so no rule ever writes their `compare/vs-baseline.json`. They DO
    have baseline alignments, though, so the fail-closed intersection treats them
    as owing a comparison that by construction never exists.

    Reachable only from the targets requesting `_accuracy_targets`
    (`bless_release`, `accuracy`, `accuracy_smoke`, `fast`); `rule all` excludes
    truth samples via `SWEEP_SAMPLES`. So it never fired on the routine sweep
    and surfaced first on a release bless — the run where a clean gate matters
    most, and one whose own cells all passed.

    The four parameters are exactly the cells the v0.9.0 bless reported, spanning
    both truth families (`sim-wgs-*` DNA on c6a, `sim-meth-*` bisulfite on m7i).
    Covering all four rather than one keeps a sample-specific fix from passing:
    the exclusion is driven by each sample's own `truth` flag, so a config entry
    that lost the flag would fail here rather than at the next release bless.
    """
    db = tmp_path / "b.db"
    _seed_missing(db, new_arch="c6a", baseline_arch="c6a", add_vs_baseline=False, sample=sample)
    if sample.startswith("sim-meth"):
        _add_graded_sim_meth(db, sample=sample, arch="c6a")  # Gate #1b grades meth truth
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is True, report
    assert "PASS" in report


def test_a_changed_image_variant_is_shown_but_never_gated(tmp_path: Path) -> None:
    """The first tuned release must not be gated against the last generic one.

    A clean, non-overlapping 7% slowdown would FAIL between two builds of the same
    kind. Across a variant change the delta mixes codegen with compiler tuning, so
    it is reported as `variant_changed` and the gate passes -- otherwise the
    tuning gain would silently absorb a real regression up to its own size.
    """
    db = tmp_path / "b.db"
    _seed_multi(
        db,
        new_walls=[107, 108, 109],
        prev_walls=[100, 100.5, 101],
        new_variant="neoverse-v2",
        prev_variant=None,
    )
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is True, report
    assert "variant_changed" in report
    assert "REGRESSION" not in report.split("## Per-cell summary", 1)[1]


@pytest.mark.parametrize(
    ("new_variant", "prev_variant"),
    [("neoverse-v2", "neoverse-v2"), ("", None), (None, "")],
)
def test_the_same_variant_on_both_sides_is_still_gated(
    tmp_path: Path, new_variant: str | None, prev_variant: str | None
) -> None:
    """Only a real variant change is excused; unrecorded (NULL) means portable ("")."""
    db = tmp_path / "b.db"
    _seed_multi(
        db,
        new_walls=[107, 108, 109],
        prev_walls=[100, 100.5, 101],
        new_variant=new_variant,
        prev_variant=prev_variant,
    )
    ok, report = check_regression(db_path=db, new_sha="new", prev_sha="old")
    assert ok is False
    assert "REGRESSION" in report
