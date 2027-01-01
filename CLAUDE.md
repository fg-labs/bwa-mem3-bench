# CLAUDE.md

Guidance for Claude Code working in `bwa-mem3-bench`.

## Project

This repo benchmarks bwa-mem3 (in development at
[fg-labs/bwa-mem3](https://github.com/fg-labs/bwa-mem3)) against upstream
`bwa-mem2/bwa-mem2 v2.2.1`, plus bwa, minibwa and bwameth as comparators. See
`README.md` for the design overview and aux-tag comparison policy,
`docs/data-setup.md` for inputs, `docs/RELEASE.md` for the bless runbook and
gates, `results/methodology.md` for how published numbers are measured.

Other docs: `docs/image-builds.md` (CI image builds, OIDC, approving the
environment gate), `docs/measurement-notes.md` (benchmark-noise findings and
which historical runs carry known artifacts), `docs/minibwa.md` (minibwa
integration).

## Repo conventions

- Python: Fulcrum style, 100-char lines, ruff + mypy strict, defopt for CLI
  tools.
- Rust: toolchain pinned in `rust-toolchain.toml`, `forbid(unsafe_code)` at the
  workspace level, clippy with `-D warnings`, `cargo fmt`.
- `pixi run check` runs everything (rust fmt/clippy/test, workflow lint, python
  fmt/lint/type/test, plus the py311 floor and sm9 reference-indexing
  environments). `pixi run cargo-test` / `pixi run py-test` for one side.
- Conventional commits, no AI attribution, stage files by explicit path.
- Branches: short kebab-case (e.g. `fix-coordinator-timeout`).
- GitHub Actions pinned by commit SHA with a version comment.

## Benchmark flow

All commands are `pixi run python -m bwa_mem3_bench.cli <subcommand>`. For a
release bless, follow `docs/RELEASE.md` (`bless-release` runs its preflight).

1. `cd cdk && cdk deploy --all` (once). It creates the account's GitHub OIDC
   provider; don't also create one by hand or the deploy fails with
   `EntityAlreadyExists`. Synth and deploy require `pull_account_ids` (the
   accounts that pull the images, biffix's included) in the gitignored
   `cdk/cdk.context.json`; `""` means none, and then the deploy removes any
   existing cross-account pull grant.
2. `upload-data --what all` (once; `wgs-10M`/`-20M`/`-40M` only by name).
3. `pixi run render-profile` whenever `cdk/outputs.json` changes; writes the
   gitignored `workflow/profiles/aws-batch/config.yaml`.
4. Build and push the image. Normally in CI: `gh workflow run build-image.yml -f
   target=per-sha -f fg_labs_sha=<sha>` (see `docs/image-builds.md`). Locally:
   `build --fg-labs-sha <sha> --image-name <ecr-uri> --push`, plus `build ...
   --baseline-arch neoverse-v2 --push` for the Graviton4 variant. A rebuild is
   needed whenever `workflow/`, `config/`, `docker/`,
   `docs/release-allowances.yaml` or the `bwa_mem3_bench` package changes, since
   those are copied into the image (the arena ladder guard reads the allowances
   ledger at parse time, so a ledger-only edit still needs one). The per-SHA
   image builds `FROM` a base image (`build-base`, only after changing
   `docker/build-arg-defaults.env` pins or `docker/Dockerfile.base`), which must
   already be pushed.
5. Confirm the push settled before submitting: match `aws ecr describe-images
   --repository-name bwa-mem3-bench --image-ids imageTag=<tag> --query
   'imageDetails[].imageDigest'` against the digest the push printed, for
   `<sha>` and each `<sha>-<baseline_arch>` variant (an LTO make target adds a
   suffix, e.g. `<sha>-lto-build-neoverse-v2`). Workers pull by tag and cache per
   host, so submitting while the tag is propagating runs the previous image and
   fails in unrelated-looking ways. A build job exiting 0, or CI's `join` check,
   is not proof the tag has propagated.
6. `submit --fg-labs-sha <sha> --target smoke|all|...`. The coordinator is
   itself a Batch job on `bwa-mem3-bench-coordinator`; it runs snakemake and
   submits workers to per-arch queues.
7. `watch`, or `aws jobs` / `aws logs <id>`.
8. `collect --fg-labs-sha <sha>` pulls `runs/<sha>/` and ingests into
   `benchmark.db` (SQLite).
9. `bless-baseline` / `bless-golden` when blessing; `bench summary|regression|
   full-report|...` to report.

`aws` also has `describe`, `kill`, `kill-all` (also kills a coordinator's child
workers), `cost`, `cleanup` (old job definitions) and `cleanup-s3`. `cleanup-s3`
is the only thing that deletes run BAMs (the bucket lifecycle only tiers them),
so run it after each bless; it keeps the `--keep-latest` newest runs and every
blessed-golden SHA, previews unless `--force`, and refuses while project jobs
are active. It ranks runs by their newest object, ignoring `compare/vs-golden.json`,
which the provenance backfill rewrites in place long after a run.

`golden-provenance-evidence --out <jsonl>` and `backfill-golden-provenance
--evidence <jsonl>... [--apply]` stamp historical `vs-golden.json` reports with
the golden their coordinator logs prove they read. Gather evidence once per
account that ran coordinators; biffix's need its member account (`sts
assume-role` into `OrganizationAccountAccessRole`). Preview by default.

## Images and per-arch routing

- Each arch has a Batch queue `bwa-mem3-bench-<arch>` from `config/archs.yaml`.
  Rules set `resources.batch_queue` and `resources.aws_batch_container_image =
  lambda wc: image_for_arch(wc.arch)`. If the image resource is missing the
  executor silently uses the profile's `:latest`, so
  `tests/test_workflow_config.py` requires it on every routed rule. Runs between
  #110 and that fix set the wrong key and every worker ran `:latest`; check a
  run's image before trusting it.
- `Arch.image_uri` returns `<ECR>:<sha>` when `baseline_arch` is empty, else
  `<ECR>:<sha>-<baseline_arch>`. x86 archs are parked at `baseline_arch: ""`
  because the `avx512bw` baseline build measured slower on Zen 4 and a wash on
  Sapphire Rapids; flipping one back needs only the config change and a
  `build --baseline-arch avx512bw --push`.
- c8g / c8g64 use `neoverse-v2` (a key of `ARM_CPU_TUNINGS`), so nearly every
  submit needs `<sha>-neoverse-v2`. c7g stays portable (`-mcpu=neoverse-v2`
  emits SVE2, which Graviton3 lacks), and m8g stays portable because the arena's
  historical arms are generic builds. fg-labs SHAs older than v0.10.0 cannot
  build the tuned variant: submit them with `--portable-images`.
- `meta.json` / `trials.image_variant` record which build ran. `collect` refuses
  a cell whose reps mix variants (re-run with `--forcerun` or pass
  `--ingest-mixed-variants`); the perf gate marks a variant change as
  `variant_changed` rather than gating it.
- Upstream bwa-mem2 v2.2.1 has no ARM SIMD, so `align_baseline` and
  `compare_vs_baseline` run on x86 archs only; ARM is compared to c6a fg-labs
  via `vs-x86.json`.
- The executor is our fork `nh13/snakemake-executor-plugin-aws-batch`, pinned
  by the same SHA in `docker/Dockerfile` and `pixi.toml` (a test enforces it).
  It adds per-rule `batch_queue`, per-rule `aws_batch_container_image`,
  `shared_memory_size_mb` (for `bwa-mem2 shm`), and disables per-worker storage
  plugin installs. Snakemake 9 and `snakemake-storage-plugin-s3>=0.3.3,<0.4` in
  the image; coordinator and workers must be on the same snakemake major.
- `aws_config.py`'s `archs` / `arena_archs` tuples must match `ARCHS` /
  `ARENA_ARCHS` in `cdk/stacks/batch_stack.py`, or `aws kill-all` silently skips
  the missing queues.

## Docker gotchas

- `--provenance=false` on buildx: attestations make the ECS agent on Graviton
  pull the wrong-arch variant.
- No `ENTRYPOINT`: workers run `/bin/bash -c "..."`, which an `ENTRYPOINT
  ["/bin/bash"]` turns into `/bin/bash /bin/bash -c ...`.
- An empty BuildKit `ARG` is exported to `RUN` as a set-but-empty env var, which
  defeats Makefile `?=` defaults. Always pass explicit non-empty make values
  (`BASELINE_ARCH="${BASELINE_ARCH:-avx2}"`); the tuning ARGs are named
  `TUNE_ARM_CPU` / `TUNE_ARM_CACHE_LINE` rather than the make names for the same
  reason. `bwa-mem3 version` prints `SIMD floor` / `SIMD runtime` to check what
  shipped.
- Every default bwa-mem3 build runs `require-lto`, which fails unless the
  Makefile resolved full LTO (it needs `lld`); without it the build silently
  falls back to non-LTO. Default candidate builds also pass `PGO=on`, which
  fails instead of silently dropping the committed PGO profile (older Makefiles
  ignore it); arena blocks need it from v0.20.0 on. `lto-build` has neither.
  `tests/test_arena_dockerfile.py` pins this.
- A `docker-container` buildx builder cannot see a locally `--load`ed base, so
  `FROM ${BASE_IMAGE}` fails with `pull access denied ... insufficient_scope`,
  which is not an ECR auth problem. Build both halves locally on a
  `docker`-driver builder (`BUILDX_BUILDER=desktop-linux`) or push the base.
- Building both architectures locally runs amd64 under QEMU (5-15x slower);
  prefer the CI workflow.

## Workflow gotchas

- Snakemake silently clamps `threads` and `--dry-run` doesn't show it. The
  executor derives VCPU from `threads`, so `params.threads` (VCPU=1), an omitted
  `--cores` (defaults to the small coordinator's cores) or a low `--jobs` all let
  Batch over-pack hosts. Only a submitted job's `container.resourceRequirements`
  shows the truth. `tests/test_thread_packing.py` pins the invariants.
- `rule all` fails the coordinator when any one sample is unsatisfiable, even
  with `keep-going`. Other samples' outputs still land; check `runs/<sha>/` in S3
  before treating a FAILED coordinator as a total loss.
- Before deleting S3 outputs, wait until no project job is in any non-terminal
  state. `kill` sends SIGTERM and a meth alignment can keep uploading, leaving an
  `aligned.bam` in a cleaned prefix that the next run treats as done.
- After `cleanup-s3`, `aws s3 ls runs/<sha>/` still lists every sample prefix;
  search for `aligned\.bam$` recursively before treating an old run as a BAM
  source. Blessed-golden SHAs are the reliable place for historical BAMs.
- compare-bams needs matching record order, not name-sorted BAMs; both aligners
  emit FASTQ order. Align rules write `--bam=0 -o - | cat > file` (or `samtools
  view -u -o - | cat`) because htslib fdatasyncs a regular file on close, which
  added a multi-second tail to wall time.
- Meth: `bwa-mem2 index --meth` peaks near 130 GB RSS (use a 256 GB host); meth
  alignment needs `mem_mb >= 48000` on a 64 GB+ host, routed by
  `_archs_for_sample()` / `_mem_mb_for()` in the workflow.
- The real meth samples are the UMI-trimmed `meth-twist-emseq-trim-5M` /
  `smoke-meth-trim` (`trim_5p=7`). The untrimmed names remain only to reproduce
  old releases; measurements under the two names are not comparable.
- `--config arena_labels=...` narrows an arena run. Don't narrow an arena on a
  SHA whose full arena you will publish: its `arena.tsv` lands at the same path.
- The anchored arena (`submit-arena-anchor`, `arena_anchor` in
  `config/defaults.yaml`) times arms on `wgs-20M`, each job with the anchor release
  run between them. Only ratios to the anchor compare across its jobs, never raw
  walls; nothing computes those ratios yet. Upload the reads once with `upload-data
  --what wgs-20M`, and run it with `--dry-run` first: it prints each job's expected
  length and cost. It needs the five-host arena queues: one host at a time, the m8g
  backfill outlasts the coordinator's 12 h limit.
- Anchored arena results are keyed by campaign, and a job whose results exist is
  skipped, so a new measurement needs a new `--campaign`. A job that stopped early
  still counts as done to Snakemake: `aws s3 sync
  s3://<bucket>/arena-anchor/<anchor>/<sample>/<campaign>/ <dir>/<campaign>/ --exclude
  '*.tar.gz'`, then pass `--resume-from <dir>`. A new ladder release needs no entry in
  `config/arena_anchor_estimates.yaml` (it gets the newest one's time), but add one
  when its speed is known.
- Count read pairs from the FASTQ, not `samtools view -c -f 64`, which
  supplementary alignments inflate.
- `aws batch list-jobs --query '... sort_by(@, &stoppedAt)'` fails on running
  jobs (null `stoppedAt`); filter them out first.
- Spot `InsufficientInstanceCapacity` is per AZ; try other subnets.

## Comparison and tag policy

The policy itself is in `README.md` ("Aux-tag comparison"). Things that are easy
to get wrong when changing it:

- Excuse a known-absent tag from the dead-entry audit (`--absent-ok-tag`, via
  `METH_UNEMITTED_TAGS` / `METH_CONDITIONAL_TAGS` / `MATE_ONLY_TAGS`), never by
  removing it from `ignore_tags`. Removing it makes the tag strict, so a later
  upstream fix that starts emitting it craters the score.
- `vs_default` compares two presets of one binary, not two builds; don't reason
  about it by analogy to `vs_golden` / `vs_x86`. Comparing two presets needs its
  own measurement (`tag-census` works offline on existing BAMs).
- Derive per-sample tag facts from `layout` / `is_meth` (`METH_EXTRA_TAGS` next
  to `COMPARE_KINDS` in `workflow_config.py`), not per-sample YAML.
- In the default sweep and `fast` targets, only 16 samples (33 sample/kind
  pairs) reach compare-bams; `sim-*` truth
  samples are graded by holodeck instead. Don't size tag work off
  `config/samples.yaml`.
- `pa` and non-meth `RG` are deliberately left out of `expect_tags`, pinned by
  `test_known_but_unemitted_tags_are_deliberately_not_allowlisted`.
- Meth correctness gates on sim truth (Gate #1b, `docs/RELEASE.md`); meth
  relocation against bwameth is report-only via `gating: false`. Prefer
  `gating: false` to deleting a registry entry or zeroing its budget.

## Measurement

A cross-SHA "regression" on Batch may be substrate noise: non-overlapping rep
ranges within one run say nothing about cross-run, cross-host variance. Before
filing a perf issue against bwa-mem3, reproduce on a bare-metal EC2 host with the
binary extracted from the bench's ECR image, interleaving A/B runs after
discarded warmups. c7i / m7i spot pools are much noisier than other archs; use
5+ reps there. Details and the eras of historical data with known artifacts are
in `docs/measurement-notes.md`.

## Local mirror

`sync-local [--what references,data|all]` mirrors the bucket to
`bwa_mem3_bench.LOCAL_MIRROR_ROOT` (override with
`BWA_MEM3_BENCH_LOCAL_MIRROR`).
