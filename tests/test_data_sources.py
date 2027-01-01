"""Unit tests for the data_sources staging map."""

import pytest

from bwa_mem3_bench import data_sources
from bwa_mem3_bench.data_sources import DataSource, sample_sources


def test_hic_entry_is_paired_with_two_sources() -> None:
    src = sample_sources("test-bucket")["hic-1M"]
    assert src.source_r2 is not None
    assert src.source_bam is None
    assert src.dest_prefix == "data/hic/hg002-1M/"
    assert src.source_r1.name == "HG002.HiC-1M_1.fq.gz"
    assert src.source_r2.name == "HG002.HiC-1M_2.fq.gz"


def test_sbx_entry_is_single_end_from_bam() -> None:
    src = sample_sources("test-bucket")["sbx-1M"]
    assert src.source_r2 is None
    assert src.source_bam is not None
    assert src.source_bam.name == "HG002.bam"
    assert src.subsample_frac == 0.001166  # noqa: PLR2004
    assert src.dest_prefix == "data/sbx/hg002-1M/"


def test_datasource_allows_single_end_without_r2() -> None:
    ds = DataSource(
        sample="x",
        source_r1=data_sources.STAGE_ROOT / "x.fq.gz",
        dest_prefix="data/x/",
        source_bam=data_sources.SBX_ROOT / "x.bam",
        subsample_frac=0.001,
    )
    assert ds.source_r2 is None


@pytest.mark.parametrize("size", ["10M", "20M", "40M"])
def test_nested_wgs_subsets_mirror_wgs_5m(size: str) -> None:
    """Pre-staged paired FASTQs under STAGE_ROOT, uploaded as-is like wgs-5M."""
    src = sample_sources("test-bucket")[f"wgs-{size}"]
    assert src.dest_prefix == f"data/wgs/1kg-HG00096/downsampled-{size}/"
    assert src.source_r1 == data_sources.STAGE_ROOT / f"wgs-{size}_1.fastq.gz"
    assert src.source_r2 == data_sources.STAGE_ROOT / f"wgs-{size}_2.fastq.gz"
    assert src.downsample_every_nth is None
    assert src.source_bam is None
    assert src.opt_in is True


def test_only_the_nested_wgs_subsets_are_opt_in_uploads() -> None:
    opt_in = {name for name, src in sample_sources("test-bucket").items() if src.opt_in}
    assert opt_in == {"wgs-10M", "wgs-20M", "wgs-40M"}
