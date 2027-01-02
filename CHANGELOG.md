# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Anchored arena: `submit-arena-anchor` and the `arena_anchor` target.** Times each
  past release, bwa, minibwa, bwa-mem2 or a new release on `wgs-20M` against
  v0.19.0, which runs between the other arms on the same host. Work is split into jobs
  of about two hours or less, so a new release needs only its own jobs instead of
  re-timing the whole ladder. `--dry-run` prints the plan with its expected time and
  cost; `--resume-from` plans only what is missing. It saves a table of raw timings
  per job; reporting the ratios is still to come. Not part of `bless_release`. Settings are `arena_anchor` in `config/defaults.yaml`.

- **Nested long-run WGS samples `wgs-10M`, `wgs-20M` and `wgs-40M`.** Same
  HG00096 CRAM and seed as `wgs-5M`, so each contains the smaller ones; they give
  fast aligners a run long enough to time reliably. They set the new `sweep: false`
  sample option, so the default sweep and `baseline_all` skip them, and
  `upload-data --what all|data` does too. Run one with
  `submit --fg-labs-sha <sha> --target all --samples wgs-40M`. `baseline_all` now
  honours `--samples`.

- **`aws golden-provenance-evidence` and `aws backfill-golden-provenance`** stamp
  historical `vs-golden.json` reports with the golden they were compared against,
  so Gate #2 can verify them instead of counting them unverified (#131). The
  evidence comes from the coordinators' Snakemake logs, which name the golden BAM
  each `compare_vs_golden` job read. A report is stamped only when a finished job
  was running when it was written and every job that could have written it,
  including jobs the log never saw finish, names the same golden; the stamp also
  records the log stream and jobid. Gather evidence once per account that ran
  coordinators (the bench's own and biffix's), then preview the backfill and
  re-run with `--apply`. Writes are conditional on the report's ETag, and the
  bucket keeps the replaced version for 7 days. Requires boto3 1.36 or later.

- **Graviton4 core-tuned bwa-mem3 image for c8g / c8g64.** `baseline_arch:
  neoverse-v2` routes both to `<sha>-neoverse-v2`, a linux/arm64-only image
  built with the fg-labs Makefile's `ARM_CPU=neoverse-v2 ARM_CACHE_LINE=64`
  (`cli build --baseline-arch neoverse-v2`; the CI `build-tuned` job builds it
  on every `per-sha` run). c7g (Graviton3, no SVE2) and m8g (arena leg, whose
  historical arms are generic builds) stay on the portable tag. Needs fg-labs
  v0.10.0+; the Dockerfile refuses a tuned build of an older SHA. ECR tagged
  retention rises from 90 to 120 for the fourth tag per SHA (needs `cdk
  deploy`). Expect a one-time step in c8g wall-time trends at the first tuned
  run, and a c8g minibwa ratio that now favours bwa-mem3 by the tuning (c7g is
  the clean same-ISA comparison).
- **Image-variant provenance.** Every image bakes in its variant and
  `emit-host-meta` records it; `trials.image_variant` (schema v13) stores it.
  `collect` refuses a cell whose reps ran different variants
  (`--ingest-mixed-variants` overrides), the perf gate reports a cell whose
  variant changed since the previous release as `variant_changed` (shown, not
  gated), and results snapshots freeze `image_variants` per arch.
- **`submit --portable-images`** (`portable_images` config): every arch pulls
  the portable `<sha>` image. Required for fg-labs SHAs older than v0.10.0.

- **SA densification for `> v0.12.0` fg-labs alignments (opt-in,
  fg-labs/bwa-mem3#510).** Arms newer than v0.12.0 align against a pre-built,
  denser `re-sa` copy of the index, staged separately from the stock stride-8
  index so older fg-labs releases, upstream bwa-mem2, lh3/bwa and minibwa keep
  the stock one (a pre-#510 or foreign reader may not parse a densified on-disk
  SA table). Alignment output is byte-identical; only SA-resolve speed changes.
  Two shifts, sized to their hosts:
    - **Arena** — stride-2 (`arena.dense_sa_shift: 1` → `references/hg38-u1`,
      ~+12 GB), afforded by the 64 GB m8a/m8g arena hosts.
    - **Sweep + thread-scaling** — stride-4 (`sweep_dense_sa_shift: 2` →
      `references/hg38-u2` and `references/hg38-meth-u2`, ~+4 GB), which fits the
      32 GB sweep hosts.

  Both are gated (`3` = stock/off; set `3` for a pre-#510 SHA), validated
  against configured references at config load, and surfaced in the bless plan.
  The index copies are one-time manual uploads —
  `scripts/upload_reference.sh {hg38-u1,hg38-u2,hg38-meth-u2}` (see
  `docs/data-setup.md`).

### Changed

- **`bench readme-tables` writes marked blocks of bwa-mem3's README.** It now needs
  the README's `<!-- FG-PERF-<NAME>:start -->` and `:end` markers and replaces only
  what is between them: two rounded speed claims, the current-release table, a trend
  sentence and the release-history tables, newest release first. It refuses to write a
  sentence the numbers do not support, such as a speedup under 2x.

- **Each arena queue can run five hosts at once, up from one**, so arena and
  serialization work split over several jobs runs side by side. Needs `cdk deploy`.

- **Gate #2 checks which golden each vs-golden comparison used** (#131).
  `compare_vs_golden` now records the golden SHA in `vs-golden.json`, and
  `benchmark.db` stores it in the new `comparisons.reference_sha` column (schema
  v15, migrated in place). A comparison that records a different golden than
  `--golden-ref-sha` (or its canonical SHA, for an alias) was reused from an
  earlier submit, so on a cell the golden holds it counts as missing and fails the
  gate; re-run it with `--forcerun compare_vs_golden`. Comparisons written before
  this record none and still count, under a warning that they are unverified.
  The stamp step runs in the worker image, so rebuild the per-SHA images
  (including routed variants such as `-neoverse-v2`) from this change before
  submitting with it; a worker image built earlier fails every `compare_vs_golden`.
- **S3 lifecycle**: every object over 1 MiB now moves to Intelligent-Tiering
  on day 0, so caches nobody has read for 30 or 90 days get cheaper on their own
  with no retrieval fee. Run BAMs no longer expire after 180 days: `aws cleanup-s3`
  is now the only thing that deletes them, so the run trees of blessed-golden SHAs
  are kept in full. Noncurrent versions now expire after 7 days instead of 30.
- **The sweep and thread-scaling ladder no longer time htslib's close-time
  fsync.** `align_fg_labs` and `align_thread_scaling` write `--bam=0 -o -`
  piped into `cat`, as the arena does, instead of `-o file`: htslib
  fdatasync()s a regular-file output at close, and bwa-mem3's default
  single-threaded BGZF writer leaves the whole sync to then (~6 s for ~3.5 GB
  on a 500 MB/s gp3 volume). The upstream arms (`align_baseline`,
  `align_minibwa`, `align_bwa`) pipe their `samtools view -u` through `cat` the
  same way, so `wall_speedup` / `minibwa_speedup` stay like-for-like. Wall times
  step down at this boundary with no code change; `PROCESS()`-based metrics,
  including thread-scaling efficiency, are unaffected where `PROCESS()` parses
  (a rung whose `PROCESS()` did not parse falls back to wall time and shifts).
  The upstream arms are cached by tool version (`baseline/`, `minibwa/`,
  `bwa/`), so cached reps keep the old writer until re-run; a speedup ratio
  pairing a new bwa-mem3 run with a cached upstream rep mixes the two methods.
- **The arena runs paired rounds, and its headline ratio is paired.** Arms are
  grouped into index-family blocks; each block runs a discarded warmup round,
  then `arena.reps` (candidate's block, now 5) or `context_reps` measured rounds
  in a fresh seeded order, the candidate and prior release back-to-back with
  alternating lead. `vs_prior_release` is the lead-balanced median of per-round
  ratios with cold rounds dropped, noted `paired` / `same-round` / `context` /
  `inconclusive` / `unpaired`; the results pages carry the same estimate. The
  old schedule ran a label's reps back-to-back, so one moment of host state hit
  all of them (m8a reported 1.02x for a change measuring 1.16x paired).
- **Arena bwa-mem3 arms write native uncompressed BAM** (`--bam=0 -o -`), and
  every arm's output goes through `| cat` so no arm is timed flushing its file
  to disk (htslib fdatasync()s regular files at close). Absolute arena walls and
  the vs-bwa / vs-minibwa ratios step at this change; arenas recorded before it
  render as `unpaired`. tricorder samples at 0.1 s (0.5 s quantized walls).
- **Variant tag suffix order** is now `<sha>-<make_target>-<baseline_arch>`
  (was `<sha>-<baseline_arch>-<make_target>`), matching the tag workers compose
  (`BUILD_VARIANT` then `baseline_arch`). The old order was never pullable.
- **`cli build --baseline-arch <x86 tier>`** now builds `linux/amd64` only by
  default and refuses other platforms; a fleet build previously published a
  generic arm64 image under the tier's tag.
- **Arena moved from c8a/c8g (32 GB) to m8a/m8g (64 GB) on-demand hosts** — the
  general-purpose siblings of the same AMD / Graviton4 families (16 real cores,
  no SMT), whose extra RAM holds the stride-2 arm's ~27–28 GB peak RSS that does
  not fit under a 32 GB host / 28 GB cgroup. The arena's on-demand Batch queues
  are renamed accordingly (`bwa-mem3-bench-{c8a,c8g}-arena` →
  `-{m8a,m8g}-arena`). Trade-off: the arena no longer runs on the exact hardware
  the cross-arch spot sweep uses.

### Fixed

- **Meth comparisons accept `YQ:i`**, the conversion-blind MAPQ tag bwa-mem3
  writes under `--meth` from v0.19.0 (fg-labs/bwa-mem3#817). The tag guard
  failed meth comparisons of v0.19.0 builds on it. It is compared strictly
  between bwa-mem3 runs and ignored against bwameth, which has no counterpart;
  that ignore entry is excused from the dead-entry audit, since older builds and
  runs where nothing was capped emit no `YQ`.

- **`aws golden-provenance-evidence` reports a golden name that is not a SHA
  as a message.** The refusal surfaced as a traceback from a worker thread; it
  now exits like the command's other failures, without writing the evidence file.

- **`aws golden-provenance-evidence` no longer trusts a single log read.**
  CloudWatch's `filter_log_events` once returned 178 of a coordinator stream's
  190 comparison jobs without an error, and a missing job can hide one that
  contradicts a proof. The stream listing and each stream are now re-read until
  two consecutive reads agree and miss nothing an earlier read returned, and the
  gather fails if they never do. Reads stop at the gather's start time, so a
  coordinator still logging does not fail it. The evidence file now records
  that cutoff, and `aws backfill-golden-provenance` leaves any report written
  after it (less the write-window slack) unproven, since a job the gather never
  saw could have written it.

- **`aws golden-provenance-evidence` reads goldens stored under an abbreviated
  SHA.** One historical golden lives at `golden/fg-labs-9dd30dd0/`; requiring 40
  hex characters dropped every comparison against it, leaving run `48cf0a46`
  with no evidence. A golden name that is not a SHA now fails the scan
  rather than silently dropping its comparisons.

- **The CDK stack declares the cross-account image pull grant.** A pull grant set
  by hand on the `bwa-mem3-bench` ECR repository was deleted by a later deploy,
  so another account's runs could not pull the images. Both repositories now get
  a pull-only grant for each account in the `pull_account_ids` context, which
  synth now requires (in the gitignored `cdk/cdk.context.json`, or `-c`), so a
  deploy from a checkout without it fails instead of deleting the grant. Set it
  to `""` when no other account pulls the images.

- **`aws cleanup-s3` no longer counts `compare/vs-golden.json` when ranking runs
  by recency.** The provenance backfill rewrites those reports in old runs; counting
  the rewrite would have ranked months-old runs as newest and deleted the BAMs of
  the runs that really are.

- **Serialization `settings.json` records the comparators' real versions.**
  minibwa's version comes from `minibwa version` (it rejects `--version`), and
  upstream bwa-mem2's from the launcher's stdout only, so the "Looking to launch
  executable" line no longer stands in for it.
- **In-image snakemake parses the workflow again.** `bwa_mem3_bench/golden.py`
  used PEP 695 generic syntax (`def f[T]`), which needs Python 3.12, but the
  per-SHA image runs Debian bookworm's Python 3.11 and the Snakefile imports that
  module, so the `cli submit` coordinator and native-executor workers failed at
  parse time (biffix, which brings its own 3.12, was unaffected). ruff and mypy
  now target 3.11 to match `requires-python`. A new `py311` pixi environment
  compiles every package module with a real Python 3.11 interpreter
  (`pixi run -e py311 py-floor-parse`, part of `pixi run check` and CI), since
  `ast.parse(feature_version=...)` on a newer Python still accepts syntax such as
  PEP 701 f-strings that 3.11 rejects. Not covered: `workflow/Snakefile` and
  `workflow/rules/*.smk`, which the same interpreter compiles but which are
  snakemake syntax rather than plain Python; a 3.12-only construct there would
  still fail only at coordinator parse time.
- **Panel benchmark sample replaced (data correction).** The former
  `panel-twist-5M` sample (SRA run `SRR34589119`) was found to be a mislabeled
  non-human sample (*Felis catus*): aligned to hg38 it maps ~0.8% on-target /
  17% unmapped / 47% MAPQ-0, so every historical `panel-twist-5M` figure is a
  cross-species-misalignment artifact. It is replaced by `panel-agilent-qxt-5M`
  — run `SRR15497869` (BioProject `PRJNA755485`), a public human Agilent
  SureSelect QXT 93-gene hereditary-cancer panel (2×151, non-UMI; validated
  99.9% mapped, ~58% on-target, ~214 bp inserts). The sample and its S3 path
  were renamed (`data/panel/twist-umi/` → `data/panel/agilent-qxt/`) to reflect
  the correct vendor. `smoke-1M`, which derived from the same mislabeled source,
  was repointed to the new panel. Historical `panel-twist-5M` figures in
  `docs/release-allowances.yaml`, `docs/expected-divergences.yaml`, and
  `docs/0.6.0-release-validation.md` are retained as records of what was
  measured, each annotated with an errata note.

### Added

- `cli bless-release --fg-labs-sha <candidate> --golden-ref-sha <prev>` — a
  fail-fast preflight for a candidate-release bless. Checks that the candidate
  is a well-formed, not-already-blessed SHA, that the golden is the most
  recently blessed release, and that the arena ladder is consistent across
  `docs/release-allowances.yaml`, `docker/Dockerfile.base`, and
  `ARENA_RELEASES`; then prints the ordered plan. Launches and promotes
  nothing. `docs/RELEASE.md` is the accompanying authoritative runbook.
- v0.10.0 (`371a1819`) added to the arena release ladder (`ARENA_RELEASES` +
  a `docker/Dockerfile.base` build block), backfilling a release that was
  blessed but never benched by the arena. `bwa_mem3_bench/arena_ladder.py` +
  `tests/test_arena_ladder.py` now guard the three representations against
  drift. Requires a `cli build-base --push` before the v0.10.0 arm runs.
- Per-arch Docker image selection. Each Batch worker can now pull a
  different ECR image based on its arch's `baseline_arch` field in
  `config/archs.yaml`, derived via `Arch.image_uri(...)` on the
  workflow-config dataclass and threaded through a new
  `resources.container_image` per-rule resource. Falls back to the
  profile-level `container-image` when unset, so existing single-image
  workflows are unaffected. `cli build --baseline-arch <tier>`
  produces matching tier-suffixed ECR tags (e.g. `<sha>-avx512bw`).
  Plumbing is parked at `baseline_arch=""` for every arch by default
  (see "Changed" below for rationale); flipping any arch on is a
  one-line config change plus one `cli build --baseline-arch` invocation.
- `bench summary` and `bench speedup` now expose `process_seconds`
  (kernel-only `PROCESS()` time from bwa stderr) and
  `index_read_seconds` alongside wall-time, with `compute_speedup` as
  the headline metric so smoke-1M-style index-load-dominated
  comparisons no longer inflate the speedup tables.
- `cli build --baseline-arch <tier>` build flag for per-tier image
  variants on x86 (`avx2`, `avx512bw`, etc.). Forwards `BASELINE_ARCH`
  to `make` in the fg-labs builder stage; refuses to also-tag-`:latest`
  to prevent host-locked variants from clobbering the portable tag.

### Changed

- Snakemake AWS Batch executor plugin pin bumped to a fork commit
  (`727782c`) that adds `resources.container_image` override support.
- ECR lifecycle policy split into two rules: rule 1 expires untagged
  manifests after 7 days (per-platform sub-manifests of multi-arch
  pushes, ~2 per release); rule 2 keeps the last 30 tagged images
  (~30 fg-labs SHAs of history including tier-suffixed variants).
  Replaces the prior single "max 50 (any)" rule that conflated tagged
  and untagged retention budgets.
- Adapted to fg-labs/bwa-mem3 PR #83 (single-binary in-process SIMD
  dispatch): Dockerfile now installs the single `bwa-mem3` binary at
  `/usr/local/bin/bwa-mem2.fg-labs`; the per-SIMD install loop and the
  `make multi` invocation are gone. Upstream `bwa-mem2 v2.2.1` build
  stage is unchanged.
- `config/archs.yaml`: every arch parked at `baseline_arch=""` (use
  the portable `:<sha>` tag) pending an upstream fix for the
  `BASELINE_ARCH=avx512bw` perf regression on Zen 4 (c7a +12-17%
  slower across all 5M-pair samples than the AVX2 default; c7i / m7i
  mixed/wash). PR #84's claimed +10-15% gain doesn't materialize on
  this workload — see `docs/superpowers/specs/2026-05-07-per-rule-image-design.md`
  and the fg-labs/bwa-mem3 AVX-512 baseline-build Phase C benchmarking.
- `samtools` bumped 1.22.1 → 1.23.1 (new ref stats, `--min-depth`,
  UMI support in `samtools fastq`/`import`, fixes); `tricord` bumped
  0.1.0 → 0.1.2 (per-tick TSV trace via `--trace <PATH>`).
- Renamed `fg-labs/bwa-mem2` → `fg-labs/bwa-mem3` references throughout
  (the upstream repo was renamed on GitHub; redirects still work, but
  the stale name in build scripts and docs was misleading).

### Fixed

- AVX-512BW assertion crash on `c7a` / `c7i` was an upstream bug
  (`mem_reg2aln` on the `avx512bw` per-tier binary at fg-labs/bwa-mem3
  `690914f`); resolved upstream by the single-binary refactor (PR #83)
  and the matesw shm-ref scratch fix (PR #85, `316dba62`). Bench-side
  this is a no-op — just bumping the SHA we benchmark.
- NEON `panel-twist-5M c8g` 0% concordance + ~5%-CPU-efficiency slowdown
  observed on `b9e0b66` was an upstream bug (`mem_matesw_batch_post`
  writing through the read-only shm-attached reference slice);
  resolved upstream by PR #85. Validated on `316dba62` with 100%
  concordance and ~1500 mean_load on c8g across all 3 reps.

## [0.1.0] - 2026-04-29

Initial public release.

### Added

- End-to-end Snakemake workflow comparing **bwa-mem3** (developed in
  [fg-labs/bwa-mem3](https://github.com/fg-labs/bwa-mem3)) against upstream
  `bwa-mem2 v2.2.1` across WGS, WES, panel, and methylation samples on hg38.
- AWS infrastructure as CDK (S3, ECR, IAM, six Batch compute environments
  + queues for `c6a` / `c7a` / `c7g` / `c7i` / `c8g` / `m7i` plus a
  coordinator queue).
- `bwa_mem3_bench` Python CLI (`build`, `submit`, `collect`, `bench`,
  `aws`, `upload-data`, `sync-local`, `render-profile`, `bless-baseline`,
  `bless-golden`, `watch`).
- `compare-bams` Rust crate — compares two BAMs in lockstep at
  position / CIGAR / MAPQ level without requiring name sorting.
- Multi-arch (`linux/amd64` + `linux/arm64`) Docker image with bwa-mem2
  (upstream + fg-labs builds), samtools, bwameth, and the project CLI.
- SQLite-backed result ingestion (`benchmark.db`) and reporting
  (`bench summary`, `bench regression`, `bench full-report`,
  `bench speedup`, `bench trend`).
- AWS Batch profile templating: `pixi run render-profile` reads
  `cdk/outputs.json` (or env vars) and produces the Snakemake profile so
  no account-specific values are committed.
- Optional CDK cost-center tag, opt-in via
  `cdk deploy -c cost_center="..."`.
- `docs/data-setup.md` with verified URLs for the Broad hg38 reference
  bundle and the 1000 Genomes HG00096 / HG00100 alignment files.

[Unreleased]: https://github.com/fg-labs/bwa-mem3-bench/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/fg-labs/bwa-mem3-bench/releases/tag/v0.1.0
