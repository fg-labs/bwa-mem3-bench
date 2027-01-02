"""Stand-ins for the external tools an anchored arena job runs."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

ALIGNER = r"""#!/bin/bash
# Stand-in for every aligner: logs its arguments, then prints one line of "alignments".
name=$(basename "$0")
if [ "$1" = version ]; then echo "$name 1.0"; exit 0; fi
if [ $# -eq 0 ]; then printf '\nProgram: %s\nVersion: 0.7\n' "$name" >&2; exit 1; fi
echo "$name $* lockstep=${BWA3_SMEM_LOCKSTEP_N:-unset}" >> "$CALLS"
if [ "$name" = "${FAIL_BINARY:-}" ]; then echo "boom" >&2; exit 3; fi
printf '\tIndex read time avg: 0.50, (0.50, 0.50)\n' >&2
printf '\tPROCESS() (Total compute time + (read + SAM) IO time) : 12.34\n' >&2
echo "${RECORDS:-alignment}"
"""
TOOLS = {
    "samtools": """#!/bin/bash
# `view -c` counts lines; `view -u` copies stdin.
case " $* " in *" -c "*) echo "samtools $*" >> "$CALLS"; wc -l < "${@: -1}" ;; *) cat ;; esac
""",
    "tricorder": """#!/bin/bash
out=""
while [ "$1" != -- ]; do [ "$1" = --out ] && out=$2; shift; done
shift
"$@"
rc=$?
printf 's\\tcpu_time\\tmax_rss\\tio_in\\tpage_cache_start\\n1.5\\t20.0\\t-\\t0.25\\t7\\n' > "$out"
exit $rc
""",
    "emit-host-probe": """#!/bin/bash
echo "{\\"phase\\": \\"$1\\"}"
""",
    "dd": """#!/bin/bash
echo "dd $*" >> "$CALLS"
""",
    "cat": """#!/bin/bash
[ $# -gt 0 ] && echo "cat $*" >> "$CALLS"
exec /bin/cat "$@"
""",
    "fgumi": """#!/bin/bash
if cmp -s "$3" "$4"; then echo "RESULT: IDENTICAL"; else echo "RESULT: DIFFERENT"; exit 1; fi
""",
    "aws": """#!/bin/bash
[ -n "${AWS_FAILS:-}" ] && exit 1
target="$PARTIAL_ROOT/${5#s3://}"
mkdir -p "$(dirname "$target")"
cp "$4" "$target"
""",
}
ALIGNERS = ("bwa", "minibwa", "bwa-mem2.fg-labs", "bwa-mem3.v120", "bwa-mem3.v180", "bwa-mem3.v190")


def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put the stand-ins first on PATH; the file they log their calls to."""
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, text in (TOOLS | dict.fromkeys(ALIGNERS, ALIGNER)).items():
        (tools / name).write_text(text)
        (tools / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CALLS", str(tmp_path / "calls.txt"))
    monkeypatch.setenv("PARTIAL_ROOT", str(tmp_path / "s3"))
    monkeypatch.setenv("AWS_BATCH_JOB_ID", "job-1")
    monkeypatch.setenv("AWS_BATCH_JOB_ATTEMPT", "2")
    monkeypatch.setenv("BWA3_SMEM_LOCKSTEP_N", "7")
    return tmp_path / "calls.txt"
