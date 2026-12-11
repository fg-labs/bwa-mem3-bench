"""Tests for stamping a comparison report with the reference it was made against."""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from bwa_mem3_bench.compare_provenance import REFERENCE_SHA_KEY, stamp_reference_sha

_COMPARE_SMK = Path(__file__).resolve().parents[1] / "workflow" / "rules" / "compare.smk"


def test_stamp_adds_the_reference_and_keeps_every_metric(tmp_path: Path) -> None:
    """The stamped report is the comparator's report plus the reference SHA."""
    report = {"total_reads": 10, "concordant": 9, "concordance_pct": 90.0, "by_class": {}}
    src = tmp_path / "unstamped.json"
    src.write_text(json.dumps(report))
    dest = tmp_path / "vs-golden.json"

    stamp_reference_sha(src=src, dest=dest, reference_sha="abc123")

    assert json.loads(dest.read_text()) == {**report, REFERENCE_SHA_KEY: "abc123"}
    assert not src.exists()


def _rule_body(text: str, rule: str) -> str:
    start = text.index(f"rule {rule}:")
    nxt = text.find("\nrule ", start + 1)
    return text[start : nxt if nxt != -1 else len(text)]


def test_compare_vs_golden_stamps_its_report_with_the_golden_sha() -> None:
    """The vs-golden rule stamps the pinned golden into the very file compare-bams wrote.

    Without this a reused report from an earlier golden is indistinguishable from
    one made against the golden a later gate run asks for.
    """
    body = _rule_body(_COMPARE_SMK.read_text(), "compare_vs_golden")
    assert "golden_ref_sha = GOLDEN_REF_SHA," in body
    assert re.search(r"compare-bams .*--out \{output\.json\}\.unstamped ", body)
    assert re.search(
        r"python3 -m bwa_mem3_bench\.compare_provenance --src \{output\.json\}\.unstamped"
        r"[\s\\]*--dest \{output\.json\} --reference-sha \{params\.golden_ref_sha\}",
        body,
    )


def test_the_module_runs_with_the_flags_the_rule_passes(tmp_path: Path) -> None:
    """`python -m bwa_mem3_bench.compare_provenance` accepts the rule's flag names."""
    src = tmp_path / "vs-golden.json.unstamped"
    src.write_text(json.dumps({"concordance_pct": 99.0}))
    dest = tmp_path / "vs-golden.json"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "bwa_mem3_bench.compare_provenance",
            "--src",
            str(src),
            "--dest",
            str(dest),
            "--reference-sha",
            "abc123",
        ],
        check=True,
    )
    assert json.loads(dest.read_text())[REFERENCE_SHA_KEY] == "abc123"


def test_stamp_refuses_to_write_over_its_own_source(tmp_path: Path) -> None:
    """Stamping a file onto itself would delete it after writing; refuse instead."""
    path = tmp_path / "vs-golden.json"
    path.write_text(json.dumps({"concordance_pct": 99.0}))
    with pytest.raises(ValueError, match="must differ"):
        stamp_reference_sha(src=path, dest=path, reference_sha="abc123")
    assert json.loads(path.read_text()) == {"concordance_pct": 99.0}


def test_stamp_accepts_a_source_named_like_a_temporary_sibling_of_dest(tmp_path: Path) -> None:
    """A ``<dest>.tmp`` source must not be mistaken for the temporary file the stamp writes."""
    src = tmp_path / "vs-golden.json.tmp"
    src.write_text(json.dumps({"concordance_pct": 99.0}))
    dest = tmp_path / "vs-golden.json"
    stamp_reference_sha(src=src, dest=dest, reference_sha="abc123")
    assert json.loads(dest.read_text()) == {"concordance_pct": 99.0, "reference_sha": "abc123"}
    assert sorted(path.name for path in tmp_path.iterdir()) == ["vs-golden.json"]


def test_stamp_refuses_an_empty_reference(tmp_path: Path) -> None:
    """An empty SHA would record provenance that matches nothing; refuse it and write nothing."""
    src = tmp_path / "unstamped.json"
    src.write_text(json.dumps({"concordance_pct": 99.0}))
    dest = tmp_path / "vs-golden.json"
    with pytest.raises(ValueError, match="reference_sha must be non-empty"):
        stamp_reference_sha(src=src, dest=dest, reference_sha="")
    assert not dest.exists()
    assert src.exists()


def test_stamp_refuses_a_report_that_is_not_an_object(tmp_path: Path) -> None:
    """A report that is not a JSON object has nowhere to hold the stamp; refuse it."""
    src = tmp_path / "unstamped.json"
    src.write_text(json.dumps([1, 2]))
    dest = tmp_path / "vs-golden.json"
    with pytest.raises(ValueError, match="does not hold a JSON object"):
        stamp_reference_sha(src=src, dest=dest, reference_sha="abc123")
    assert not dest.exists()
