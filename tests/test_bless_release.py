"""Tests for the `bless-release` preflight + plan command."""

from __future__ import annotations

import dataclasses
import re

import pytest

from bwa_mem3_bench import REPO_ROOT
from bwa_mem3_bench.commands import _bless_release
from bwa_mem3_bench.commands._bless_release import bless_release
from bwa_mem3_bench.release_allowances import DEFAULT_ALLOWANCES_PATH, load_allowances
from bwa_mem3_bench.workflow_config import load_config

# A synthetic full-length SHA that is absent from the allowance ledger (no ledger
# to_sha starts with `f`), so it stands in for an unblessed candidate without
# being invalidated when a real candidate is later blessed.
_CANDIDATE = "f" * 40

# A stale-golden test needs a release older than the newest to point at.
_MIN_RELEASES_FOR_STALE_TEST = 2


@pytest.fixture(autouse=True)
def _complete_golden(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the preflight off S3: every golden is complete unless a test says otherwise."""
    monkeypatch.setattr(_bless_release, "missing_golden_cells", lambda _bucket, _sha: [])


def _newest_golden() -> str:
    return load_allowances(DEFAULT_ALLOWANCES_PATH)[-1].to_sha


def test_preflight_passes_on_a_clean_tree(capsys: pytest.CaptureFixture[str]) -> None:
    bless_release(fg_labs_sha=_CANDIDATE, golden_ref_sha=_newest_golden(), strict=True)
    out = capsys.readouterr().out
    assert "Preflight passed." in out
    assert "[FAIL]" not in out
    # The plan is always printed, with the candidate SHA interpolated into it.
    assert f"submit --fg-labs-sha {_CANDIDATE}" in out
    assert "bless-golden" in out


def test_short_candidate_sha_fails(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        bless_release(fg_labs_sha="deadbeef", golden_ref_sha=_newest_golden(), strict=True)
    assert "[FAIL] candidate SHA is a full 40-hex" in capsys.readouterr().out


def test_already_blessed_candidate_fails(capsys: pytest.CaptureFixture[str]) -> None:
    """A candidate matching ANY existing allowance (not just the newest) is rejected."""
    allowances = load_allowances(DEFAULT_ALLOWANCES_PATH)
    older = allowances[0].to_sha  # an old blessed release, not the newest golden
    with pytest.raises(SystemExit):
        bless_release(fg_labs_sha=older, golden_ref_sha=_newest_golden(), strict=True)
    assert "not an already-blessed release" in capsys.readouterr().out


def test_stale_golden_fails(capsys: pytest.CaptureFixture[str]) -> None:
    """A golden older than the newest blessed release is rejected."""
    allowances = load_allowances(DEFAULT_ALLOWANCES_PATH)
    if len(allowances) < _MIN_RELEASES_FOR_STALE_TEST:
        pytest.skip("need at least two blessed releases to exercise a stale golden")
    older = allowances[-2].to_sha
    with pytest.raises(SystemExit):
        bless_release(fg_labs_sha=_CANDIDATE, golden_ref_sha=older, strict=True)
    out = capsys.readouterr().out
    assert "MOST recent blessed release" in out
    assert "[FAIL]" in out


def test_unresolvable_golden_fails(capsys: pytest.CaptureFixture[str]) -> None:
    """A golden SHA absent from the ledger fails check #3, not silently passes."""
    with pytest.raises(SystemExit):
        bless_release(fg_labs_sha=_CANDIDATE, golden_ref_sha="0" * 40, strict=True)
    assert "resolves to a blessed release" in capsys.readouterr().out


def test_ambiguous_golden_prefix_is_a_clean_fail_not_a_crash(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An ambiguous short golden prefix must FAIL with output, never a raw traceback.

    Several ledger SHAs start with `4`, so `--golden-ref-sha 4` is genuinely
    ambiguous. `allowance_for` raises ValueError on that; the preflight must
    catch it and still print every check line and the plan.
    """
    bless_release(fg_labs_sha=_CANDIDATE, golden_ref_sha="4", strict=False)
    out = capsys.readouterr().out
    assert "ambiguous SHA" in out
    assert "[FAIL]" in out
    assert "Plan (see docs/RELEASE.md" in out  # the plan still printed


def test_inconsistent_ladder_fails(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale arena ladder (check #5) fails the preflight and prints the problem."""
    monkeypatch.setattr(_bless_release, "ladder_problems", lambda _a: ["arena tail is stale"])
    with pytest.raises(SystemExit):
        bless_release(fg_labs_sha=_CANDIDATE, golden_ref_sha=_newest_golden(), strict=True)
    out = capsys.readouterr().out
    assert "arena ladder is consistent" in out
    assert "arena tail is stale" in out


def test_non_strict_prints_plan_even_on_failure(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Without --strict, failures are reported but the plan still prints."""
    bless_release(fg_labs_sha="deadbeef", golden_ref_sha=_newest_golden(), strict=False)
    out = capsys.readouterr().out
    assert "[FAIL]" in out
    assert "Plan (see docs/RELEASE.md" in out


def test_incomplete_golden_fails(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        _bless_release,
        "missing_golden_cells",
        lambda _bucket, _sha: [("wes-5M", "c6a"), ("wgs-5M", "c6a")],
    )
    with pytest.raises(SystemExit):
        bless_release(fg_labs_sha=_CANDIDATE, golden_ref_sha=_newest_golden(), strict=True)
    out = capsys.readouterr().out
    assert "[FAIL] golden holds every cell" in out
    assert "2 cell(s) missing, e.g. wes-5M/c6a, wgs-5M/c6a" in out
    # bless-golden --from-s3 copies from the run's BAMs, which `aws cleanup-s3` may have deleted.
    assert "if `aws cleanup-s3` has deleted those" in out
    assert "or regenerate them first" in out


def test_unlistable_golden_is_a_clean_fail(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(_bucket: str, _sha: str) -> list[tuple[str, str]]:
        raise RuntimeError("AccessDenied")

    monkeypatch.setattr(_bless_release, "missing_golden_cells", boom)
    bless_release(fg_labs_sha=_CANDIDATE, golden_ref_sha=_newest_golden())
    out = capsys.readouterr().out
    assert "could not list S3: AccessDenied" in out
    assert "Preflight found failing checks" in out


def test_missing_aws_cli_is_a_clean_fail(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No `aws` on PATH raises FileNotFoundError; the preflight must still print a line."""

    def no_aws(_bucket: str, _sha: str) -> list[tuple[str, str]]:
        raise FileNotFoundError("[Errno 2] No such file or directory: 'aws'")

    monkeypatch.setattr(_bless_release, "missing_golden_cells", no_aws)
    bless_release(fg_labs_sha=_CANDIDATE, golden_ref_sha=_newest_golden())
    out = capsys.readouterr().out
    assert "could not list S3" in out
    assert "Preflight found failing checks" in out


def _plan_variants() -> set[str]:
    """The `--baseline-arch <v>` values the release plan asks to build."""
    plan = "\n".join(_bless_release._plan("a" * 40, "b" * 40))
    return set(re.findall(r"--baseline-arch (\S+) --push", plan))


def test_plan_builds_exactly_the_variants_workers_pull() -> None:
    """One build per host-locked variant `config/archs.yaml` routes an arch to.

    The expectation is computed here, from the config directly, so a bug in the
    plan's own helper cannot make the check agree with itself.
    """
    archs = load_config(REPO_ROOT / "config").archs.values()
    assert _plan_variants() == {a.baseline_arch for a in archs if a.baseline_arch}


def test_plan_follows_routing_not_the_tuning_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """A routed x86 tier is built; a defined-but-unrouted arm tuning is not.

    Reading `ARM_CPU_TUNINGS` instead of the routing would get both wrong: a bless
    after re-enabling `avx512bw` on c7a would die at image pull on c7a, and every
    bless would build a tuning nothing pulls.
    """
    real = load_config(REPO_ROOT / "config")
    rerouted = {
        name: dataclasses.replace(arch, baseline_arch="avx512bw" if name == "c7a" else "")
        for name, arch in real.archs.items()
    }
    fake = dataclasses.replace(real, archs=rerouted)
    monkeypatch.setattr(_bless_release, "load_config", lambda _path: fake)
    assert _plan_variants() == {"avx512bw"}


def test_plan_requires_bench_regression_and_not_full_report_as_a_substitute() -> None:
    """Only `bench regression` runs the gates; `full-report` must not read as an alternative."""
    plan = _bless_release._plan("a" * 40, "b" * 40)
    gate_steps = [step for step in plan if "bench regression" in step]
    assert len(gate_steps) == 1
    assert "/ full-report" not in gate_steps[0]
    assert "REQUIRED" in gate_steps[0]
    assert "full-report is supplemental and runs no gate" in gate_steps[0]
