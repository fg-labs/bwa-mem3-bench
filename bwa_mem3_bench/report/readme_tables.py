"""Regenerate the performance tables in fg-labs/bwa-mem3's README from a bless's arena.

After every bless, bwa-mem3's README gets a `docs(readme): update performance tables
for vX.Y.Z` PR (see docs/RELEASE.md). This module writes five blocks of that README, each
between ``<!-- FG-PERF-<NAME>:start -->`` and ``:end`` comment lines:

- ``CLAIM`` -- one sentence in the introduction, with the rounded speedups.
- ``HEADLINE`` -- the same claim, its conditions, and the current release's table against
  `bwa`, upstream `bwa-mem2` and `minibwa`.
- ``TREND`` -- one sentence on how the wall time changed over the dense-index releases.
- ``HISTORY-M8A`` / ``HISTORY-M8G`` -- each arena host's release-history table, newest
  release first and the other aligners last.

Everything outside the blocks is hand-written and names no current release. Every cell is a
ratio of median walls from ONE arena run, so a new bless replaces every cell, not just the
new release's row: the arena re-measures every release.

The cells:

- ``wall time (s)`` -- the arm's median wall, ``stock / --fast`` for releases with ``--fast``.
- ``vs bwa`` / ``vs bwa-mem2`` / ``vs minibwa`` -- the comparator's median wall over the
  row's, so ``>1`` means the row is faster than the comparator.
- ``vs previous release`` -- the previous release's median wall over the row's (`prev / this`). The
  chain skips non-release ladder arms (the interim ``394f8f8`` build); a release without a
  ``--fast`` arm leaves the fast chain on the last release that had one. v0.2.1's stock
  predecessor is upstream bwa-mem2 (bwa-mem3's ancestor). A dagger marks the first
  dense-index release, whose ratio also includes the change of index.

This is deliberately NOT `bench release-speedup`'s table (`build_release_speedup_table`):
that one keeps the interim build in its chain and computes ratios from unrounded medians.
Here every ratio is computed from the walls as printed (rounded to 2 decimals), so a
reader can recompute any cell from the table itself, and the published READMEs are
reproduced exactly. Both are ratios of medians, not `bench arena`'s paired estimate.

Release stars use the arena's `DenseSaPolicy`, checked against each arm's recorded
index family (``block``). Blocks distinguish dense from stock, not stride 2 from
stride 4: callers must independently verify the run's numeric stride and explicitly
declare it. The current checkout's stride is never assumed to describe a past run.

Every check runs before anything is written: a host whose arena is missing, narrowed
(a release the README already lists, a ``--fast`` wall it shows, or a comparator has
no measurement), has an arm missing rounds or a block that ran other than the
configured round count, has a declared stride other than 2, or a README whose markers,
history tables or stated round counts have drifted raises ``ValueError``. So does a
generated sentence the numbers do not support: a rounded speedup under 2x, a ``--fast`` no
faster than the default mode, or a trend that is not a speedup.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from bwa_mem3_bench.arena_arms import DenseSaPolicy, index_family
from bwa_mem3_bench.arena_ladder import arena_releases
from bwa_mem3_bench.report.arena import (
    EM_DASH,
    arena_rows,
    fast_sibling_label,
    format_seconds,
    format_speedup,
    format_vs_prev,
    mode_chain,
)
from bwa_mem3_bench.report.results import ARENA_COMPARATORS, ARENA_DENSE_AFTER
from bwa_mem3_bench.report.results_data import RELEASE_LABEL, release_label_to_version
from bwa_mem3_bench.workflow_config import STOCK_SA_SHIFT

# Each arena host's row label in the headline table, in README order. x86 comes first
# because it is the only host with an upstream bwa-mem2 number.
README_HOSTS: tuple[tuple[str, str], ...] = (
    ("m8a", "x86: AMD (m8a, AVX-512)"),
    ("m8g", "Arm: Graviton4 (m8g, NEON)"),
)
# Comparators each host must have measured. Upstream bwa-mem2 has no NEON build, so the
# README shows em-dashes for it on m8g; anywhere else a missing comparator is a failure.
REQUIRED_COMPARATORS: dict[str, tuple[str, ...]] = {
    "m8g": ("bwa", "minibwa"),
    "m8a": ("bwa", "bwa-mem2-upstream", "minibwa"),
}
# The only index the README's prose and stars describe.
README_SA_STRIDE = 2
_CANDIDATE_LABEL = "fg-labs-default"
_CANDIDATE_BINARY = "bwa-mem2.fg-labs"
_VERSION = re.compile(r"^v\d+\.\d+\.\d+$")
_ROW_NAME = re.compile(r"(?:\*\*)?(v\d+\.\d+\.\d+)(?:\*\*)?(?:\\\*)?")
# The table names the comparators in `ARENA_COMPARATORS` order, the order cells are written.
_VS_COLUMNS = " | ".join(f"vs `{name}`" for _, name in ARENA_COMPARATORS)
_HEADLINE_HEADER = f"| host | wall time (s) | {_VS_COLUMNS} |"
_HOST_HEADER = f"| release | wall time (s) | {_VS_COLUMNS} | vs previous release |"
_COMPARATOR_ROWS = frozenset(f"`{name}`" for _, name in ARENA_COMPARATORS)
# What the arena ran, as the README states it. The pins match docker/build-arg-defaults.env.
BWA_PIN = "0.7.19"
BWA_MEM2_PIN = "v2.2.1"
_MODES_ANCHOR = "#three-ways-to-run-it--plain---compat---fast"
_COLLECT_HINT = "run `cli collect --fg-labs-sha {sha}` for the full bless arena first"


@dataclass(frozen=True)
class ReleaseRow:
    """One bwa-mem3 release's arena walls on one host."""

    version: str
    stock_wall: float
    fast_wall: float | None
    dense: bool


@dataclass(frozen=True)
class HostWalls:
    """Every median wall the README needs for one arena host."""

    comparators: dict[str, float | None]
    releases: list[ReleaseRow]
    # Measured rounds the candidate's block and every other block ran (checked against
    # the config); the README's "median of N rounds for rows marked `*` and of M rounds".
    headline_rounds: int
    context_rounds: int


def _dense_policy(arena_sa_stride: int) -> DenseSaPolicy:
    if arena_sa_stride != README_SA_STRIDE:
        # The README's prose and stars describe the stride-2 index; for any other
        # stride that prose is false, and rewriting it is a judgment call, not a template.
        raise ValueError(
            f"arena SA stride {arena_sa_stride} is not the stride-{README_SA_STRIDE} index "
            "the README describes, so update the README by hand"
        )
    return DenseSaPolicy(
        release_labels=tuple(label for label, _ in arena_releases()),
        min_label=ARENA_DENSE_AFTER,
        dense_shift=README_SA_STRIDE.bit_length() - 1,
        stock_shift=STOCK_SA_SHIFT,
    )


def _check_recorded_index(group: pd.DataFrame, arch: str, label: str, dense: bool) -> None:
    """Check the exact recorded index family; numeric stride is declared by the caller."""
    blocks = set(group.loc[group["label"] == label, "block"].dropna())
    binary = label if label in {"bwa", "minibwa"} else "bwa-mem2"
    expected = index_family(binary, dense=dense)
    if blocks != {expected}:
        raise ValueError(
            f"{arch}: arena arm {label!r} records index family {sorted(blocks)}, "
            f"expected {expected!r}; the arena's index config differs from this one"
        )


def _check_index_blocks(group: pd.DataFrame, arch: str, hint: str) -> None:
    """Refuse measured rows whose index family was never recorded."""
    if (group["wall_seconds"].notna() & group["block"].isna()).any():
        raise ValueError(f"{arch}: arena rows with a wall but no index block; {hint}")


def _check_round_inventory(
    group: pd.DataFrame, arch: str, hint: str, *, headline_rounds: int, context_rounds: int
) -> None:
    """Refuse an arm or block whose medians would not come from the configured rounds.

    Every arm of a block runs once per round, so each arm has the block's full round
    count, and that count is `headline_rounds` for the candidate's block and
    `context_rounds` for every other (``arena.reps`` / ``arena.context_reps``), the
    numbers the README states. An arm SKIPPED in every round (a release that predates
    ``--fast``) is no measurement at all, which the per-arm checks handle; one with a
    wall in only some rounds would silently publish a median over fewer rounds.
    """
    has_wall = group["wall_seconds"].notna().groupby(group["label"])
    partial = sorted(label for label, walls in has_wall if walls.any() and not walls.all())
    if partial:
        raise ValueError(f"{arch}: arena arm(s) {partial} have rounds without a wall; {hint}")
    counts = group.groupby(["block", "label"]).size()
    short = sorted(
        label
        for block, by_label in counts.groupby(level="block")
        for (_, label), n in by_label.items()
        if n < by_label.max()
    )
    if short:
        raise ValueError(f"{arch}: arena arm(s) {short} ran fewer rounds than their block; {hint}")
    for block, by_label in counts.groupby(level="block"):
        labels = {label for _, label in by_label.index}
        expected = headline_rounds if _CANDIDATE_LABEL in labels else context_rounds
        block_rows = group[group["block"] == block]
        for label, arm in block_rows.groupby("label"):
            if set(arm["rep"]) != set(range(1, expected + 1)) and len(arm) == expected:
                raise ValueError(f"{arch}: arena arm {label!r} has unexpected round identities")
        if int(by_label.max()) != expected:
            raise ValueError(
                f"{arch}: arena block {block!r} ran {int(by_label.max())} measured rounds, but "
                f"the config says {expected} (arena.reps / arena.context_reps); the README "
                "would misstate the round count"
            )


def _check_comparators(
    group: pd.DataFrame, arch: str, comparators: dict[str, float | None]
) -> None:
    """Check the index family of every measured comparator."""
    for label, value in comparators.items():
        if value is not None:
            _check_recorded_index(group, arch, label, False)


def collect_host_walls(  # noqa: PLR0913 -- keyword-only, mirrors the CLI's inputs
    *,
    db_path: Path,
    fg_labs_sha: str,
    version: str,
    arena_sa_stride: int,
    headline_rounds: int,
    context_rounds: int,
) -> dict[str, HostWalls]:
    """Median walls per README host from `fg_labs_sha`'s arena, candidate named `version`.

    Each median is rounded to the 2 decimals the README prints. Raises ``ValueError``
    when a host has no arena rows, an arm with a wall in only some rounds or fewer
    rounds than its block, no candidate stock or ``--fast`` wall, a missing
    required comparator, a release arm that ran without a wall, or a release arm whose
    recorded index family is not the one a stride-2 arena uses.

    :param arena_sa_stride: the suffix-array stride the arena's dense arms used; only 2,
        the stride the README describes, is accepted.
    :param headline_rounds: measured rounds the candidate's block must have run.
    :param context_rounds: measured rounds every other block must have run.
    """
    policy = _dense_policy(arena_sa_stride)
    hint = _COLLECT_HINT.format(sha=fg_labs_sha)
    raw = arena_rows(db_path, fg_labs_sha)
    hosts: dict[str, HostWalls] = {}
    for arch, _ in README_HOSTS:
        group = raw[raw["arch"] == arch]
        if group.empty:
            raise ValueError(f"no arena rows for {arch} at {fg_labs_sha}; {hint}")
        _check_index_blocks(group, arch, hint)
        medians = (
            group.dropna(subset=["wall_seconds"])
            .groupby(["label", "mode"])["wall_seconds"]
            .median()
            .round(2)
            .to_dict()
        )

        def wall(label: str, mode: str, medians: dict[object, float] = medians) -> float | None:
            value = medians.get((label, mode))
            return None if value is None else float(value)

        releases: list[ReleaseRow] = []
        for label in mode_chain(group, "default"):
            if label == _CANDIDATE_LABEL:
                name, binary = version, _CANDIDATE_BINARY
            elif RELEASE_LABEL.match(label):
                name, binary = release_label_to_version(label), f"bwa-mem3.{label}"
            else:
                continue  # an interim ladder build, not a release
            if name == version and label != _CANDIDATE_LABEL:
                raise ValueError(
                    f"--version {version} is already on the arena ladder as {label!r}; "
                    "pass the version the candidate shipped as"
                )
            stock = wall(label, "default")
            if stock is None:
                raise ValueError(f"{arch}: release arm {label!r} has no wall (SKIPPED?); {hint}")
            fast_label = fast_sibling_label(label)
            fast = wall(fast_label, "fast")
            if label == _CANDIDATE_LABEL and fast is None:
                raise ValueError(f"{arch}: candidate has no --fast wall; {hint}")
            dense = policy.uses_dense_sa(label, binary)
            for arm in (label, fast_label) if fast is not None else (label,):
                _check_recorded_index(group, arch, arm, dense)
            releases.append(ReleaseRow(name, stock, fast, dense))
        if not releases or releases[-1].version != version:
            raise ValueError(f"{arch}: no candidate ({_CANDIDATE_LABEL}) arena row; {hint}")
        # After the per-release checks, whose errors name the more specific cause.
        _check_round_inventory(
            group, arch, hint, headline_rounds=headline_rounds, context_rounds=context_rounds
        )
        comparators = {label: wall(label, "default") for label, _ in ARENA_COMPARATORS}
        _check_comparators(group, arch, comparators)
        missing = [c for c in REQUIRED_COMPARATORS[arch] if comparators[c] is None]
        if missing:
            raise ValueError(f"{arch}: comparator arm(s) {missing} have no wall; {hint}")
        hosts[arch] = HostWalls(
            comparators=comparators,
            releases=releases,
            headline_rounds=headline_rounds,
            context_rounds=context_rounds,
        )
    return hosts


def _pair(values: list[float | None], fmt: Callable[[float | None], str]) -> str:
    present = [fmt(v) for v in values if v is not None]
    return " / ".join(present) if present else EM_DASH


def _ratio(num: float | None, den: float | None) -> float | None:
    return None if num is None or den is None else num / den


def _table_separator(header: str) -> str:
    """The separator under `header`: a left-aligned name column, then right-aligned numbers."""
    return "|---|" + "---:|" * (header.count("|") - 2)


def render_host_table(host: HostWalls) -> list[str]:
    """The README release-history table for one host: newest release first, comparators last."""
    comps = [host.comparators[label] for label, _ in ARENA_COMPARATORS]
    first_dense = next((row.version for row in host.releases if row.dense), None)
    rows: list[str] = []
    prev_stock = host.comparators["bwa-mem2-upstream"]
    prev_fast: float | None = None
    for index, row in enumerate(host.releases):
        walls = [row.stock_wall, row.fast_wall]
        fast_prev = _ratio(prev_fast, row.fast_wall)
        cells = [
            _pair(walls, format_seconds),
            *(_pair([_ratio(comp, w) for w in walls], format_speedup) for comp in comps),
            _pair([_ratio(prev_stock, row.stock_wall), fast_prev], format_vs_prev),
        ]
        star = "\\*" if row.dense else ""
        if index == len(host.releases) - 1:
            name = f"**{row.version}**{star}"
            cells = [f"**{cell}**" for cell in cells]
        else:
            name = f"{row.version}{star}"
        if row.version == first_dense:
            cells[-1] += " †"
        rows.append(f"| {name} | {' | '.join(cells)} |")
        prev_stock = row.stock_wall
        if row.fast_wall is not None:
            prev_fast = row.fast_wall
    lines = [_HOST_HEADER, _table_separator(_HOST_HEADER), *reversed(rows)]
    for (_, name), own in zip(ARENA_COMPARATORS, comps, strict=True):
        ratios = [_pair([_ratio(comp, own)], format_speedup) for comp in comps]
        if own is None:
            ratios = [EM_DASH] * len(comps)
        lines.append(f"| `{name}` | {format_seconds(own)} | {' | '.join(ratios)} | {EM_DASH} |")
    return lines


def _render_headline_row(label: str, host: HostWalls) -> str:
    """The README headline-table row for one host: the candidate vs each comparator."""
    current = host.releases[-1]
    walls = [current.stock_wall, current.fast_wall]
    vs = [
        _pair([_ratio(host.comparators[comp], w) for w in walls], format_speedup)
        for comp, _ in ARENA_COMPARATORS
    ]
    return f"| {label} | {_pair(walls, format_seconds)} | {' | '.join(vs)} |"


def _rounded_speedup(hosts: dict[str, HostWalls], arch: str, comparator: str) -> str:
    """The candidate's default-mode speedup over `comparator` as a whole number, e.g. ``15x``."""
    host = hosts[arch]
    ratio = _ratio(host.comparators[comparator], host.releases[-1].stock_wall)
    # Below 2x a whole number hides too much ("1x faster"), so the sentence needs rewriting.
    if ratio is None or ratio < 2:  # noqa: PLR2004
        raise ValueError(
            f"{arch}: speedup over {comparator} is {format_speedup(ratio)}, which the README's "
            "rounded claim cannot state; change the wording in `_claim` (report/readme_tables.py)"
        )
    return f"{math.floor(ratio + 0.5)}x"  # `round` would take 14.5 down to 14


def _claim(hosts: dict[str, HostWalls]) -> str:
    """The rounded speedups, shared by the introduction and the Performance section."""
    return (
        f"about {_rounded_speedup(hosts, 'm8a', 'bwa')} faster than `bwa` and "
        f"{_rounded_speedup(hosts, 'm8a', 'bwa-mem2-upstream')} faster than `bwa-mem2` on x86, "
        f"and about {_rounded_speedup(hosts, 'm8g', 'bwa')} faster than `bwa` on Arm"
    )


def _render_claim(hosts: dict[str, HostWalls]) -> list[str]:
    """The introduction's one-sentence speed claim."""
    return [
        f"On a human whole genome it is {_claim(hosts)}, using an optional denser index "
        "([Performance](#performance))."
    ]


def _render_headline(hosts: dict[str, HostWalls], version: str) -> list[str]:
    """The Performance section's claim, its conditions, and the current release's table."""
    for arch, _ in README_HOSTS:
        current = hosts[arch].releases[-1]
        if current.fast_wall is None or current.fast_wall >= current.stock_wall:
            raise ValueError(
                f"{arch}: {version}'s --fast wall is not below its default wall, so the README "
                "cannot say `--fast` is faster; change the wording in `_render_headline` "
                "(report/readme_tables.py)"
            )
    return [
        f"**bwa-mem3 is {_claim(hosts)}.** `--fast` is faster still, but "
        f"[changes some alignments]({_MODES_ANCHOR}).",
        "",
        f"Measured with {version} on 5M human whole-genome read pairs (`wgs-5M`) at 16 threads, "
        f"against `bwa` {BWA_PIN} and `bwa-mem2` {BWA_MEM2_PIN}:",
        "",
        _HEADLINE_HEADER,
        _table_separator(_HEADLINE_HEADER),
        *(_render_headline_row(label, hosts[arch]) for arch, label in README_HOSTS),
    ]


def _render_trend(hosts: dict[str, HostWalls]) -> list[str]:
    """How default-mode wall time changed from the first dense-index release to the newest.

    Only dense-index releases are compared: a ratio across the change of index would credit
    the code with the index's share.
    """
    versions = {arch: [r.version for r in hosts[arch].releases if r.dense] for arch in hosts}
    if versions["m8a"] != versions["m8g"]:
        raise ValueError(
            f"the two hosts timed different dense-index releases: {versions} (a narrowed "
            "arena?); use the full bless arena"
        )
    spans: list[str] = []
    for arch, place in (("m8a", "x86"), ("m8g", "Arm")):
        dense = [row for row in hosts[arch].releases if row.dense]
        first, last = dense[0].stock_wall, dense[-1].stock_wall
        if round(first / last, 2) <= 1:  # as printed, so never "1.00x faster"
            raise ValueError(
                f"{arch}: {dense[-1].version} is not faster than {dense[0].version}, so the "
                "README's trend sentence does not hold; change the wording in `_render_trend` "
                "(report/readme_tables.py)"
            )
        spans.append(
            f"from {format_seconds(first)} s to {format_seconds(last)} s on {place} "
            f"({format_speedup(first / last)} faster)"
        )
    dense = [row for row in hosts["m8a"].releases if row.dense]
    return [
        "Each time a release ships, every earlier release and the other aligners (`bwa-mem2` on "
        f"x86 only) are timed again on the same two hosts. Over the {len(dense)} releases "
        f"timed on the denser index, {dense[0].version} to {dense[-1].version}, default-mode "
        f"wall time went {' and '.join(spans)}."
    ]


def _block_span(lines: list[str], name: str) -> tuple[int, int]:
    """``[first, end)`` of the lines between the ``FG-PERF-<name>`` markers."""
    found = []
    for edge in ("start", "end"):
        marker = f"<!-- FG-PERF-{name}:{edge} -->"
        at = [i for i, line in enumerate(lines) if marker in line]
        if len(at) != 1 or lines[at[0]] != marker:
            raise ValueError(
                f"README marker {marker!r} must appear exactly once, on a line of its own; "
                f"found on {len(at)} line(s)"
            )
        found.append(at[0])
    start, end = found
    if end < start:
        raise ValueError(f"README markers FG-PERF-{name} are in the wrong order")
    if any(lines[i].startswith("|") for i in (start - 1, end + 1) if 0 <= i < len(lines)):
        raise ValueError(f"README markers FG-PERF-{name} cut a table in two")
    return start + 1, end


def _check_replaceable(name: str, old: list[str], new: list[str]) -> None:
    """Refuse to replace a block that holds more than an earlier run wrote there.

    A marker moved by hand can take in hand-written text, which replacing the block would
    delete without a word.
    """
    ends_in_table = [bool(block) and block[-1].startswith("|") for block in (old, new)]
    if old and (
        len(old) > len(new)
        or ends_in_table[0] != ends_in_table[1]
        or any("<!--" in line for line in old)
    ):
        raise ValueError(
            f"README block FG-PERF-{name} holds text this command did not write; move it "
            "outside the markers"
        )


def _table_versions(lines: list[str]) -> dict[str, bool]:
    """Each release row's version, mapped to whether its wall time shows a ``--fast`` wall.

    `lines` must be one whole history table, so that no row the README shows is overlooked
    and then silently dropped.
    """
    if not lines or lines[0] != _HOST_HEADER:
        # The wall time is read by position, so the columns must be as written.
        raise ValueError(f"README history table header must be {_HOST_HEADER!r}, found {lines[:1]}")
    if lines[1:2] != [_table_separator(_HOST_HEADER)]:
        raise ValueError(f"README history table has a malformed separator: {lines[1:2]}")
    versions: dict[str, bool] = {}
    for line in lines[2:]:
        cells = line.split("|")
        if not line.startswith("| ") or len(cells) != _HOST_HEADER.count("|") + 1:
            raise ValueError(f"README history table has a malformed row: {line!r}")
        name = cells[1].strip()
        if name in _COMPARATOR_ROWS:
            continue
        if (m := _ROW_NAME.fullmatch(name)) is None:
            raise ValueError(f"README has an unreadable release row: {line!r}")
        version = m.group(1)
        if version in versions:
            raise ValueError(f"README has a duplicate release row for {version!r}")
        versions[version] = "/" in cells[2]
    return versions


def _check_nothing_dropped(arch: str, old: dict[str, bool], new: dict[str, bool]) -> None:
    """Refuse to delete a release, or a ``--fast`` wall, that the README already shows."""
    dropped = sorted(set(old) - set(new))
    if dropped:
        raise ValueError(
            f"{arch}: the README lists {dropped} but the arena has no measurement for "
            "them (a narrowed arena?); use the full bless arena"
        )
    lost_fast = sorted(v for v, has_fast in old.items() if has_fast and not new[v])
    if lost_fast:
        raise ValueError(
            f"{arch}: the README has --fast walls for {lost_fast} but the arena has no "
            "--fast measurement for them (a narrowed arena?); use the full bless arena"
        )


def _check_round_prose(readme: str, host: HostWalls) -> None:
    """Refuse a README whose hand-written round counts are not the ones the arena ran."""
    expected = (
        f"median of {host.headline_rounds} rounds for rows marked `*` "
        f"and of {host.context_rounds} rounds for the others"
    )
    if readme.count(expected) != 1:
        raise ValueError(f"README round counts not found exactly once as {expected!r}")


def update_readme(readme: str, hosts: dict[str, HostWalls], version: str) -> str:
    """Return `readme` with every ``FG-PERF`` block regenerated for `version`.

    Text outside the blocks is never changed.
    """
    if not _VERSION.fullmatch(version):
        raise ValueError(f"--version must look like v0.18.0, got {version!r}")
    # Every host is collected against the same configured round counts.
    _check_round_prose(readme, hosts[README_HOSTS[0][0]])
    lines = readme.split("\n")
    blocks: dict[str, list[str]] = {}
    # First, because a narrowed arena can also break a sentence below, and the error
    # should name the cause.
    for arch, _ in README_HOSTS:
        name, table = f"HISTORY-{arch.upper()}", render_host_table(hosts[arch])
        first, end = _block_span(lines, name)
        _check_nothing_dropped(arch, _table_versions(lines[first:end]), _table_versions(table))
        blocks[name] = table
    sentences = {
        "CLAIM": _render_claim(hosts),
        "HEADLINE": _render_headline(hosts, version),
        "TREND": _render_trend(hosts),
    }
    for name, block in sentences.items():
        first, end = _block_span(lines, name)
        _check_replaceable(name, lines[first:end], block)
    for name, block in (blocks | sentences).items():
        first, end = _block_span(lines, name)
        lines[first:end] = block
    return "\n".join(lines)


def generate_readme_tables(  # noqa: PLR0913 -- keyword-only, mirrors the CLI flags
    *,
    db_path: Path,
    fg_labs_sha: str,
    version: str,
    readme: Path,
    arena_sa_stride: int,
    headline_rounds: int,
    context_rounds: int,
    out: Path | None,
) -> Path:
    """Rewrite `readme`'s ``FG-PERF`` blocks (to `out`, or in place). Returns the path written.

    Nothing is written unless every check passes.
    """
    hosts = collect_host_walls(
        db_path=db_path,
        fg_labs_sha=fg_labs_sha,
        version=version,
        arena_sa_stride=arena_sa_stride,
        headline_rounds=headline_rounds,
        context_rounds=context_rounds,
    )
    text = update_readme(readme.read_text(encoding="utf-8"), hosts, version)
    target = out if out is not None else readme
    target.write_text(text, encoding="utf-8")
    return target


__all__ = [
    "collect_host_walls",
    "generate_readme_tables",
    "BWA_MEM2_PIN",
    "BWA_PIN",
    "render_host_table",
    "update_readme",
]
