"""Unit tests for workflow_config loader."""

import dataclasses
import re
from pathlib import Path

import pytest
import yaml

from bwa_mem3_bench.arena_anchor_job import IDENTITY_TIMEOUT_SECONDS
from bwa_mem3_bench.data_sources import sample_sources
from bwa_mem3_bench.workflow_config import (
    COMPARE_KIND_UPSTREAM,
    COMPARE_KINDS,
    COMPAT_SAMPLE_SUFFIXES,
    METH_CONDITIONAL_TAGS,
    METH_EXTRA_TAGS,
    METH_IGNORE_TAGS,
    METH_UNEMITTED_TAGS,
    STOCK_SA_SHIFT,
    Arch,
    Arena,
    Sample,
    ThreadScaling,
    WorkflowConfig,
    _arena_anchor_from,
    _arena_from,
    _as_bool,
    _as_positive_int,
    _as_str_list,
    _sweep_host_probe_seconds_from,
    _thread_scaling_from,
    _validate_compat_siblings,
    _validate_dense_sa_shift,
    compat_sample_suffix,
    load_config,
    parse_ladder_override,
    resolve_worker_image_sha,
    variant_platform,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"

EXPECTED_THREADS = 16
EXPECTED_REPS_DEFAULT = 1
EXPECTED_REPS_BASELINE = 5
EXPECTED_REPS_RELEASE = 5


def _write_minimal_config(
    config_dir: Path,
    *,
    compare_options: object,
    compare_defaults: object | None = None,
) -> None:
    """Stage a loadable config whose single sample carries `compare_options`.

    Copies the real `archs.yaml` / `defaults.yaml` so only the sample block
    under test differs from production. `compare_defaults` defaults to a valid
    block for every kind, because `load_config` validates it BEFORE the samples
    and would otherwise mask whatever the test is actually probing; passing it
    explicitly is what makes its own validation branches reachable.

    `defaults.yaml`'s `thread_scaling.sample`, `arena.sample` and
    `arena_anchor.sample` are repointed at the synthetic sample: each names a
    production sample that this config does not define, and `load_config`
    validates those references, so copying the block verbatim would make every
    config this helper writes unloadable for a reason unrelated to what the caller is testing.
    """
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "archs.yaml").write_text((CONFIG_DIR / "archs.yaml").read_text())
    defaults = yaml.safe_load((CONFIG_DIR / "defaults.yaml").read_text())
    if "thread_scaling" in defaults:
        defaults["thread_scaling"]["sample"] = "probe"
    if "arena" in defaults:
        defaults["arena"]["sample"] = "probe"
        defaults["arena_anchor"]["sample"] = "probe"
    (config_dir / "defaults.yaml").write_text(yaml.safe_dump(defaults))
    if compare_defaults is None:
        compare_defaults = {kind: {"expect_tags": ["NM"]} for kind in COMPARE_KINDS}
    sample = {
        "baseline_tool": "bwa-mem2-upstream",
        "reference": "hg38",
        "source": "data/test/",
        "compare_options": compare_options,
    }
    (config_dir / "samples.yaml").write_text(
        yaml.safe_dump({"compare_defaults": compare_defaults, "samples": {"probe": sample}})
    )


def test_load_config_returns_expected_samples() -> None:
    cfg = load_config(CONFIG_DIR)
    assert isinstance(cfg, WorkflowConfig)
    assert "smoke-1M" in cfg.samples
    assert "wgs-5M" in cfg.samples
    assert "meth-twist-emseq-trim-5M" in cfg.samples
    assert cfg.samples["wgs-5M"].baseline_tool == "bwa-mem2-upstream"
    assert cfg.samples["meth-twist-emseq-trim-5M"].baseline_tool == "bwameth"
    assert cfg.samples["meth-twist-emseq-trim-5M"].fg_labs_flags == ["--meth"]


def test_load_config_returns_expected_archs() -> None:
    cfg = load_config(CONFIG_DIR)
    assert "c8g" in cfg.archs
    assert cfg.archs["c8g"].instance_type == "c8g.4xlarge"
    assert cfg.archs["c8g"].platform == "linux/arm64"
    assert cfg.core_arch == "c8g"
    assert set(cfg.full_archs) == {"c7g", "c6a", "c7i", "c8g", "c7a", "m7i"}


def test_arch_baseline_arch_field() -> None:
    """Every x86 arch uses the portable image; Graviton4 sweep archs are core-tuned.

    The AVX-512BW image variant produced by `BASELINE_ARCH=avx512bw` is not
    a perf win on this workload (per the fg-labs/bwa-mem3 AVX-512
    baseline-build Phase C benchmarking). When upstream lands a fix,
    set c7a / c7i / m7i back to "avx512bw" here.

    c7g (Graviton3) must stay portable: `-mcpu=neoverse-v2` emits SVE2, which
    it lacks. m8g (Graviton4) stays portable so the arena's candidate is built
    the same way as its generically-compiled historical arms.
    """
    cfg = load_config(CONFIG_DIR)
    for arch in ("c6a", "c7a", "c7i", "c7g", "m7i", "m8a", "m8g"):
        assert cfg.archs[arch].baseline_arch == "", (
            f"{arch}.baseline_arch should be parked at ''; got {cfg.archs[arch].baseline_arch!r}"
        )
    for arch in ("c8g", "c8g64"):
        assert cfg.archs[arch].baseline_arch == "neoverse-v2", arch


def test_arch_rejects_a_baseline_arch_its_platform_cannot_build() -> None:
    """A mismatched tuning names a tag no build publishes; fail at config load."""
    with pytest.raises(ValueError, match="does not match platform"):
        Arch(
            name="c6a",
            instance_type="c6a.4xlarge",
            batch_queue="q",
            simd="avx2",
            platform="linux/amd64",
            baseline_arch="neoverse-v2",
        )
    with pytest.raises(ValueError, match="does not match platform"):
        Arch(
            name="c8g",
            instance_type="c8g.4xlarge",
            batch_queue="q",
            simd="neon",
            platform="linux/arm64",
            baseline_arch="avx512bw",
        )


_TEST_ECR = "550079046206.dkr.ecr.us-east-1.amazonaws.com/bwa-mem3-bench"
_TEST_SHA = "abcdef0"


def test_arch_image_uri_matches_the_configured_variants() -> None:
    """Parked archs resolve to the bare `<sha>` portable tag; Graviton4 sweep
    archs to the `<sha>-neoverse-v2` core-tuned tag (see test above)."""
    cfg = load_config(CONFIG_DIR)
    for arch in ("c6a", "c7a", "c7i", "c7g", "m7i"):
        uri = cfg.archs[arch].image_uri(ecr_repo_uri=_TEST_ECR, fg_labs_sha=_TEST_SHA)
        assert uri == f"{_TEST_ECR}:{_TEST_SHA}", f"{arch}: {uri}"
        assert "-" not in uri.split(":")[-1], f"{arch} unexpected suffix in {uri}"
    for arch in ("c8g", "c8g64"):
        uri = cfg.archs[arch].image_uri(ecr_repo_uri=_TEST_ECR, fg_labs_sha=_TEST_SHA)
        assert uri == f"{_TEST_ECR}:{_TEST_SHA}-neoverse-v2", f"{arch}: {uri}"


def test_arch_image_uri_with_baseline_arch_set_appends_suffix() -> None:
    """Method-level test: when `baseline_arch` is set on an Arch (e.g.
    after upstream lands an AVX-512 fix and we flip the config), the
    image URI gets the matching tag suffix. Constructs an Arch directly
    so this test stays green even if the production config stays parked."""
    arch = Arch(
        name="c7a",
        instance_type="c7a.4xlarge",
        batch_queue="q",
        simd="avx512",
        platform="linux/amd64",
        baseline_arch="avx512bw",
    )
    uri = arch.image_uri(ecr_repo_uri=_TEST_ECR, fg_labs_sha=_TEST_SHA)
    assert uri == f"{_TEST_ECR}:{_TEST_SHA}-avx512bw"


def test_resolve_worker_image_sha_falls_back_to_fg_labs_sha_when_unset() -> None:
    """No `--config image_tag=...` override -> the run's own SHA, unchanged.

    This is the common case: `workflow/Snakefile`'s `image_for_arch` must keep
    deriving every worker's image from `fg_labs_sha` when no override is given,
    exactly as before this override existed.
    """
    assert resolve_worker_image_sha(_TEST_SHA, None) == _TEST_SHA


def test_resolve_worker_image_sha_honors_an_explicit_override() -> None:
    """An explicit `--config image_tag=<sha>` overrides the image SHA.

    docker/coordinator-entrypoint.sh threads this through as IMAGE_TAG, e.g.
    to pull a manually-tagged debug image while the run still writes outputs
    under its own `fg_labs_sha` S3 namespace. Before this function existed,
    `workflow/Snakefile`'s `image_for_arch` computed `IMAGE` from `image_tag`
    but never consulted it when building the per-rule `container_image` --
    the override was silently a no-op end to end.
    """
    assert resolve_worker_image_sha(_TEST_SHA, "my-custom-tag") == "my-custom-tag"


def test_image_for_arch_wires_resolve_worker_image_sha() -> None:
    """`workflow/Snakefile`'s `image_for_arch` must actually call
    `resolve_worker_image_sha`, not just `FG_LABS_SHA` directly.

    `resolve_worker_image_sha`'s own unit tests above cannot catch a future
    revert of `image_for_arch`'s one-line call site back to `fg_labs_sha=
    FG_LABS_SHA` -- that revert would leave every one of those tests green
    while silently reintroducing the exact bug they were added for (an
    explicit `--config image_tag=<sha>` override becoming a no-op). Text-based
    on the Snakefile source, matching `test_thread_packing.py`'s convention
    for Snakefile-level logic that snakemake's own machinery keeps out of
    reach of a normal unit test.
    """
    text = (REPO_ROOT / "workflow" / "Snakefile").read_text()
    start = text.index("def image_for_arch(")
    end = text.index("\n\n\n", start)
    body = text[start:end]
    assert "resolve_worker_image_sha(FG_LABS_SHA, IMAGE_TAG)" in body, (
        "image_for_arch must pass FG_LABS_SHA through resolve_worker_image_sha "
        "so an explicit --config image_tag=<sha> actually overrides the "
        "per-rule worker image; got:\n" + body
    )


def test_load_config_returns_expected_defaults() -> None:
    cfg = load_config(CONFIG_DIR)
    assert cfg.bucket == "bwa-mem3-bench"
    assert cfg.region == "us-east-1"
    assert cfg.threads == EXPECTED_THREADS
    assert cfg.reps_default == EXPECTED_REPS_DEFAULT
    assert cfg.reps_baseline == EXPECTED_REPS_BASELINE
    assert cfg.reps_release == EXPECTED_REPS_RELEASE


def test_unknown_sample_raises() -> None:
    cfg = load_config(CONFIG_DIR)
    with pytest.raises(KeyError):
        _ = cfg.samples["does-not-exist"]


def test_sample_compare_options_default_empty() -> None:
    cfg = load_config(CONFIG_DIR)
    sample = cfg.samples["wgs-5M"]
    assert sample.compare_options == {}


def _make_sample(layout: str = "paired") -> Sample:
    return Sample(
        name="t",
        baseline_tool="bwa-mem2-upstream",
        reference="hg38",
        source="data/x/hg002-1M/",
        layout=layout,
    )


def test_sample_layout_defaults_to_paired() -> None:
    assert _make_sample().layout == "paired"


def test_sample_fastq_names_paired_returns_r1_r2() -> None:
    assert _make_sample("paired").fastq_names == ("r1.fq.gz", "r2.fq.gz")


def test_sample_fastq_names_single_returns_r1_only() -> None:
    assert _make_sample("single").fastq_names == ("r1.fq.gz",)


def test_sample_invalid_layout_raises() -> None:
    with pytest.raises(ValueError, match="layout"):
        _make_sample("bogus")


def test_sample_is_meth_predicate() -> None:
    """`is_meth` is the single meth predicate: true iff the bwameth baseline or
    an fg-labs `--meth` flag is in play."""
    assert _make_sample().is_meth is False  # bwa-mem2-upstream / no --meth
    assert (
        Sample(name="t", baseline_tool="bwameth", reference="hg38-meth", source="s/").is_meth
        is True
    )
    assert (
        Sample(
            name="t",
            baseline_tool="bwa-mem2-upstream",
            reference="hg38-meth",
            source="s/",
            fg_labs_flags=["--meth"],
        ).is_meth
        is True
    )


def test_sample_meth_reference_invariant_enforced() -> None:
    """A meth sample MUST use a `-meth` reference and a non-meth sample MUST NOT
    — so reference-staging (keyed on the reference) and the `--meth` exec flag
    (keyed on `is_meth`) can never desync from a hand-edited config."""
    # meth tool but plain reference -> reject
    with pytest.raises(ValueError, match="meth"):
        Sample(name="t", baseline_tool="bwameth", reference="hg38", source="s/")
    # --meth flag but plain reference -> reject
    with pytest.raises(ValueError, match="meth"):
        Sample(
            name="t",
            baseline_tool="bwa-mem2-upstream",
            reference="hg38",
            source="s/",
            fg_labs_flags=["--meth"],
        )
    # non-meth tool but meth reference -> reject
    with pytest.raises(ValueError, match="meth"):
        Sample(name="t", baseline_tool="bwa-mem2-upstream", reference="hg38-meth", source="s/")
    # consistent configs are accepted
    Sample(name="t", baseline_tool="bwameth", reference="hg38-meth", source="s/")
    Sample(name="t", baseline_tool="bwa-mem2-upstream", reference="hg38", source="s/")


def test_sample_rejects_alt_aware_methylation() -> None:
    """ALT-awareness on a meth sample must fail at load, not run ALT-naive.

    `_ref_inputs` returns from its bisulfite branches BEFORE the `.alt` append,
    so a meth sample with `alt_aware: true` would stage no sidecar and produce
    exactly the alt-naive output it always did -- while its name and config
    claimed otherwise. That is the one failure mode this flag cannot tolerate:
    a green ALT-aware result proving nothing.
    """
    for baseline_tool, fg_labs_flags in (
        ("bwameth", []),
        ("bwa-mem2-upstream", ["--meth"]),
    ):
        with pytest.raises(ValueError, match="alt_aware"):
            Sample(
                name="t",
                baseline_tool=baseline_tool,
                reference="hg38-meth",
                source="s/",
                fg_labs_flags=fg_labs_flags,
                alt_aware=True,
            )
    # Both halves in isolation are fine.
    Sample(name="t", baseline_tool="bwameth", reference="hg38-meth", source="s/")
    Sample(
        name="t", baseline_tool="bwa-mem2-upstream", reference="hg38", source="s/", alt_aware=True
    )


def test_config_samples_satisfy_meth_invariant() -> None:
    """Every shipped sample already satisfies the meth/reference invariant."""
    cfg = load_config(CONFIG_DIR)
    for sample in cfg.samples.values():
        assert sample.is_meth == sample.reference.endswith("-meth"), sample.name


def test_load_config_includes_new_samples() -> None:
    cfg = load_config(CONFIG_DIR)

    hic = cfg.samples["hic-1M"]
    assert hic.layout == "paired"
    assert hic.baseline_tool == "bwa-mem2-upstream"
    assert hic.reference == "hg38"
    assert hic.fastq_names == ("r1.fq.gz", "r2.fq.gz")

    sbx = cfg.samples["sbx-1M"]
    assert sbx.layout == "single"
    assert sbx.baseline_tool == "bwa-mem2-upstream"
    assert sbx.reference == "hg38"
    assert sbx.fastq_names == ("r1.fq.gz",)


def test_mem_flags_default_empty_and_hic_uses_canonical_hic_flags() -> None:
    cfg = load_config(CONFIG_DIR)
    # mem_flags are empty for ordinary samples (no alignment-mode change).
    assert cfg.samples["wgs-5M"].mem_flags == []
    assert cfg.samples["sbx-1M"].mem_flags == []
    # hic-1M uses canonical Hi-C flags (-5 -S -P): skip mate rescue/pairing,
    # smallest-coord split as primary. Disabling mate rescue also removes the
    # huge mate-SW windows that OOM'd ARM workers.
    assert cfg.samples["hic-1M"].mem_flags == ["-5", "-S", "-P"]


def test_minibwa_flags_translate_mem_flags() -> None:
    cfg = load_config(CONFIG_DIR)
    # Samples with no mem_flags get no minibwa flags.
    assert cfg.samples["wgs-5M"].minibwa_flags == []
    assert cfg.samples["sbx-1M"].minibwa_flags == []
    # hic-1M's bwa `-5 -S -P` maps to minibwa `-5 -P --rescue=0` (minibwa has
    # no `-S`; mate rescue is disabled with `--rescue=0`), so the minibwa Hi-C
    # run skips mate rescue exactly like the bwa-mem3 / bwa-mem2 arms.
    assert cfg.samples["hic-1M"].minibwa_flags == ["-5", "--rescue=0", "-P"]


def test_minibwa_flags_rejects_unmapped_flag() -> None:
    cfg = load_config(CONFIG_DIR)
    bad = dataclasses.replace(cfg.samples["wgs-5M"], mem_flags=["-Z"])
    with pytest.raises(ValueError, match="no minibwa"):
        _ = bad.minibwa_flags


def test_truth_defaults_false_for_ordinary_samples() -> None:
    cfg = load_config(CONFIG_DIR)
    assert cfg.samples["wgs-5M"].truth is False
    assert cfg.samples["meth-twist-emseq-trim-5M"].truth is False
    assert _make_sample().truth is False


def test_truth_rejects_non_boolean() -> None:
    """A non-boolean `truth` value (e.g. quoted YAML) must fail loudly, not be
    silently coerced by bool()."""
    assert _as_bool("s", "truth", True) is True
    assert _as_bool("s", "truth", False) is False
    with pytest.raises(ValueError, match="truth"):
        _as_bool("s", "truth", "yes")


_NESTED_WGS_SUBSETS = ("wgs-10M", "wgs-20M", "wgs-40M")
_SNAKEFILE_TEXT = (REPO_ROOT / "workflow" / "Snakefile").read_text()


def _snakefile_samples(cfg: WorkflowConfig, source: str, named: str | None) -> list[str]:
    """Evaluate `source`, a list expression from the real Snakefile, against `cfg`.

    The Snakefile cannot be imported, so this also evaluates its `SAMPLES`
    assignment, with the run's `--config samples=` set to `named` (`None`: unset).
    Evaluating the real text, rather than restating the predicates here, is what
    keeps these tests from passing while a filter is missing.
    """
    namespace: dict[str, object] = {
        "CONFIG": cfg,
        "config": {} if named is None else {"samples": named},
        "REPS_BASELINE": 1,
        "_archs_for_sample": lambda name: ["c6a"],
        "_is_fast_sample": lambda name: name.endswith("-fast"),
        "_is_compat_sample": lambda name: cfg.samples[name].is_compat,
        "_is_alt_sample": lambda name: cfg.samples[name].alt_aware,
    }
    samples_source = _SNAKEFILE_TEXT.split("\nSAMPLES = ")[1].split('.split(",")\n')[0]
    namespace["SAMPLES"] = eval(samples_source, namespace).split(",")
    result = eval(source, namespace)
    assert isinstance(result, list)
    return [str(item) for item in result]


def _snakefile_sweep_samples(cfg: WorkflowConfig, named: str | None = None) -> list[str]:
    """The Snakefile's `SWEEP_SAMPLES` for a run."""
    # `\n]` for the closing bracket: the body contains `CONFIG.samples[s]`.
    body = _SNAKEFILE_TEXT.split("SWEEP_SAMPLES = [")[1].split("\n]")[0]
    return _snakefile_samples(cfg, f"[{body}\n]", named)


def _snakefile_baseline_all_samples(cfg: WorkflowConfig, named: str | None = None) -> list[str]:
    """The samples `rule baseline_all` requests for a run."""
    rule = _SNAKEFILE_TEXT.split("rule baseline_all:")[1].split("\nrule ")[0]
    targets = _snakefile_samples(cfg, rule.split("    input:\n")[1].strip(), named)
    return [target.split("/")[2] for target in targets]


def test_sweep_defaults_true() -> None:
    """Every existing sample keeps joining the sweep unless it opts out."""
    assert _make_sample().sweep is True
    cfg = load_config(CONFIG_DIR)
    assert cfg.samples["wgs-5M"].sweep is True
    opted_out = sorted(n for n, s in cfg.samples.items() if not s.sweep)
    assert opted_out == sorted(_NESTED_WGS_SUBSETS)


def test_nested_wgs_subsets_are_defined_with_sweep_false() -> None:
    """The long-run subsets mirror wgs-5M except for their source and `sweep`."""
    cfg = load_config(CONFIG_DIR)
    base = cfg.samples["wgs-5M"]
    for name in _NESTED_WGS_SUBSETS:
        sample = cfg.samples[name]
        assert sample.sweep is False, name
        size = name.removeprefix("wgs-")
        assert sample.source == f"data/wgs/1kg-HG00096/downsampled-{size}/"
        assert dataclasses.replace(base, name=name, source=sample.source, sweep=False) == sample


def test_sweep_false_samples_stay_out_of_the_sweep() -> None:
    """`sweep: false` keeps a sample out of `rule all` (and so Gate #1) while
    leaving the existing sweep membership untouched."""
    cfg = load_config(CONFIG_DIR)
    sweep = _snakefile_sweep_samples(cfg)
    assert "wgs-5M" in sweep
    for name in _NESTED_WGS_SUBSETS:
        assert name not in sweep
    # Not vacuous: removing only the `sweep` flag must put them back in.
    flipped = dataclasses.replace(
        cfg,
        samples={
            n: dataclasses.replace(s, sweep=True) if n in _NESTED_WGS_SUBSETS else s
            for n, s in cfg.samples.items()
        },
    )
    assert set(_snakefile_sweep_samples(flipped)) - set(sweep) == set(_NESTED_WGS_SUBSETS)


@pytest.mark.parametrize("name", _NESTED_WGS_SUBSETS)
def test_sweep_false_samples_run_when_named(name: str) -> None:
    """`--config samples=wgs-40M` is the documented way to run one, so naming it
    must select it; otherwise `rule all` would silently request nothing."""
    cfg = load_config(CONFIG_DIR)
    assert _snakefile_sweep_samples(cfg, named=name) == [name]
    assert _snakefile_sweep_samples(cfg, named=f"wgs-5M,{name}") == ["wgs-5M", name]


def test_naming_a_sample_does_not_lift_the_other_sweep_filters() -> None:
    """Naming overrides `sweep: false` only: fast, compat, ALT and truth samples have
    their own targets and stay out of the sweep."""
    cfg = load_config(CONFIG_DIR)
    named = "wgs-5M,wgs-5M-fast,wgs-5M-compat,wgs-5M-alt,sim-wgs-place"
    assert _snakefile_sweep_samples(cfg, named=named) == ["wgs-5M"]


def test_baseline_all_follows_the_same_sample_selection() -> None:
    """By default it must not mint 40M-pair bwa-mem2 baselines; named, it runs only those."""
    cfg = load_config(CONFIG_DIR)
    default = _snakefile_baseline_all_samples(cfg)
    assert "wgs-5M" in default
    assert not set(_NESTED_WGS_SUBSETS) & set(default)
    assert _snakefile_baseline_all_samples(cfg, named="wgs-40M") == ["wgs-40M"]


def test_opt_in_samples_match_opt_in_uploads() -> None:
    """`sweep: false` and the upload map's `opt_in` state one fact in two places."""
    sweep_false = {n for n, s in load_config(CONFIG_DIR).samples.items() if not s.sweep}
    opt_in = {n for n, src in sample_sources("bucket").items() if src.opt_in}
    assert sweep_false == opt_in


def test_nested_wgs_subsets_carry_the_wgs_5m_drift_budget() -> None:
    entries = yaml.safe_load((REPO_ROOT / "docs" / "expected-divergences.yaml").read_text())
    for entry in entries["divergences"]:
        if "wgs-5M" in (entry.get("samples") or []):
            assert set(_NESTED_WGS_SUBSETS) <= set(entry["samples"]), entry["id"]


def test_sweep_rejects_non_boolean(tmp_path: Path) -> None:
    """A quoted `sweep: "false"` would be truthy under bool(); it must fail loudly."""
    _write_minimal_config(tmp_path, compare_options=None)
    samples_path = tmp_path / "samples.yaml"
    samples_yaml = yaml.safe_load(samples_path.read_text())
    samples_yaml["samples"]["probe"]["sweep"] = "false"
    samples_path.write_text(yaml.safe_dump(samples_yaml))
    with pytest.raises(ValueError, match="sweep"):
        load_config(tmp_path)


def test_sim_samples_are_truth_samples() -> None:
    cfg = load_config(CONFIG_DIR)
    for name in (
        "sim-wgs-place",
        "sim-wgs-vars",
        "sim-meth-place",
        "sim-meth-place-genomic",
        "sim-meth-vars",
        "sim-meth-vars-genomic",
        "sim-smoke-vars",
        "sim-smoke-meth-vars",
        "sim-smoke-meth-vars-genomic",
    ):
        assert cfg.samples[name].truth is True, name


def test_sim_non_meth_arms() -> None:
    """Non-meth sim datasets carry no fg_labs_flags and use the hg38 reference +
    bwa-mem2 baseline (graded vs minibwa + upstream)."""
    cfg = load_config(CONFIG_DIR)
    for name in ("sim-wgs-place", "sim-wgs-vars"):
        sample = cfg.samples[name]
        assert sample.reference == "hg38"
        assert sample.baseline_tool == "bwa-mem2-upstream"
        assert sample.fg_labs_flags == []


def test_sim_meth_collapsed_and_genomic_arms_share_source() -> None:
    """The genomic D3 arm is a separate sample sharing FASTQs + truth (`source`)
    with its collapsed sibling; only the fg_labs_flags differ."""
    cfg = load_config(CONFIG_DIR)
    collapsed = cfg.samples["sim-meth-vars"]
    genomic = cfg.samples["sim-meth-vars-genomic"]
    assert collapsed.source == genomic.source == "data/sim/sim-meth-vars/"
    assert collapsed.reference == genomic.reference == "hg38-meth"
    assert collapsed.fg_labs_flags == ["--meth"]
    assert genomic.fg_labs_flags == ["--meth", "--meth-scoring", "genomic"]


def test_fast_siblings_share_source_and_only_add_fast_flag() -> None:
    """Each `--fast` preset sibling (fg-labs/bwa-mem3 PR #189) shares its base
    sample's `source`, reference, and baseline_tool, and differs only by adding
    `--fast` to fg_labs_flags — so default-vs-fast isolates the preset."""
    cfg = load_config(CONFIG_DIR)
    pairs = {
        "wgs-5M": "wgs-5M-fast",
        "wes-5M": "wes-5M-fast",
        "panel-agilent-qxt-5M": "panel-agilent-qxt-5M-fast",
        "hic-1M": "hic-1M-fast",
        "sbx-1M": "sbx-1M-fast",
        "meth-twist-emseq-trim-5M": "meth-twist-emseq-trim-5M-fast",
        "sim-wgs-place": "sim-wgs-place-fast",
        "sim-wgs-vars": "sim-wgs-vars-fast",
        "sim-meth-place": "sim-meth-place-fast",
        "sim-meth-vars": "sim-meth-vars-fast",
    }
    for base_name, fast_name in pairs.items():
        base = cfg.samples[base_name]
        fast = cfg.samples[fast_name]
        assert fast.source == base.source, fast_name
        assert fast.reference == base.reference, fast_name
        assert fast.baseline_tool == base.baseline_tool, fast_name
        assert fast.truth == base.truth, fast_name
        # Layout + mem_flags must be preserved so fast-vs-default stays
        # apples-to-apples (sbx is single-end; hic carries -5 -S -P).
        assert fast.layout == base.layout, fast_name
        assert fast.mem_flags == base.mem_flags, fast_name
        # The fast arm's flags are the base's flags plus `--fast`, nothing else.
        assert fast.fg_labs_flags == [*base.fg_labs_flags, "--fast"], fast_name
        # is_meth must agree with the (shared) reference — `--fast` never flips it.
        assert fast.is_meth == base.is_meth, fast_name


def test_meth_fast_sibling_keeps_compare_ignore_tags() -> None:
    """The meth `--fast` sibling carries the same bisulfite ignore-tags so its
    vs-default / vs-baseline compares stay apples-to-apples with the default."""
    cfg = load_config(CONFIG_DIR)
    base = cfg.ignore_tags("meth-twist-emseq-trim-5M", "vs_baseline")
    fast = cfg.ignore_tags("meth-twist-emseq-trim-5M-fast", "vs_baseline")
    assert fast == base


def test_every_meth_arm_resolves_the_same_ignore_list() -> None:
    """All four meth arms resolve to one identical vs_baseline list.

    The list is derived from `METH_IGNORE_TAGS` off `is_meth` rather than
    declared per sample, so the smoke and `--fast` arms cannot drift from the
    real ones by someone editing one YAML block and missing the others.
    """
    cfg = load_config(CONFIG_DIR)
    meth_samples = [
        "meth-twist-emseq-trim-5M",
        "meth-twist-emseq-trim-5M-fast",
        "smoke-meth-trim",
        "smoke-meth-trim-fast",
    ]
    resolved = {s: cfg.ignore_tags(s, "vs_baseline") for s in meth_samples}
    assert len(set(map(tuple, resolved.values()))) == 1, resolved
    assert set(resolved["smoke-meth-trim"]) >= METH_IGNORE_TAGS


def test_ignore_tags_extend_rather_than_replace_the_kind_default() -> None:
    """A sample override must ADD to its kind's default, not shadow it.

    The meth samples need the cross-tool default (`MQ`/`HN`) *and* their own
    bisulfite additions; replace-semantics would silently drop the former and
    score 0% concordance.
    """
    cfg = load_config(CONFIG_DIR)
    tags = cfg.ignore_tags("meth-twist-emseq-trim-5M", "vs_baseline")
    assert {"MQ", "HN"}.issubset(tags), "kind default survived the override"
    # NM/MD/XA/SA are, or embed, an edit distance against the converted
    # reference; XM/XG/XR and YD/YC/RG are the two aligners' disjoint tag sets.
    assert {"NM", "MD", "XA", "SA", "XM", "XG", "XR", "YD", "YC", "RG"}.issubset(tags)


def test_same_behaviour_comparisons_skip_nothing() -> None:
    """bwa-mem3 vs bwa-mem3 at the same search settings compares every tag.

    Covers meth samples too: the bisulfite exclusions exist only because bwameth
    computes those tags against a converted reference. Against another bwa-mem3
    they are directly comparable, and excluding them would blind the comparisons
    best placed to catch a tag-only regression.

    No exceptions. Meth `vs_golden` briefly carried one -- MQ/HN, for the span
    where the blessed golden predated fg-labs/bwa-mem3#304 and so lacked tags the
    build under test emitted. The v0.8.0 golden (4acb0956) is post-#304, both
    sides carry them, and the exemption is gone.
    """
    cfg = load_config(CONFIG_DIR)
    for sample in ("wgs-5M", "meth-twist-emseq-trim-5M", "sbx-1M"):
        for kind in ("vs_golden", "vs_x86"):
            assert set(cfg.ignore_tags(sample, kind)) == set(), f"{sample}/{kind}"


def test_vs_default_skips_the_candidate_set_tags() -> None:
    """`--fast` vs default is same-binary but NOT same-behaviour.

    The preset prunes the candidate set by design, so the tags describing that
    set (XS/XA/SA/HN, plus MQ via MAPQ repair) diverge mechanically and carry no
    placement information — measured at up to +21.8pp of drift, which would
    swamp the MAPQ-stratified placement signal this comparison exists to
    produce. Tags describing the CHOSEN alignment stay strict.
    """
    cfg = load_config(CONFIG_DIR)
    skipped = cfg.ignore_tags("wgs-5M", "vs_default")
    assert set(skipped) == {"XS", "HN", "XA", "SA", "MQ"}
    for kept in ("AS", "MD", "NM", "MC"):
        assert kept not in skipped, f"{kept} describes the chosen alignment; keep it strict"


def test_retired_flat_ignore_tags_is_rejected(tmp_path: Path) -> None:
    """A config from before the policy was per-kind must fail, not be ignored.

    Silently ignoring `compare_options` is precisely the bug this replaced
    (bench #34): the config read as though tags were filtered while nothing
    ever consulted it.
    """
    _write_minimal_config(tmp_path, compare_options={"ignore_tags": ["YD"]})
    with pytest.raises(ValueError, match="retired flat"):
        load_config(tmp_path)


def test_unknown_compare_options_kind_is_rejected(tmp_path: Path) -> None:
    _write_minimal_config(tmp_path, compare_options={"vs_bogus": {"ignore_tags": ["YD"]}})
    with pytest.raises(ValueError, match="unknown comparison kind"):
        load_config(tmp_path)


@pytest.mark.parametrize("options", [["vs_baseline"], "vs_baseline", 3])
def test_non_mapping_compare_options_is_rejected_clearly(tmp_path: Path, options: object) -> None:
    """A mistyped `compare_options` must fail like every other malformed config:
    a `ValueError` naming the sample and the key.

    Without an explicit guard these reach `dict(...)`, which raises a `ValueError`
    about a "dictionary update sequence" -- naming neither the sample nor the
    key -- or, for a non-iterable, a `TypeError`, which is not even the type this
    loader documents itself as raising.
    """
    _write_minimal_config(tmp_path, compare_options=options)
    with pytest.raises(ValueError, match="compare_options"):
        load_config(tmp_path)


def test_unknown_key_in_a_per_sample_kind_body_is_rejected(tmp_path: Path) -> None:
    """A typo'd key inside a kind body reads nothing and does nothing.

    `expect_tag` (singular) would load clean and allowlist exactly zero tags --
    the silently-inert config this guard exists to reject, arriving through the
    one door that was not checking.
    """
    _write_minimal_config(tmp_path, compare_options={"vs_baseline": {"expect_tag": ["XM"]}})
    with pytest.raises(ValueError, match="unknown key"):
        load_config(tmp_path)


def test_unknown_key_in_a_compare_defaults_kind_body_is_rejected(tmp_path: Path) -> None:
    """Same rule for the top-level block. A typo'd `ignore_tag` there is not
    caught by the non-empty `expect_tags` requirement, so it needs its own check.
    """
    _write_minimal_config(
        tmp_path,
        compare_options={},
        compare_defaults={
            kind: {
                "expect_tags": ["NM"],
                **({"ignore_tag": ["MQ"]} if kind == "vs_baseline" else {}),
            }
            for kind in COMPARE_KINDS
        },
    )
    with pytest.raises(ValueError, match="unknown key"):
        load_config(tmp_path)


def test_absent_compare_options_is_not_an_error(tmp_path: Path) -> None:
    """A bare `compare_options:` header parses to `None`, which is exactly what
    `data.get(...)` yields for a sample that omits the key entirely -- the common
    case. The two are indistinguishable here, so `None` must mean "no overrides"
    rather than an error, matching `_validate_compare_defaults`.
    """
    _write_minimal_config(tmp_path, compare_options=None)
    cfg = load_config(tmp_path)
    assert cfg.samples["probe"].compare_options == {}


def test_unknown_compare_defaults_kind_is_rejected(tmp_path: Path) -> None:
    """A typo'd kind in the top-level block would silently apply to nothing."""
    _write_minimal_config(
        tmp_path, compare_options={}, compare_defaults={"vs_bogus": {"ignore_tags": ["YD"]}}
    )
    with pytest.raises(ValueError, match="unknown comparison kind"):
        load_config(tmp_path)


def test_compare_defaults_kind_body_must_be_a_mapping(tmp_path: Path) -> None:
    """`vs_baseline: [MQ]` is the natural mistake; it must not parse as a policy."""
    _write_minimal_config(tmp_path, compare_options={}, compare_defaults={"vs_baseline": ["MQ"]})
    with pytest.raises(ValueError, match="must be a mapping"):
        load_config(tmp_path)


def test_compare_defaults_ignore_tags_must_be_a_list_of_strings(tmp_path: Path) -> None:
    """A bare scalar would otherwise iterate per character into bogus tags."""
    _write_minimal_config(
        tmp_path, compare_options={}, compare_defaults={"vs_baseline": {"ignore_tags": "MQ"}}
    )
    with pytest.raises(ValueError, match="ignore_tags"):
        load_config(tmp_path)


def test_compare_defaults_must_be_a_mapping(tmp_path: Path) -> None:
    """The block itself, not just each kind's body, has to be a mapping."""
    _write_minimal_config(tmp_path, compare_options={}, compare_defaults=["vs_baseline"])
    with pytest.raises(ValueError, match="`compare_defaults` must be a mapping"):
        load_config(tmp_path)


# ---------------------------------------------------------------------------
# Tag-set guard: expect_tags / absent_ok_tags resolution
# ---------------------------------------------------------------------------


def test_missing_expect_tags_is_rejected_at_load(tmp_path: Path) -> None:
    _write_minimal_config(
        tmp_path,
        compare_options={},
        compare_defaults={kind: {"ignore_tags": ["MQ"]} for kind in COMPARE_KINDS},
    )
    with pytest.raises(ValueError, match="non-empty `expect_tags`"):
        load_config(tmp_path)


def test_expect_tags_extend_rather_than_replace_the_kind_default(tmp_path: Path) -> None:
    """Same extend-not-replace invariant `ignore_tags` relies on: a per-sample
    addition must not drop the kind's default out from under it."""
    _write_minimal_config(
        tmp_path,
        compare_options={"vs_baseline": {"expect_tags": ["ZZ"]}},
        compare_defaults={kind: {"expect_tags": ["NM", "MD"]} for kind in COMPARE_KINDS},
    )
    cfg = load_config(tmp_path)
    assert cfg.expect_tags("probe", "vs_baseline") == ["MD", "NM", "ZZ"]


def test_every_meth_sample_excludes_the_bisulfite_tags_from_vs_baseline() -> None:
    """The ignore half of the bisulfite fact must be derived in lockstep with the
    allowlist half, on EVERY meth sample -- not just the ones somebody annotated.

    When only `expect_tags` was derived, 8 of 12 meth samples carried nothing but
    the MQ/HN default. Promoting one into `SWEEP_SAMPLES` would have sent
    NM/MD/XA/SA strict against bwameth (each >99.5% divergent, so a ~100% crater)
    while the guard stayed silent, because METH_EXTRA_TAGS had already
    allowlisted every tag involved. That is the bench #34 shape exactly.
    """
    # The real config carries the two twist/smoke meth samples, their `-fast`
    # siblings, and the sim-meth family; guard against the loop silently
    # iterating over nothing if that set is ever pared back.
    min_meth_samples = 10
    cfg = load_config(CONFIG_DIR)
    meth = [n for n, s in cfg.samples.items() if s.is_meth]
    assert len(meth) >= min_meth_samples, "expected the full sim-meth family in the config"
    for name in meth:
        assert set(cfg.ignore_tags(name, "vs_baseline")) >= METH_IGNORE_TAGS, name
        # Only the cross-tool kind: the other three are meth-vs-meth, where every
        # tag is comparable and excluding these would blind a real regression.
        for kind in ("vs_golden", "vs_x86"):
            assert not (METH_IGNORE_TAGS & set(cfg.ignore_tags(name, kind))), f"{name}/{kind}"
    # Non-meth samples are untouched by the derivation.
    assert set(cfg.ignore_tags("wgs-5M", "vs_baseline")) == {"MQ", "HN"}


def test_meth_vs_golden_is_strict_on_every_tag() -> None:
    """`vs_golden` carries no tag exemptions, for meth or anything else.

    Two fg-labs builds should be ~identical, so this is the one comparison meant
    to be strict on every tag, and Gate #2 wants >= 99.999% concordance.

    meth briefly was an exception. fg-labs/bwa-mem3#304 made `--meth` emit MQ:i
    and HN:i for the first time, so while the blessed golden predated it a query
    that HAS both tags was compared against a golden that lacks them -- 100%
    `query_only` on two tags, on every meth cell, i.e. a hard gate failure caused
    by an upstream FIX. The v0.8.0 golden (4acb0956) is post-#304, both sides now
    carry the tags, and the exemption was removed with that re-bless.

    Asserted as EQUALITY, not containment: a superset check would let a later
    per-sample `ignore_tags` entry weaken this silently. Adding any exemption
    here should cost a deliberate test edit.
    """
    cfg = load_config(CONFIG_DIR)
    meth = [n for n, s in cfg.samples.items() if s.is_meth]
    assert meth, "expected meth samples in the config"
    for name in meth:
        assert set(cfg.ignore_tags(name, "vs_golden")) == set(), name
    # Non-meth vs_golden is strict for the same reason.
    assert cfg.ignore_tags("wgs-5M", "vs_golden") == []


def test_the_two_halves_of_the_bisulfite_fact_stay_consistent() -> None:
    """Every tag excluded from the meth score must also be anticipated by the
    allowlist, or the dead-entry audit would have nothing to check it against.

    Checked across EVERY comparison kind, not just `vs_baseline`, so that a kind
    which later grows an ignore entry is pinned the moment it does.
    """
    cfg = load_config(CONFIG_DIR)
    for name, sample in cfg.samples.items():
        if not sample.is_meth:
            continue
        for kind in COMPARE_KINDS:
            ignored = set(cfg.ignore_tags(name, kind))
            expected = set(cfg.expect_tags(name, kind))
            assert ignored <= expected, (
                f"{name}/{kind}: {ignored - expected} ignored but not expected"
            )


def test_single_end_samples_excuse_the_mate_tags_from_the_audit() -> None:
    """`sbx-1M` is single-end, so MQ cannot exist and `vs_baseline`'s MQ ignore
    entry would otherwise read as dead config."""
    cfg = load_config(CONFIG_DIR)
    assert cfg.samples["sbx-1M"].layout == "single"
    assert "MQ" in cfg.absent_ok_tags("sbx-1M", "vs_baseline")
    # Paired-end samples emit MQ, so nothing is excused there.
    assert cfg.absent_ok_tags("wgs-5M", "vs_baseline") == []


def test_meth_samples_excuse_mq_and_hn_from_the_audit() -> None:
    """On a build predating fg-labs/bwa-mem3#304 neither side emits MQ or HN under
    `--meth`, so both `vs_baseline` ignore entries match no record.

    `vs_golden` excuses nothing. `absent_ok_tags` intersects the DERIVED ignore
    list, and meth `vs_golden` no longer carries one: it briefly did, while the
    blessed golden predated #304, and that exemption went away with the v0.8.0
    re-bless. `vs_baseline` keeps its two entries because bwameth will never emit
    MQ or HN, whatever bwa-mem3 does.
    """
    cfg = load_config(CONFIG_DIR)
    assert set(cfg.absent_ok_tags("meth-twist-emseq-trim-5M", "vs_baseline")) == (
        METH_UNEMITTED_TAGS | METH_CONDITIONAL_TAGS
    )
    assert cfg.absent_ok_tags("meth-twist-emseq-trim-5M", "vs_golden") == []
    # vs_x86 ignores nothing for meth, so there is nothing to excuse there.
    assert cfg.absent_ok_tags("meth-twist-emseq-trim-5M", "vs_x86") == []


def test_absent_ok_tags_never_exceeds_the_ignore_list() -> None:
    """Excusing a tag that is not ignored would itself be inert config: only
    ignore entries are ever audited. Non-meth `vs_golden` ignores nothing, so
    nothing can be excused there even though the sample is single-end."""
    cfg = load_config(CONFIG_DIR)
    for sample in ("sbx-1M", "meth-twist-emseq-trim-5M"):
        for kind in COMPARE_KINDS:
            excused = set(cfg.absent_ok_tags(sample, kind))
            ignored = set(cfg.ignore_tags(sample, kind))
            assert excused <= ignored, f"{sample}/{kind}: {excused - ignored} not ignored"
    assert cfg.absent_ok_tags("sbx-1M", "vs_golden") == []


def test_malformed_tag_names_are_rejected_at_load(tmp_path: Path) -> None:
    """A typo in `expect_tags` cannot be caught at run time the way one in
    `ignore_tags` can -- the list means "may appear", so an entry that can never
    appear is indistinguishable from one that legitimately does not. Reject the
    shape at load instead, or the guard's own config escapes the rule the guard
    enforces.
    """
    for bad in ("NMX", "N", "1N", ""):
        _write_minimal_config(
            tmp_path,
            compare_options={},
            compare_defaults={kind: {"expect_tags": ["NM", bad]} for kind in COMPARE_KINDS},
        )
        with pytest.raises(ValueError, match="malformed aux tag name"):
            load_config(tmp_path)


def test_well_formed_tag_names_are_accepted(tmp_path: Path) -> None:
    """Guard against the validator being too strict: digits are legal in the
    second position (`X1`), and case is not constrained (`pa`)."""
    _write_minimal_config(
        tmp_path,
        compare_options={},
        compare_defaults={kind: {"expect_tags": ["NM", "X1", "pa"]} for kind in COMPARE_KINDS},
    )
    cfg = load_config(tmp_path)
    assert cfg.expect_tags("probe", "vs_baseline") == ["NM", "X1", "pa"]


def test_every_resolver_rejects_an_unknown_comparison_kind() -> None:
    """All three delegate to the same `_resolve_tags` guard clause."""
    cfg = load_config(CONFIG_DIR)
    for resolver in (cfg.ignore_tags, cfg.expect_tags, cfg.absent_ok_tags):
        with pytest.raises(ValueError, match="unknown comparison kind"):
            resolver("wgs-5M", "vs_nonsense")


def test_the_whole_policy_resolves_for_every_sample_and_kind() -> None:
    """Truth (`sim-*`) samples are excluded from the concordance sweep today, so
    they never reach compare-bams. They must still resolve to a usable policy on
    BOTH halves: the derived rules key off `layout` / `is_meth`, which those
    samples already set, so adding one to the sweep later cannot silently
    produce an unguarded comparison.

    Both halves is the load-bearing word. An earlier version of this test
    asserted only the allowlist, which made its own docstring false -- the ignore
    half was still per-sample YAML that 8 of 12 meth samples did not carry.
    """
    cfg = load_config(CONFIG_DIR)
    for name, sample in cfg.samples.items():
        for kind in COMPARE_KINDS:
            assert cfg.expect_tags(name, kind), f"{name}/{kind} has no allowlist"
            # Meth samples -- including every sim-meth-* -- pick both halves of
            # the bisulfite fact up from `is_meth` with no per-sample YAML.
            if sample.is_meth:
                assert set(cfg.expect_tags(name, kind)) >= METH_EXTRA_TAGS, f"{name}/{kind}"
                if kind == "vs_baseline":
                    assert set(cfg.ignore_tags(name, kind)) >= METH_IGNORE_TAGS, f"{name}/{kind}"


def test_known_but_unemitted_tags_are_deliberately_not_allowlisted() -> None:
    """`pa` and non-meth `RG` are emittable by bwa-mem3's source but produced by
    nothing this benchmark runs -- 0 of 46 census cells.

    Statically, the three writers can emit
    `AS HN MC MD MQ NM OA pa RG SA XA XG XL XM XR XS YQ`; these two, plus the
    `--alt-project` tags `XL`/`OA` (nothing here passes that flag), are the
    difference between that set and what we allowlist. `pa` needs `p.alt_sc > 0`, i.e. a
    `.alt` file our hg38 does not ship; `RG` needs `-R`, which nothing passes on
    the bwa-mem3 side (bwameth sets it on its own output, which is why RG is in
    METH_EXTRA_TAGS but not in the non-meth allowlist).

    Leaving them out is the point: either appearing signals a configuration
    change that alters what concordance MEANS -- ALT-aware mapping, or read
    groups -- and the guard should force that decision rather than absorb it.
    The set lives here rather than in the production module because nothing in
    production reads it; it is a pinned decision, and this is what pins it.
    """
    known_unemitted = frozenset({"pa", "RG", "XL", "OA"})
    cfg = load_config(CONFIG_DIR)
    for kind in COMPARE_KINDS:
        allowed = set(cfg.expect_tags("wgs-5M", kind))
        assert not (allowed & known_unemitted), (
            f"{kind} allowlists a tag we deliberately want to fail on: {allowed & known_unemitted}"
        )
    # RG is the one exception, and only on the meth side, where bwameth emits it.
    assert "RG" in cfg.expect_tags("meth-twist-emseq-trim-5M", "vs_baseline")


def test_shipped_allowlist_covers_every_tag_the_shipped_policy_ignores() -> None:
    """An ignored tag absent from `expect_tags` is fine for the guard (ignore
    membership alone anticipates it), but it means the two lists disagree about
    what this comparison emits. Keep them consistent for the non-derived tags."""
    cfg = load_config(CONFIG_DIR)
    for kind in COMPARE_KINDS:
        ignored = set(cfg.ignore_tags("wgs-5M", kind))
        expected = set(cfg.expect_tags("wgs-5M", kind))
        assert ignored <= expected, f"{kind}: {ignored - expected} ignored but not in expect_tags"


def test_as_str_list_accepts_list_of_strings() -> None:
    assert _as_str_list("s", "mem_flags", ["-5", "-S"]) == ["-5", "-S"]


def test_as_str_list_accepts_empty_default() -> None:
    assert _as_str_list("s", "mem_flags", []) == []


def test_as_str_list_rejects_scalar_string() -> None:
    # A bare YAML string would be silently split into ['-', '5'] by list();
    # the loader must reject it instead.
    with pytest.raises(ValueError, match="mem_flags"):
        _as_str_list("s", "mem_flags", "-5")


def test_as_str_list_rejects_non_string_elements() -> None:
    with pytest.raises(ValueError, match="fg_labs_flags"):
        _as_str_list("s", "fg_labs_flags", [1, 2])


def test_as_positive_int_accepts_an_int() -> None:
    assert _as_positive_int("ladder entry", "threads", 16) == EXPECTED_THREADS


@pytest.mark.parametrize(
    "value",
    [
        16.9,  # would silently TRUNCATE to 16 under int()
        "16",  # a quoted YAML scalar
        True,  # bool subclasses int; int(True) == 1
        0,  # a rung of zero threads is not a rung
        -1,
        None,
    ],
)
def test_as_positive_int_rejects_anything_int_like(value: object) -> None:
    """The point of the loader is to fail loudly, not to coerce."""
    with pytest.raises(ValueError, match="must be an integer >= 1"):
        _as_positive_int("ladder entry", "threads", value)


# Three is the smallest count whose median rejects a single outlier rep, which
# is the failure the ladder actually sees (one host stall in one rung).
_MIN_LADDER_REPS = 3


def _thread_scaling_yaml(**overrides: object) -> dict[str, object]:
    """A minimal valid `thread_scaling` block, with keys overridable per test."""
    return {
        "sample": "wgs-5M",
        "arch": "c8g64",
        "ladder": [{"threads": 1, "reps": 1}, {"threads": 16, "reps": 3}],
        "max_efficiency_drop_pp": 3.0,
        **overrides,
    }


def _thread_scaling(**overrides: object) -> ThreadScaling:
    cfg = load_config(CONFIG_DIR)
    return _thread_scaling_from(
        _thread_scaling_yaml(**overrides), samples=cfg.samples, archs=cfg.archs
    )


def _arena_yaml(**overrides: object) -> dict[str, object]:
    """A minimal valid `arena` block, with keys overridable per test."""
    return {
        "sample": "wgs-5M",
        "archs": ["c7i", "c8g"],
        "reps": 3,
        "threads": 16,
        **overrides,
    }


def _arena(**overrides: object) -> Arena:
    cfg = load_config(CONFIG_DIR)
    return _arena_from(
        _arena_yaml(**overrides),
        samples=cfg.samples,
        archs=cfg.archs,
        references=cfg.references,
    )


def test_thread_scaling_accepts_a_well_formed_ladder() -> None:
    scaling = _thread_scaling()
    assert [(step.threads, step.reps) for step in scaling.ladder] == [(1, 1), (16, 3)]
    assert scaling.max_threads == EXPECTED_THREADS


def test_shipped_ladder_replicates_t1_no_less_than_any_other_rung() -> None:
    """T(1) must never be the least-replicated rung in the SHIPPED ladder.

    `E(n) = T(1) / (n * T(n))` divides by T(1) at every rung, so T(1) is read
    once per efficiency value and its noise lands in all of them at once. An
    unreplicated T(1) is therefore the worst possible place to save ladder time,
    which is exactly where the ladder used to save it.

    Not hypothetical: with reps:1 at t=1, the measured value fell monotonically
    1506.8 -> 1342.3 -> 1244.7 s over three releases whose diffs contain no SIMD,
    FMI or Makefile change, while the 5-rep sweep stayed flat. That drift both
    manufactured a Gate #3 failure on the v0.9.0 bless and ratchets the bar for
    the next release.

    Asserted against `load_config`, not the YAML text, so it holds however the
    ladder is spelled -- and stated as a relation to the other rungs rather than
    a hardcoded 3, so retuning the ladder's depth cannot quietly re-strand T(1).
    """
    ladder = load_config(CONFIG_DIR).thread_scaling.ladder
    reps = {step.threads: step.reps for step in ladder}
    assert 1 in reps, "the ladder must have a T(1) rung; efficiency is undefined without it"
    assert reps[1] >= max(reps.values()), (
        f"T(1) is replicated {reps[1]}x but some rung has more ({max(reps.values())}x); "
        "T(1) is the divisor for every efficiency value and must be the best-measured rung"
    )
    assert min(reps.values()) >= _MIN_LADDER_REPS, (
        f"every rung needs >= {_MIN_LADDER_REPS} reps for a meaningful median; got {reps}"
    )


@pytest.mark.parametrize(
    "ladder",
    [
        [{"threads": 1, "reps": 1}, {"threads": 16.9, "reps": 3}],  # truncates to 16
        [{"threads": 1, "reps": 1}, {"threads": 16, "reps": True}],  # bool -> 1 rep
        [{"threads": 1, "reps": 1}, {"threads": "16", "reps": 3}],  # quoted scalar
        [{"threads": 1, "reps": 0}],  # zero reps measures nothing
    ],
)
def test_thread_scaling_rejects_non_integer_ladder_values(ladder: object) -> None:
    """A mistyped rung must fail at load time, not an hour into a spot job."""
    with pytest.raises(ValueError, match="must be an integer >= 1"):
        _thread_scaling(ladder=ladder)


@pytest.mark.parametrize("drop", [True, "3.0", -1.0, float("nan"), float("inf")])
def test_thread_scaling_rejects_a_non_numeric_tolerance(drop: object) -> None:
    """The tolerance gates releases; a coerced value gates against the wrong number.

    `nan` and `inf` are numeric and not `< 0`, so a plain range check lets them
    through: `nan` makes every comparison false (the gate never fires) and `inf`
    makes it unbounded (the gate can never fail). Both silently disable Gate #3.
    """
    with pytest.raises(ValueError, match="max_efficiency_drop_pp"):
        _thread_scaling(max_efficiency_drop_pp=drop)


@pytest.mark.parametrize("seconds", [True, "10", 0, -1.0, float("nan"), float("inf")])
def test_thread_scaling_rejects_a_bad_host_probe_budget(seconds: object) -> None:
    """The value is pasted into the ladder's shell body, so it must fail at load.

    A malformed one reaches `emit-host-probe` as a literal argument its numeric
    guard rejects with a usage error, which would abort a ~45-minute Batch job over
    a diagnostic. Zero is rejected too: a zero-second probe measures nothing.
    """
    with pytest.raises(ValueError, match="host_probe_seconds"):
        _thread_scaling(host_probe_seconds=seconds)


def test_host_probe_budget_is_optional_and_defaults() -> None:
    """A diagnostic probe's duration is not a decision a config must make.

    `_thread_scaling_yaml` omits the key entirely, so this also pins that an older
    config (or a `--configfile` override that predates the probe) still loads.
    """
    assert _thread_scaling().host_probe_seconds > 0


def test_shipped_config_sets_a_host_probe_budget() -> None:
    """The shipped ladder must actually probe; the default is a fallback, not a plan."""
    assert load_config(CONFIG_DIR).thread_scaling.host_probe_seconds > 0


@pytest.mark.parametrize("seconds", [True, "10", 0, -1.0, float("nan"), float("inf")])
def test_arena_rejects_a_bad_host_probe_budget(seconds: object) -> None:
    """Same rigour as `thread_scaling.host_probe_seconds`, for the same reason:
    the value is pasted into `align_arena`'s shell body, so a malformed one
    would fail a paid on-demand Batch job rather than the config load.

    Before this validation existed, `_arena_from` did a bare `float(...)`
    conversion -- which accepts a bool (`true` -> 1.0), `nan`, `inf`, and 0
    without complaint, and its error (a bare `TypeError`/`ValueError` from
    `float()` itself, if the value even fails to convert at all) would not
    name `arena.host_probe_seconds` the way every sibling validator's does.
    """
    with pytest.raises(ValueError, match=r"arena\.host_probe_seconds"):
        _arena(host_probe_seconds=seconds)


def test_arena_host_probe_budget_is_optional_and_defaults() -> None:
    assert _arena().host_probe_seconds > 0


def test_shipped_config_sets_an_arena_host_probe_budget() -> None:
    assert load_config(CONFIG_DIR).arena.host_probe_seconds > 0


@pytest.mark.parametrize("seconds", [True, "2", 0, -1.0, float("nan"), float("inf")])
def test_arena_rejects_a_bad_label_probe_budget(seconds: object) -> None:
    """Same rigour as `arena.host_probe_seconds`, for the same reason: the
    value is pasted into `align_arena`'s shell body
    (`emit-host-probe "round-${block}-${round}" {params.label_probe_seconds}`), so a
    malformed one would fail a paid on-demand Batch job rather than the
    config load."""
    with pytest.raises(ValueError, match=r"arena\.label_probe_seconds"):
        _arena(label_probe_seconds=seconds)


def test_arena_label_probe_budget_is_optional_and_defaults() -> None:
    assert _arena().label_probe_seconds > 0


def test_shipped_config_sets_an_arena_label_probe_budget() -> None:
    assert load_config(CONFIG_DIR).arena.label_probe_seconds > 0


_DENSE_REFS = {
    "hg38": {"key": "references/hg38/", "fasta_name": "x.fasta"},
    "hg38-u1": {"key": "references/hg38-u1/", "fasta_name": "x.fasta"},
    "hg38-u2": {"key": "references/hg38-u2/", "fasta_name": "x.fasta"},
}


def test_validate_dense_sa_shift_accepts_a_configured_rate() -> None:
    for shift in (1, 2, STOCK_SA_SHIFT):
        assert (
            _validate_dense_sa_shift(
                "ctx", "k", shift, references=_DENSE_REFS, reference_names={"hg38"}
            )
            == shift
        )


def test_validate_dense_sa_shift_rejects_out_of_range() -> None:
    with pytest.raises(ValueError, match=r"\bk\b"):
        _validate_dense_sa_shift(
            "ctx", "k", STOCK_SA_SHIFT + 1, references=_DENSE_REFS, reference_names={"hg38"}
        )


def test_validate_dense_sa_shift_rejects_a_missing_dense_reference() -> None:
    """The core guard: a bounds-valid shift whose `<ref>-u<shift>` copy is not
    configured fails HERE (naming the missing reference), not as a bare KeyError
    at DAG build. `hg38` has u1/u2 configured, but `hg38-meth` has neither."""
    with pytest.raises(ValueError, match=r"hg38-meth-u1"):
        _validate_dense_sa_shift(
            "ctx", "k", 1, references=_DENSE_REFS, reference_names={"hg38", "hg38-meth"}
        )


def test_arena_dense_sa_shift_is_optional_and_defaults_to_stock() -> None:
    """Absent `dense_sa_shift` means stock stride-8 (feature off)."""
    assert _arena().dense_sa_shift == STOCK_SA_SHIFT


def test_arena_accepts_the_shipped_dense_sa_shift() -> None:
    """shift=1 is accepted because `hg38-u1` is a configured reference."""
    assert _arena(dense_sa_shift=1).dense_sa_shift == 1


@pytest.mark.parametrize("shift", [0, 4, -1, True, "1", 1.5])
def test_arena_rejects_a_bad_dense_sa_shift(shift: object) -> None:
    """Bounded to [1, 3] (and int, not bool/str/float): a typo must fail the
    config load, not select an unbuilt/coarser rate an hour into a paid run.
    `re-sa`'s own on-disk floor is 0 (stride-1) but the arena never densifies
    below stride-2, so 0 is rejected here too. (0/-1/bool/str/float trip
    `_as_positive_int`; 4 trips the explicit upper bound -- both name the key.)"""
    with pytest.raises(ValueError, match=r"dense_sa_shift"):
        _arena(dense_sa_shift=shift)


def test_shipped_config_loads_with_both_dense_sa_features_on() -> None:
    """The shipped config sets `arena.dense_sa_shift: 1` and
    `sweep_dense_sa_shift: 2`; both are validated against configured references
    at load, so a successful load proves every `<ref>-u<shift>` copy the two
    features ask for (hg38-u1 for the arena; hg38-u2 AND hg38-meth-u2 for the
    sweep's non-meth + meth samples) is declared."""
    shipped_sweep_shift = 2  # stride-4
    cfg = load_config(CONFIG_DIR)
    assert cfg.arena.dense_sa_shift == 1
    assert cfg.sweep_dense_sa_shift == shipped_sweep_shift
    # The sweep touches both reference families; both dense copies must exist.
    for ref in {s.reference for s in cfg.samples.values()}:
        assert f"{ref}-u{cfg.sweep_dense_sa_shift}" in cfg.references


@pytest.mark.parametrize("seconds", [True, "2", 0, -1.0, float("nan"), float("inf")])
def test_sweep_host_probe_seconds_rejects_a_bad_budget(seconds: object) -> None:
    """Same rigour as `thread_scaling.host_probe_seconds`, for the same reason:
    the value is pasted into `align_fg_labs`'s shell body, so a malformed one
    fails a sweep cell rather than the config load."""
    with pytest.raises(ValueError, match="sweep_host_probe_seconds"):
        _sweep_host_probe_seconds_from({"sweep_host_probe_seconds": seconds})


def test_sweep_host_probe_seconds_is_optional_and_defaults() -> None:
    """A diagnostic probe's duration is not a decision a config must make."""
    assert _sweep_host_probe_seconds_from({}) > 0


def test_shipped_config_sets_a_sweep_host_probe_budget() -> None:
    """Every sweep cell must actually probe; the default is a fallback, not a plan."""
    assert load_config(CONFIG_DIR).sweep_host_probe_seconds > 0


def test_parse_ladder_override_parses_and_sorts_rungs() -> None:
    steps = parse_ladder_override("64:3, 16:3,32:3")
    assert [(step.threads, step.reps) for step in steps] == [(16, 3), (32, 3), (64, 3)]


def test_parse_ladder_override_allows_omitting_the_one_thread_rung() -> None:
    """Skipping T(1) is the whole point of the override; the gate no-ops instead."""
    assert [step.threads for step in parse_ladder_override("16:3,64:3")] == [16, 64]


@pytest.mark.parametrize(
    "spec",
    [
        "16",  # missing `:reps`
        "16:",  # empty reps
        "sixteen:3",
        "16.9:3",  # would truncate
        "16:3:1",  # too many fields
        "0:3",  # zero threads
        "16:0",  # zero reps
        "-16:3",
        "",  # no rungs at all
        ",",
        "16:3,16:1",  # duplicate thread count
    ],
)
def test_parse_ladder_override_rejects_a_malformed_spec(spec: str) -> None:
    """These tokens are pasted into the rule's shell loop; reject them up front."""
    with pytest.raises(ValueError, match="ladder override"):
        parse_ladder_override(spec)


# ---------------------------------------------------------------------------
# `--compat=bwa-mem2` byte-identity arms (fg-labs/bwa-mem3#277).
# ---------------------------------------------------------------------------


def test_compat_samples_are_strict_against_their_own_upstream() -> None:
    """A compat arm SUBTRACTS the kind default rather than extending it --
    but only for the kind that scores it against the aligner it targets.

    This is the whole point of the arm. `vs_baseline` excludes MQ/HN because
    default-mode bwa-mem3 emits them and bwa-mem2 never does; `--compat=bwa-mem2`
    suppresses exactly those two, so leaving them excluded would let a build
    that stopped suppressing them still score 100%.

    The scoping matters as much as the strictness. `--compat=bwa-mem` RETAINS
    MQ:i (bwa emits it, from 0.7.18), so the same subtraction applied to its
    `vs_baseline` score would mark every mated record discordant against a
    bwa-mem2 baseline that has no MQ to compare -- a compat regression that
    never happened. Its strict comparison is `vs_bwa`.
    """
    cfg = load_config(CONFIG_DIR)
    assert cfg.ignore_tags("wgs-5M", "vs_baseline") == ["HN", "MQ"]

    kind_for_target = {target: kind for kind, target in COMPARE_KIND_UPSTREAM.items()}
    compat = [(n, s) for n, s in cfg.samples.items() if s.is_compat]
    assert compat, "expected at least one --compat sibling"
    for name, sample in compat:
        own_kind = kind_for_target[sample.compat_target]
        assert cfg.ignore_tags(name, own_kind) == [], (name, own_kind)

    # The trap the scoping exists to prevent, asserted on a real sample rather
    # than in the abstract: a bwa-mem arm graded against the bwa-mem2 baseline
    # must keep the MQ exclusion, because it retains MQ:i and that baseline has
    # none. Strictness there would report a regression that never happened.
    bwa_arms = [n for n, s in compat if s.compat_target == "bwa-mem"]
    assert bwa_arms, "expected at least one --compat=bwa-mem sibling"
    for name in bwa_arms:
        assert cfg.ignore_tags(name, "vs_baseline") == ["HN", "MQ"], name


def test_compat_strictness_is_scoped_to_vs_baseline() -> None:
    """Other kinds keep their normal policy on a compat sample.

    The subtraction is justified only by what `--compat` suppresses relative to
    bwa-mem2; it says nothing about a bwa-mem3-vs-bwa-mem3 comparison.
    """
    cfg = load_config(CONFIG_DIR)
    for kind in ("vs_golden", "vs_x86", "vs_default"):
        assert cfg.ignore_tags("wgs-5M-compat", kind) == cfg.ignore_tags("wgs-5M", kind)


def test_compat_target_is_parsed_and_off_is_not_compat() -> None:
    """`--compat=off` selects native output, so it must not be a compat sample.

    Upstream makes `off` pointer-identical to passing no flag; treating it as a
    compat arm would apply the strict policy to a default-mode alignment.
    """
    common = {"baseline_tool": "bwa-mem2-upstream", "reference": "hg38", "source": "s/"}
    assert Sample(name="x", fg_labs_flags=["--compat=bwa-mem2"], **common).is_compat
    assert Sample(name="x", fg_labs_flags=["--compat=mem2"], **common).compat_target == "mem2"
    assert not Sample(name="x", fg_labs_flags=["--compat=off"], **common).is_compat
    assert not Sample(name="x", fg_labs_flags=[], **common).is_compat


@pytest.mark.parametrize(
    ("flags", "needle"),
    [
        (["--compat=bwa-mem2", "--fast"], "--fast"),
        (["--compat=bwa-mem2", "--meth"], "bisulfite"),
    ],
)
def test_compat_rejects_combinations_the_aligner_rejects(flags: list, needle: str) -> None:
    """Fail at config load, not twenty minutes into a bless on a Batch worker.

    `bwa-mem3 mem` refuses both pairs at startup; a sample that encodes one
    would burn a worker slot to produce the same refusal.
    """
    reference = "hg38-meth" if "--meth" in flags else "hg38"
    baseline_tool = "bwameth" if "--meth" in flags else "bwa-mem2-upstream"
    with pytest.raises(ValueError, match=needle):
        Sample(
            name="bad-compat",
            baseline_tool=baseline_tool,
            reference=reference,
            source="s/",
            fg_labs_flags=flags,
        )


def test_every_compat_sibling_matches_its_base_on_baseline_inputs() -> None:
    """The baseline alias is only sound while sibling and base agree.

    `compare_vs_baseline` scores `<base>-compat` against `<base>`'s upstream BAM
    rather than realigning identical input. If the two disagreed on `source`,
    the arm would compare one dataset's reads against another dataset's BAM and
    report it as a compat regression.
    """
    cfg = load_config(CONFIG_DIR)
    compat = [n for n, s in cfg.samples.items() if s.is_compat]
    assert compat, "expected at least one --compat sibling"
    for name in compat:
        suffix = compat_sample_suffix(name)
        assert suffix is not None, name
        # The suffix is not just a naming convention -- it selects which
        # upstream the arm is graded against, so it must agree with the target
        # the sample actually asks bwa-mem3 for.
        assert cfg.samples[name].compat_target == COMPAT_SAMPLE_SUFFIXES[suffix], name
        base = cfg.samples[name[: -len(suffix)]]
        sibling = cfg.samples[name]
        for field_name in ("baseline_tool", "reference", "source", "layout", "mem_flags"):
            assert getattr(sibling, field_name) == getattr(base, field_name), (name, field_name)


def test_validate_compat_siblings_rejects_a_drifted_source() -> None:
    """The guard fires on the failure it exists to prevent."""
    common = {"baseline_tool": "bwa-mem2-upstream", "reference": "hg38"}
    samples = {
        "wgs": Sample(name="wgs", source="data/wgs/", **common),
        "wgs-compat": Sample(
            name="wgs-compat",
            source="data/SOMETHING-ELSE/",
            fg_labs_flags=["--compat=bwa-mem2"],
            **common,
        ),
    }
    with pytest.raises(ValueError, match="disagrees with its base"):
        _validate_compat_siblings(samples)


def test_validate_compat_siblings_rejects_a_missing_base() -> None:
    """A compat sample with no base has no baseline BAM to be scored against."""
    samples = {
        "orphan-compat": Sample(
            name="orphan-compat",
            baseline_tool="bwa-mem2-upstream",
            reference="hg38",
            source="data/x/",
            fg_labs_flags=["--compat=bwa-mem2"],
        )
    }
    with pytest.raises(ValueError, match="has no base sample"):
        _validate_compat_siblings(samples)


def test_compat_samples_are_excluded_from_the_regression_sweep() -> None:
    """`rule all` must stay byte-stable: `bench regression` diffs this run's
    `all` outputs against the golden's, so adding a sibling to SWEEP_SAMPLES
    would silently change what the gate compares."""
    cfg = load_config(CONFIG_DIR)
    sweep = [
        s
        for s in cfg.samples
        if not cfg.samples[s].truth and not s.endswith("-fast") and not cfg.samples[s].is_compat
    ]
    assert not [s for s in sweep if cfg.samples[s].is_compat]
    assert "wgs-5M" in sweep and "wgs-5M-compat" not in sweep


def test_compat_sample_suffix_matches_longest_first() -> None:
    """`-compat` is not a suffix of `-compat-bwa-mem`, but the resolver sorts by
    length anyway so a future key cannot be shadowed by a shorter one."""
    assert compat_sample_suffix("wgs-5M-compat-bwa-mem") == "-compat-bwa-mem"
    assert compat_sample_suffix("wgs-5M-compat") == "-compat"
    assert compat_sample_suffix("wgs-5M") is None
    assert set(COMPAT_SAMPLE_SUFFIXES.values()) == {"bwa-mem", "bwa-mem2"}


def test_validate_compat_siblings_rejects_a_suffix_target_mismatch() -> None:
    """The suffix selects which upstream grades the arm, so it must agree with
    the `--compat=` target the sample actually requests.

    Left unchecked, a `-compat` arm switched to `--compat=bwa-mem` would keep
    being scored against the bwa-mem2 baseline under the strict (empty) tag
    policy, and its retained MQ:i would read as a compat regression.
    """
    common = {"baseline_tool": "bwa-mem2-upstream", "reference": "hg38", "source": "data/wgs/"}
    samples = {
        "wgs": Sample(name="wgs", **common),
        # Named for bwa-mem2, but asks for bwa-mem.
        "wgs-compat": Sample(name="wgs-compat", fg_labs_flags=["--compat=bwa-mem"], **common),
    }
    with pytest.raises(ValueError, match="wrong aligner"):
        _validate_compat_siblings(samples)


def test_validate_compat_siblings_accepts_a_matching_bwa_mem_sibling() -> None:
    """The positive case, so the guard above is not passing for the wrong reason."""
    common = {"baseline_tool": "bwa-mem2-upstream", "reference": "hg38", "source": "data/wgs/"}
    samples = {
        "wgs": Sample(name="wgs", **common),
        "wgs-compat-bwa-mem": Sample(
            name="wgs-compat-bwa-mem", fg_labs_flags=["--compat=bwa-mem"], **common
        ),
    }
    _validate_compat_siblings(samples)


def test_pa_is_expected_only_on_alt_aware_samples() -> None:
    """`pa:f:` is emitted by bwa, bwa-mem2 and bwa-mem3 alike, but ONLY under
    ALT-aware alignment: `alt_sc` is set for a non-ALT region shadowed by an ALT
    one, and without a `.alt` sidecar no contig is ever marked ALT.

    So it must be allowlisted exactly where it can appear. Left off an ALT
    sample, compare-bams' tag guard fails the run BY NAME on a tag that is
    entirely expected. Added everywhere, an unexpected `pa` on a non-ALT cell —
    which would mean a sidecar leaked into a run that should not have one —
    stops being a finding.

    Derived from `alt_aware` rather than declared per sample, matching how
    `METH_EXTRA_TAGS` is applied: there are three ALT samples and several
    comparison kinds, so declaring it per cell is that many places for one fact
    to drift.
    """
    cfg = load_config(CONFIG_DIR)
    alt = [name for name, s in cfg.samples.items() if s.alt_aware]
    assert alt, "expected at least one alt_aware sample"
    for name in alt:
        for kind in ("vs_baseline", "vs_golden", "vs_x86"):
            assert "pa" in cfg.expect_tags(name, kind), f"{name}/{kind} must allow pa"
            assert "pa" not in cfg.ignore_tags(name, kind), (
                f"{name}/{kind} must not IGNORE pa — all three aligners emit it "
                f"off the same score/alt_sc, so a difference is a real finding"
            )
    non_alt = next(n for n, s in cfg.samples.items() if not s.alt_aware and not s.is_meth)
    assert "pa" not in cfg.expect_tags(non_alt, "vs_baseline"), (
        f"{non_alt} is not ALT-aware, so an observed pa should fail the guard"
    )


def test_portable_images_drops_every_variant_suffix() -> None:
    """The run-level escape hatch for a SHA that cannot build its archs' variants."""
    cfg = load_config(CONFIG_DIR)
    for name, arch in cfg.archs.items():
        uri = arch.image_uri(ecr_repo_uri=_TEST_ECR, fg_labs_sha=_TEST_SHA, portable=True)
        assert uri == f"{_TEST_ECR}:{_TEST_SHA}", name


def test_the_snakefile_threads_portable_images_into_every_worker_image() -> None:
    """`image_for_arch` is the one place every rule's image comes from."""
    snakefile = (CONFIG_DIR.parent / "workflow" / "Snakefile").read_text()
    assert 'config.get("portable_images", "false")' in snakefile
    assert "portable=PORTABLE_IMAGES," in snakefile


def test_every_batch_routed_rule_sets_its_arch_image() -> None:
    """Every rule routed to an arch's Batch queue must also pick that arch's image.

    The pinned executor reads a rule's image from `resources.aws_batch_container_image`
    and silently falls back to the profile's single default image when it is unset,
    so a rule missing it runs green on the wrong build -- which is how per-arch
    images went unused from #110 until this check existed. `container_image` is read
    by no pinned executor; it must not come back as a look-alike that does nothing.
    """
    queue = re.compile(r"^\s*batch_queue\s*=\s*lambda wc: \w+_queue_for\(wc\.arch\),\s*$")
    image = re.compile(
        r"^\s*aws_batch_container_image\s*=\s*lambda wc: image_for_arch\(wc\.arch\),\s*$"
    )
    dead_key = re.compile(r"^\s*container_image\s*=")
    rule_start = re.compile(r"^(?:rule|checkpoint)\s+(\w+)")
    rules_dir = CONFIG_DIR.parent / "workflow" / "rules"
    routed = 0
    for path in sorted(rules_dir.glob("*.smk")):
        blocks: dict[str, list[str]] = {}
        current = None
        for line in path.read_text().splitlines():
            m = rule_start.match(line)
            if m:
                current = m.group(1)
                blocks[current] = []
            elif current is not None:
                blocks[current].append(line)
            assert not dead_key.match(line), f"{path.name}: container_image is read by no executor"
        for rule, body in blocks.items():
            if any(queue.match(line) for line in body):
                routed += 1
                assert any(image.match(line) for line in body), f"{path.name}: rule {rule}"
    assert routed > 0, "no rule is routed to an arch queue; did the rules move?"


def test_local_and_image_executor_pins_agree() -> None:
    """pixi.toml and docker/Dockerfile must pin the same executor revision.

    The per-rule image resource the workflow sets is only honored by some
    revisions; a local environment on a different revision than the coordinator
    image dry-runs and tests a workflow the real run does not execute.
    """
    root = CONFIG_DIR.parent
    pin = re.compile(
        r"snakemake-executor-plugin-aws-batch\.git(?:@|\"[^\n]*rev = \")([0-9a-f]{40})"
    )
    pixi = pin.findall((root / "pixi.toml").read_text())
    docker = pin.findall((root / "docker" / "Dockerfile").read_text())
    assert len(pixi) == 1 and len(docker) == 1, (pixi, docker)
    assert pixi == docker


def test_image_variants_lists_what_a_build_must_publish() -> None:
    """Exactly the routed host-locked variants, each with its one platform."""
    assert load_config(CONFIG_DIR).image_variants() == [("neoverse-v2", "linux/arm64")]


@pytest.mark.parametrize(
    ("variant", "expected"),
    [("", None), ("neoverse-v2", "linux/arm64"), ("avx512bw", "linux/amd64")],
)
def test_variant_platform(variant: str, expected: str | None) -> None:
    assert variant_platform(variant) == expected


def test_arena_schedule_knobs_default_when_omitted() -> None:
    arena = _arena()
    assert arena.context_reps == 2  # noqa: PLR2004
    assert arena.prewarm_passes == 2  # noqa: PLR2004
    assert arena.balloon_mb == 40000  # noqa: PLR2004
    assert arena.sam_writer_control is False


def test_shipped_arena_balloon_fits_under_the_job_memory_limit() -> None:
    """The balloon is pasted into `dd bs=<N>M`; above align_arena's 56000 MB
    cgroup limit it would get the job OOM-killed at the first block boundary."""
    arena_smk = (CONFIG_DIR.parent / "workflow" / "rules" / "arena.smk").read_text()
    match = re.search(r"^ARENA_MEM_MB = (\d+)$", arena_smk, re.MULTILINE)
    assert match, "arena.smk must declare ARENA_MEM_MB"
    assert load_config(CONFIG_DIR).arena.balloon_mb < int(match.group(1))


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("context_reps", 0),
        ("context_reps", 1.5),
        ("prewarm_passes", 0),
        ("prewarm_passes", True),
        ("balloon_mb", -1),
        ("balloon_mb", "40000"),
        ("balloon_mb", False),
        ("sam_writer_control", "yes"),
    ],
)
def test_arena_rejects_malformed_schedule_knobs(key: str, value: object) -> None:
    with pytest.raises(ValueError, match=key):
        _arena(**{key: value})


def test_arena_accepts_a_disabled_balloon() -> None:
    assert _arena(balloon_mb=0).balloon_mb == 0


def test_meth_comparisons_allow_yq_and_vs_bwameth_ignores_it() -> None:
    """`YQ:i` is bwa-mem3's conversion-blind meth MAPQ tag (fg-labs/bwa-mem3#817,
    the EM-seq default from v0.19.0), written only on records the cap lowered.

    It may appear on every meth comparison and is ignored only against bwameth,
    which has no such tag. That ignore entry is excused from the dead-entry audit,
    because a pre-#817 build, or a run where nothing was capped, emits no YQ at
    all. It is written only under `--meth`, so a non-meth sample must still fail
    on it.
    """
    cfg = load_config(CONFIG_DIR)
    meth = "smoke-meth-trim"
    for kind in ("vs_baseline", "vs_golden", "vs_x86", "vs_default"):
        assert "YQ" in cfg.expect_tags(meth, kind), kind
        in_ignore = "YQ" in cfg.ignore_tags(meth, kind)
        assert in_ignore == (kind == "vs_baseline"), kind
        assert ("YQ" in cfg.absent_ok_tags(meth, kind)) == in_ignore, kind
    for kind in COMPARE_KINDS:
        assert "YQ" not in cfg.expect_tags("wgs-5M", kind), kind
        assert "YQ" not in cfg.ignore_tags("wgs-5M", kind), kind


# --- arena_anchor ------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"sample": "nope"}, "is not a configured sample"),
        ({"sample": "meth-twist-emseq-trim-5M"}, "must be paired-end DNA"),
        ({"sample": "wgs-5M-fast"}, "no fg_labs_flags"),
        ({"anchor": 190}, "anchor must be a release label"),
        ({"sentinels": "v180"}, "sentinels must be a list"),
        ({"backfill_rounds": 0}, "backfill_rounds"),
        ({"target_minutes": 151}, "target_minutes <= max_minutes < stop_minutes"),
        ({"max_minutes": 200}, "target_minutes <= max_minutes < stop_minutes"),
        ({"rounds": 3}, r"unknown \['rounds'\]"),
    ],
)
def test_arena_anchor_rejects_bad_settings(change: dict[str, object], message: str) -> None:
    config = load_config(REPO_ROOT / "config")
    raw = yaml.safe_load((REPO_ROOT / "config" / "defaults.yaml").read_text())["arena_anchor"]
    with pytest.raises(ValueError, match=message):
        _arena_anchor_from({**raw, **change}, samples=config.samples, arena=config.arena)


def test_arena_anchor_rejects_a_missing_key_and_another_reference() -> None:
    config = load_config(REPO_ROOT / "config")
    raw = yaml.safe_load((REPO_ROOT / "config" / "defaults.yaml").read_text())["arena_anchor"]
    partial = {key: value for key, value in raw.items() if key != "anchor"}
    with pytest.raises(ValueError, match=r"missing \['anchor'\]"):
        _arena_anchor_from(partial, samples=config.samples, arena=config.arena)
    other = dataclasses.replace(config.samples[raw["sample"]], reference="other")
    with pytest.raises(ValueError, match="same reference"):
        _arena_anchor_from(
            raw, samples={**config.samples, raw["sample"]: other}, arena=config.arena
        )


def test_arena_anchor_stops_early_enough_to_finish_before_the_batch_timeout() -> None:
    """Batch kills a job at `aws-batch-task-timeout`, whatever the rule declares. After its
    last round a job still closes with an anchor run, compares alignments and uploads."""
    profile = (REPO_ROOT / "workflow" / "profiles" / "aws-batch.config.yaml.template").read_text()
    timeout = int(re.findall(r"^aws-batch-task-timeout: (\d+)$", profile, re.MULTILINE)[0])
    spare_minutes = 2 * IDENTITY_TIMEOUT_SECONDS / 60 + 15
    stop = load_config(REPO_ROOT / "config").arena_anchor.stop_minutes
    assert stop + spare_minutes <= timeout / 60
