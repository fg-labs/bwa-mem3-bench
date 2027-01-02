# Blessing a bwa-mem3 release

This is the authoritative, repeatable runbook for validating and blessing a
candidate `fg-labs/bwa-mem3` SHA as a new golden. It replaces the ad-hoc step
list that lived only in `CLAUDE.md` and the one-off `docs/0.6.0-release-validation.md`.

A bless is **part mechanical, part judgment**. The mechanical steps are
scripted by existing CLI commands; the judgment steps (declaring expected
drift, deciding the candidate is worthy, promoting to golden) are deliberately
left to a human. `cli bless-release` runs the cheap preflight and prints this
plan, but it launches nothing and promotes nothing.

## Preflight (always run first)

```bash
pixi run python -m bwa_mem3_bench.cli bless-release \
    --fg-labs-sha <candidate-sha> --golden-ref-sha <previous-release-sha>
```

This checks the invariants that otherwise waste a multi-hour run or ship a
stale comparison:

- the candidate SHA is a full 40-hex fg-labs SHA, and is **not** already the
  newest blessed release;
- `--golden-ref-sha` resolves to a blessed release in
  `docs/release-allowances.yaml`, and is the **most recent** one (comparing
  against an older golden misattributes the candidate's delta);
- the **arena ladder is consistent** — `docs/release-allowances.yaml`,
  `docker/Dockerfile.base`'s per-release `RUN` blocks, and `ARENA_RELEASES` in
  `workflow/rules/arena.smk` all agree, and the arena's prior-release arm is the
  newest blessed golden. (This is the check that would have caught v0.10.0 being
  blessed but never added to the arena ladder.)
- the **golden is complete** — every `(sample, arch)` its own run produced has a
  BAM under `golden/fg-labs-<golden>/`. Gate #2 compares only the samples the
  golden holds, so a partially copied golden quietly drops samples from the
  comparison instead of failing. This is the one check that reads S3 (two
  recursive listings, made with boto3); the fix it prints is to re-run
  `bless-golden --from-s3` for the golden SHA, which is idempotent.

`tests/test_arena_ladder.py` enforces the same ladder invariant in
`pixi run check`, so a stale ladder fails CI even if this preflight is skipped.

**One-time prerequisite — the densified index copies.** The bench aligns its
`> v0.12.0` fg-labs arms against separate `re-sa` index copies: the arena uses
stride-2 (`arena.dense_sa_shift: 1` → `references/hg38-u1`), and the sweep +
thread-scaling use stride-4 (`sweep_dense_sa_shift: 2` → `references/hg38-u2`
and `references/hg38-meth-u2`). Upload all three once (see `docs/data-setup.md`
→ "Stride-2 arena index" and "Stride-4 sweep indexes"); the preflight does not
check the reference copies, so a missing one surfaces only when a worker fails at
input staging deep into the paid run. The bless plan prints this reminder. To
skip either feature, set the corresponding `*_dense_sa_shift: 3` — and set both
to `3` when blessing a pre-#510 (≤ v0.12.0) SHA, whose binary cannot read a
densified on-disk SA.

## The steps

The named **gates** a bless exists to check (see `rule bless_release` in
`workflow/Snakefile`), all run by `cli bench regression` in step 8 and by
nothing else:

- **Gate #1 — vs-upstream:** drift against a different aligner, within each
  sample's budget in `docs/expected-divergences.yaml` (x86 only). DNA samples
  are scored on concordance against `bwa-mem2 v2.2.1`; meth samples on confident
  relocation against `bwameth` (the share of primaries either aligner maps at
  MAPQ >= 20 that the two place at a different locus). The meth rows are
  **report-only** from v0.17.0 (`gating: false` on `FG-METH-DIVERGENCE`): shown,
  labeled `report-only`, never failing. bwa-mem3's genomic meth scoring
  (fg-labs/bwa-mem3#756) is more accurate on sim truth but diverges from bwameth
  by design, so relocation stopped being a correctness signal.
- **Gate #1b — meth vs sim truth:** every holodeck-graded `--meth` cell
  (`sim-meth-*`, all arms) must be no worse than the same cell of `--prev`:
  mismapped reads at MAPQ >= 20 (per 10^6 reads) may rise at most 2% + 1 ppm,
  and correct reads at MAPQ >= 20 (% of all reads) may fall at most 0.02 pp.
  Bounds are inclusive. Cells are compared only when graded in both releases;
  each release's median is over its own graded reps, restricted to that
  release's trial reps when the cell has trials. A graded cell the prior never
  ran is shown as `new_only` (the prior's ingested trials are the inventory).
  Fails closed on:
  - any candidate trial rep without a grade, new cells included;
  - a compared cell's prior rep without a grade;
  - a cell the prior graded that the candidate did not, or ran but did not
    grade;
  - a rep that graded fewer reads than the cell's fullest readable grade on either side
    (holodeck counts only the records the aligner emitted, so dropped reads
    leave a smaller but self-consistent table);
  - an unreadable table (zero total, bins not summing to `ALL`, or malformed),
    under the verdict `candidate_unreadable` / `prior_unreadable` /
    `both_unreadable`: a data error on that side, not a `REGRESSION`.

  It prints a one-line summary (`N cells (k REGRESSION, …), worst Δmismapped
  …`) counting each failing verdict by kind. With `--golden-ref-sha` (always,
  on a bless) a candidate with **no** graded truth meth cell fails too; without
  it (a routine sweep, which runs no sim sample) the gate reports "not
  evaluated". On a bless a prior release with no grades at all also fails
  (collect it), as Gate #2 fails an un-ingested golden.

  A grade is keyed by SHA, sample, arch, rep and tool, not by the alignment it
  graded. If a rep is re-aligned (`--forcerun`) and its new grade is never
  ingested, the old grade for that rep still counts. Both alignments come from
  the same SHA on the same simulated input, so this is accepted rather than
  checked; re-run `collect` after any forced re-run before reading the gate.

  **The v0.17.0 bless is the first comparison and straddles #756:** the v0.16.0
  bare `--meth` arms ran collapsed scoring, the candidate's run genomic. The
  gate passes it because genomic is better (sim-meth-place mismapped at
  MAPQ >= 20: 203 -> 84 ppm), not because the arms are comparable.
- **Gate #2 — vs-golden:** concordance against the previous blessed release
  (`--golden-ref-sha`); requires `>= 99.999%` on every golden-backed cell.
  Each comparison records the golden it was made against (`reference_sha`). One
  recording a different golden (an alias's canonical SHA counts as the same) was
  reused from an earlier submit, so on a cell the golden holds it counts as
  missing and fails the gate; re-run it with `--forcerun compare_vs_golden`.
  Comparisons from before this was recorded carry none; they still count, under a
  warning that they are unverified.
- **Gate #3 — thread scaling:** pipeline efficiency across the thread ladder.

The candidate's `release-allowances.yaml` entry is written **late** (step 7),
not first: `submit` needs only the *prior* release's allowance, and writing the
candidate's entry early would make it the newest ledger row — tripping the
preflight's "golden is the most recent blessed release" check and the
`ladder_problems` "arena-tail == newest release" invariant until the step-14
arena bump.

1. **Rebuild the base image _only if the arena ladder changed_** (a new release
   was added to `Dockerfile.base`):
   `cli build-base --image-name <ecr>-base --push`. The base tag is
   content-addressed, so this publishes a new tag and leaves old ones
   rebuildable. Skip when the ladder is unchanged.
2. **Build + push the per-SHA image:**
   `cli build --fg-labs-sha <sha> --image-name <ecr> --push`, **plus** one push
   per host-locked variant `config/archs.yaml` routes an arch to:
   `cli build --fg-labs-sha <sha> --image-name <ecr> --baseline-arch <variant> --push`.
   Today that is `neoverse-v2` (publishes `<sha>-neoverse-v2`, linux/arm64 only,
   pulled by c8g / c8g64); `cli bless-release` lists the current set. The
   `build-image` CI workflow's `per-sha` target does all of them.
3. **Verify the push settled.** For each tag pushed in step 2, run
   `aws ecr describe-images ... imageTag=<tag>` and match its digest against
   the one `buildx` printed for that push. Never submit before this — workers
   pull by tag and a mid-propagation submit runs the previous image.
4. **Submit the release matrix:**
   `cli submit --fg-labs-sha <sha> --target bless_release --golden-ref-sha <prev>`.
   `<prev>` is the *previous* release — already in the ledger, and the arena's
   prior-release arm. `submit` sets `--reps` to `reps_release` (5, in
   `config/defaults.yaml`) and `--archs` to the full sweep when they are not
   given. **Anything that drives the workflow without `cli submit` must pass
   `reps` and `archs` itself** — otherwise the workflow's `reps_default` (1)
   applies, which is how v0.13.0 ended up measured at one rep per cell.
   Submitting through biffix instead is exactly such a driver: see
   [Running the bless on biffix](#running-the-bless-on-biffix).
5. **Watch to completion:** `cli watch`. **Surface spot-capacity stalls** (e.g.
   c7i / Sapphire Rapids droughts) rather than letting the coordinator hang
   silently — indefinitely-`RUNNABLE` jobs never self-fail.
6. **Collect + ingest:** `cli collect --fg-labs-sha <sha>` → `benchmark.db`.
7. **Declare expected drift.** *Now* add the candidate's entry to
   `docs/release-allowances.yaml` (`to_sha`, `pr`, `date`, `expected_drift_pct`,
   `summary`). This is a *judgment* step; the full report and `bless-golden`
   both consume it. Writing it here (not before submit) keeps the preflight and
   ladder invariants intact through the run.
8. **Check the gates (required):**
   `cli bench regression --fg-labs-sha <sha> --prev <prev> --golden-ref-sha <prev>`.
   **STOP on any gate failure** — do not promote. This is the only command that
   runs the gates (#1, #1b, #2, #3); `cli bench full-report` is supplemental
   reading and runs none of them, so it cannot stand in for this step.
   Always pass `--golden-ref-sha`: without it Gate #2 checks only the
   comparisons that exist, so a run that produced or collected none of them
   passes. With it, Gate #2 fails closed — every rep of every sweep cell the
   golden's run holds must have a comparison, so the golden must be collected
   too — and prints a summary (`N cells, M compares, min concordance X%`) to
   confirm it actually ran. Gate #1b needs the `--prev` release's accuracy rows,
   so collect it too.
   **The v0.17.0 bless renames the meth samples** (`meth-twist-emseq-trim-5M`,
   `smoke-meth-trim`: UMI-trimmed input). The v0.16.0 golden holds only the
   untrimmed names, so Gate #2 has no meth cell to compare that once and the
   bwameth / minibwa caches realign the new names from scratch.
   **The first bless after v0.16.0 straddles a writer change:** the sweep stopped
   timing htslib's close-time fdatasync, so the candidate's walls drop by up to
   ~6 s per cell with no code change while the v0.16.0 walls it is gated against
   still include it. The perf gate reads wall only, so for that one bless a
   regression smaller than the step is masked and "improvement" counts are
   inflated. Cross-check any suspect cell on `process_seconds` (unaffected).
9. **Human approval.** Review the report. Blessing is a decision; there is no
   auto-promote. A failed gate can be waived only for a deliberate,
   understood change, approved here, and the step-7 ledger entry must say
   which gate was waived and why. **v0.19.0 waived Gate #1b:** its
   conversion-blind `--meth` MAPQ (fg-labs/bwa-mem3#817) lowers MAPQ on
   conversion-ambiguous reads, so correct-at-MAPQ>=20 fell 0.10-0.15 pp while
   mismapped-at-MAPQ>=20 fell on every cell. Later blesses gate against
   v0.19.0's lower correct-at-MAPQ>=20 figures.
10. **Promote:** `cli bless-golden --fg-labs-sha <sha>` (and
    `cli bless-baseline --upstream-tag <tag>` if the upstream tag moved).
    `bless-golden` refuses a SHA the step-7 allowance does not authorize, and a
    run with fewer than `reps_release` reps (`--min-reps` overrides, for a
    deliberate exception). After copying it re-lists the golden and fails if any
    cell is missing; re-running it finishes an interrupted copy.
11. **Publish the results pages:**
    `cli bench results --fg-labs-sha <sha> --version vX.Y.Z --previous-version <prev-version>`,
    and commit `results/` in the bless PR. It snapshots the release's aggregates
    from `benchmark.db` into `results/releases/vX.Y.Z/data.json` and re-renders
    every page, including the `results/README.md` index. Published releases are
    frozen: it refuses to overwrite one without `--force`. Its `--sweep-sa-stride`
    and `--arena-sa-stride` default to the current config; pass `8` for both when
    publishing a release at or before v0.12.0, which predates the denser index.
    After changing the renderer, `cli bench results-render` rebuilds every page
    from the committed snapshots; `tests/test_report_results.py` fails if the
    committed pages are stale.
12. **Write the GitHub release preamble.** release-please publishes the
    `fg-labs/bwa-mem3` release with only its generated changelog. Prepend a
    hand-written preamble above it, matching the earlier releases (v0.17.0 is a
    good model): a `## X.Y.Z — <headline>` title, one paragraph saying what
    changed and whether alignment output moved (cite Gate #2's concordance),
    sections for the notable changes, a same-host speed table against the
    previous release from this bless's arena (m8a and m8g, median wall,
    speedup), a `### Should I upgrade?` section, then a `---` rule before the
    generated changelog. Take every number from the bless (`bench regression`,
    `bench arena`) and the results page, never from memory. Apply it with
    `gh release edit vX.Y.Z -R fg-labs/bwa-mem3 --notes-file <file>`, where the
    file is the preamble followed by the current body
    (`gh release view vX.Y.Z -R fg-labs/bwa-mem3 --json body -q .body`), so the
    changelog is kept.
13. **Update bwa-mem3's README performance tables.** Open a
    `docs(readme): update performance tables for vX.Y.Z` PR on
    `fg-labs/bwa-mem3` (v0.17.0's was fg-labs/bwa-mem3#766, v0.18.0's #804).
    The command below writes five blocks of the README, each between
    `<!-- FG-PERF-<NAME>:start -->` and `:end` comments: the speed claim in the
    introduction, the claim and current-release table under "Performance", the
    trend sentence under "Speed by release", and a release-history table per
    arena host (m8a, m8g). Everything outside the blocks is hand-written. Every
    cell changes, not just the new release's row, because the arena
    re-measures every release. Create a new branch from `main` in a fresh
    `fg-labs/bwa-mem3` checkout. Then, from this `bwa-mem3-bench` checkout
    (the module lives only in its pixi environment) and after `collect`:

    ```bash
    pixi run python -m bwa_mem3_bench.cli bench readme-tables \
        --fg-labs-sha <sha> --version vX.Y.Z --arena-sa-stride 2 \
        --readme <bwa-mem3>/README.md
    ```

    Verify the run's original configuration before declaring `--arena-sa-stride 2`.
    It is required: recorded blocks distinguish dense from stock indexes but do not
    distinguish stride 2 from stride 4. The command checks recorded index families;
    the numeric stride remains an operator declaration, not verified provenance.

    This rewrites the blocks in place from the arena in `benchmark.db`. It fails
    without writing if:

    - a host's arena is missing or narrowed (a release the README lists, a
      `--fast` wall it shows, a comparator, or the candidate's `--fast` arm has
      no wall);
    - an arm has a wall in only some rounds or fewer rounds than its block, or a
      block ran a measured-round count other than the config's (`arena.reps` for
      the candidate's block, `arena.context_reps` for the rest), which the
      README's "median of N rounds" note must also state;
    - the declared stride is not 2, or an arm recorded the wrong index family;
    - a marker is missing or repeated, or a history table inside its markers has
      been edited into a shape the command cannot read (fix the README by hand
      and rerun);
    - a marker has been moved, so that a block holds hand-written text or cuts a
      table in two (move the marker back);
    - a generated sentence would no longer be true: a speedup under 2x in the
      rounded claim, a `--fast` no faster than the default mode, or a newest
      release no faster than v0.13.0 in the trend (change the sentence in
      `report/readme_tables.py`).

    In the same PR, update the speed bullet on bwa-mem3's docs home page
    (`docs/src/index.md`) from the new headline table.

    If the method changed (the sample, thread count, index stride, a host, a
    comparator version or a round count), three places state it: the constants and
    sentences in `report/readme_tables.py`, the README text around the blocks, and
    bwa-mem3's Benchmarks page. Cells are ratios of median walls, computed from the walls
    as printed (`vs previous release` skips the interim `394f8f8` arm; v0.2.1's
    is against upstream bwa-mem2). So the new release's value on either
    host can differ from `bench arena`'s paired `vs_prior_release` by a
    percent or so (v0.18.0: m8a 0.988x vs 0.999x paired): quote the paired
    estimate in the PR body and the release preamble. Review `git diff`, then
    commit and open the PR.
14. **Bump the arena ladder for the _next_ bless.** Add this now-blessed release
    to `ARENA_RELEASES` (`arena.smk`) **and** a `RUN` block in `Dockerfile.base`,
    then rebuild the base image. `tests/test_arena_ladder.py` fails until both
    are done — that is the guard that keeps step 14 from being forgotten (it was,
    for v0.10.0). From v0.20.0 on, append `PGO=on` to both `make` lines of the
    new block, so the arena arm fails to build rather than silently dropping the
    committed PGO profile; `tests/test_arena_dockerfile.py` enforces it.

## Running the bless on biffix

The release matrix can also run as a biffix workflow instead of through
`cli submit`. Steps 1–3 and 6–14 are unchanged; this replaces steps 4–5. Since
biffix bypasses `cli submit`, the params below set everything `submit` would
have set, `reps` and `archs` included.

**Image access.** biffix runs in its own AWS account and pulls the bench images
across accounts, so that account must be in the CDK `pull_account_ids` context
(see `cdk/app.py`). If a submit is refused with `ecr:BatchGetImage ... no
resource-based policy allows`, the grant is missing: redeploy the storage stack
with the account set.

**Register the workflow** from a clean checkout of `main` whenever `main` has
moved since the last registration. A redeployed biffix starts with no registered
versions, so check `biffix workflows list` before reusing a version id.

```bash
QC=(); for q in arch-c6a arch-c7a arch-c7i arch-c7g arch-c8g arch-m7i \
                arch-m8a-arena arch-m8g-arena arch-c8g64; do QC+=(--queue-class "$q"); done
biffix workflows register . --name bwa-mem3-bench --project bwa-mem3-bench \
    --engine-version 9.27.0 --entrypoint workflow/Snakefile "${QC[@]}"
```

biffix registers only git-tracked files and refuses a `biffix.yaml` that is
present but untracked, so keep none in the working tree; every default it
would carry is a flag above. The queue classes must be the deployment's
arch-pinned classes, and the arena ones must be on-demand.

**Params.** One JSON file per run kind. The smoke params are:

```json
{
  "archs": "c6a,c7a,c7i,c7g,c8g,m7i",
  "batch_queue_prefix": "<deployment queue prefix, e.g. biffix-benchmarks-arch->",
  "ecr_repo_uri": "<ecr-uri>",
  "fg_labs_sha": "<sha>",
  "s3_bucket": "<bucket>",
  "shared_root": "s3://<bucket>/"
}
```

The bless params add `"reps": 5` (`reps_release`) and `"golden_ref_sha": "<prev>"`,
with `<prev>` resolved to its canonical golden SHA (not a tag alias).

**Submit, one run at a time.** biffix allows one active run per
`--output-prefix`, so the smokes and the bless run in sequence, never side by
side:

```bash
biffix runs submit <version-id> --params <params.json> --target <target> \
    --output-prefix s3://<bucket>/ \
    --image <ecr-uri>:<sha> --image <ecr-uri>:<sha>-neoverse-v2 \
    --name "vX.Y.Z-rc <target> (<sha8>)"
biffix runs follow <run-id>   # exit 0 succeeded, 8 failed, 9 cancelled
```

Run it three times, in order: `smoke` and `smoke_meth` with the smoke params,
then `bless_release` with the bless params.

Pass one `--image` per tag the run pulls: `<sha>` and each host-locked variant
from step 2. Check the smoke's outputs before submitting the next run:
`compare/*.json` at 100% on every arch, and `benchmarks/meta.json` showing the
expected `image_variant` (`neoverse-v2` on c8g).

**Watching.** `biffix runs show <run-id> --output json` gives per-task state,
host and `log_stream`. Worker logs live in the biffix deployment's AWS account,
not the bench's, so `cli aws logs` reads them only under a profile for that
account: `AWS_PROFILE=<biffix-account-profile> pixi run python -m
bwa_mem3_bench.cli aws logs <batch-job-id>`. Without one, read them in the
biffix UI, and judge progress from the run's S3 outputs. The arena's m8g task
finishes well after the rest of the matrix (about 40 minutes after m8a), so a
lone running arena task near the end is expected.

**Collect and promote.** `cli collect` skips BAMs, so promote the golden with
`cli bless-golden --fg-labs-sha <sha> --from-s3` (an S3-to-S3 copy).

## Why not a single auto-run button?

The step-5 stall handling and the step-9 approval are why this is a preflight +
runbook rather than a hands-off orchestrator. A **resumable auto-run
orchestrator** (drive the build→collect steps, pause at 9, resume across a
spot-drought without re-building) is the natural next slice — it would call the
same commands this runbook lists, gated by the same preflight. Deferred
deliberately: the
value ceiling on automating an infrequent, human-gated, hours-long,
capacity-bound process is lower than the cost of getting resume/gate integration
wrong.
