"""Stamp a compare-bams report with the SHA of the reference it was compared against.

compare-bams knows only the two BAM paths it read, so its report cannot say which
golden release the query was compared against. Once a `vs-golden.json` exists the
workflow reuses it, so a later run pinned to a different golden would otherwise
accept a comparison against the earlier one. The workflow runs this module on the
comparator's report to record the golden SHA, which ingest stores as
`comparisons.reference_sha` and Gate #2 checks.

Usage (from a workflow rule)::

    python3 -m bwa_mem3_bench.compare_provenance \\
        --src <unstamped.json> --dest <report.json> --reference-sha <sha>
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import defopt

from bwa_mem3_bench.storage import REFERENCE_SHA_KEY

__all__ = ["REFERENCE_SHA_KEY", "stamp_reference_sha"]


def stamp_reference_sha(*, src: Path, dest: Path, reference_sha: str) -> None:
    """Write ``src``'s report to ``dest`` with ``reference_sha`` added, then remove ``src``.

    The report is written to a uniquely named temporary sibling of ``dest`` and
    renamed into place, so ``dest`` never exists without the stamp.

    :param src: the comparator's JSON report.
    :param dest: where to write the stamped report.
    :param reference_sha: SHA of the reference the query was compared against.
    :raises ValueError: if ``reference_sha`` is empty, ``src`` and ``dest`` are the same
        file, or the report is not a JSON object.
    """
    if not reference_sha:
        raise ValueError("reference_sha must be non-empty")
    if src.resolve() == dest.resolve():
        raise ValueError(f"src and dest must differ, both are {src}")
    report = json.loads(src.read_text())
    if not isinstance(report, dict):
        raise ValueError(f"{src} does not hold a JSON object")
    report[REFERENCE_SHA_KEY] = reference_sha
    # A uniquely named sibling, so it can never be ``src`` (e.g. ``<dest>.tmp``).
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w") as out:
            out.write(json.dumps(report, indent=2) + "\n")
        tmp.replace(dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    src.unlink()


if __name__ == "__main__":
    defopt.run(stamp_reference_sha)
