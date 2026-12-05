# CLAUDE.md

Guidance for Claude Code working in `bwa-mem3-bench`.

## Project

This repo benchmarks **bwa-mem3** — the next-generation bwa-mem2 successor
in development at [fg-labs/bwa-mem3](https://github.com/fg-labs/bwa-mem3) —
against upstream `bwa-mem2/bwa-mem2 v2.2.1`. See `README.md` for the public
design overview and `docs/data-setup.md` for input data sources.

## Repo conventions

- **Python** — Fulcrum style, 100-char lines, ruff + mypy strict, defopt for
  CLI tools. `pixi run check` must pass.
- **Rust** — latest stable pinned via `rust-toolchain.toml`, `forbid(unsafe_code)`
  at the workspace level, `cargo clippy --all-features --all-targets -- -D warnings`
  and `cargo fmt` must pass.
- **Commits** — conventional commits (`feat:`, `fix:`, `refactor:`, `docs:`,
  `test:`, `chore:`, `ci:`). No AI attribution. Stage files by explicit path
  (no `git add -A`).
- **Branches** — short, kebab-case, descriptive (e.g. `fix-coordinator-timeout`).
- **GitHub Actions** — pin by commit SHA with a version comment.

## Running a benchmark end-to-end

For blessing a release specifically, `docs/RELEASE.md` is the authoritative
runbook (and `cli bless-release` runs its preflight); the steps below are the
general benchmark flow.

All commands are `pixi run python -m bwa_mem3_bench.cli <subcommand>`.

1. **Deploy infrastructure (once)**: `cd cdk && cdk deploy --all`.
2. **Upload inputs (once per sample)**: `upload-data --what all` — references +
   fastqs to `s3://<your-bucket>/{references,data}/`. See `docs/data-setup.md`
   for how to obtain the inputs.
3. **Render the AWS Batch profile** (once per checkout, or whenever
   `cdk/outputs.json` changes): `pixi run render-profile`. Reads the rendered
   ECR URI / bucket / region from `cdk/outputs.json` (or env vars) and writes
   `workflow/profiles/aws-batch/config.yaml` (gitignored).
4. **Build + push image**: `build --fg-labs-sha <sha> --image-name <ecr-uri>
   --push`. **Always required** when `workflow/`, `config/`, `docker/`,
   `docs/release-allowances.yaml`, or the `bwa_mem3_bench` package changes —
   those are `COPY`ed into the image. The ledger is read at parse time by the
   arena's ladder guard, so a ledger-only alias edit still needs a rebuild.
   This builds `FROM` the base image (see below), which must already be pushed.
   **Plus one push per host-locked variant `config/archs.yaml` routes an arch
   to** — today `build ... --baseline-arch neoverse-v2 --push`, the
   `<sha>-neoverse-v2` image c8g/c8g64 pull (c8g is the `core_arch`, so this is
   nearly every submit). The CI `build-image` workflow does both; `cli
   bless-release` lists the variants from config.
4b. **Build + push the BASE image** (`build-base --image-name <ecr-uri> --push`)
   — only after bumping a pin in `docker/build-arg-defaults.env` or editing
   `docker/Dockerfile.base`. The base carries the clang toolchain, the Rust
   toolchains, the upstream bwa-mem2 build and the pinned cargo tools
   (tricord/holodeck/fgumi/tachyon): everything `FG_LABS_SHA` does not
   invalidate. Its tag is content-addressed over the recipe plus those pins
   (`bwa_mem3_bench/base_image.py`), so a bump publishes a NEW tag and leaves
   older images rebuildable. It lives in its own ECR repo (`<ecr-uri>-base`)
   because the benchmark repo's lifecycle rule keeps only the last 30 tagged
   images and would eventually reap a rarely-rebuilt base.

   **A `docker-container` builder cannot see a locally-`--load`ed base.** It
   runs in its own container with its own image store, so `FROM ${BASE_IMAGE}`
   becomes a registry pull and fails with `pull access denied ...
   insufficient_scope` — which reads like an ECR auth problem and is not one.
   For the normal flow this never bites, because the base is pushed. To test
   the two-stage build entirely locally, run both halves on a `docker`-driver
   builder (`BUILDX_BUILDER=desktop-linux`), accepting that the GC ceiling in
   `docker/buildkitd.toml` binds only to the `docker-container` driver and so
   does not apply there. Measured on an M-series Mac, arm64, `--load` on both:
   base **290 s** (arm64 skips the upstream bwa-mem2 build), per-SHA **92 s**.
4c. **Or build in CI instead of on your laptop — the normal path.** Run the
   `build-image` workflow (`gh workflow run build-image.yml -f target=per-sha
   -f fg_labs_sha=<sha>`, or `-f target=base`). It builds `linux/amd64` on
   `ubuntu-24.04` and `linux/arm64` on `ubuntu-24.04-arm`, so **neither half is
   emulated** and your machine does nothing. Building both locally would run the
   amd64 half under QEMU: 5-15× slower for a C++ compile, and it saturates the
   laptop while it does it.

   The two architectures are on different machines and so cannot be one buildx
   invocation. Each leg pushes `<tag>-amd64` / `<tag>-arm64` and a `join` job
   assembles them with `docker buildx imagetools create` (metadata only, no
   layers copied), applying `:latest` to the finished manifest list. `cli build
   --arch-tag` is what suffixes a leg's tag, and it *refuses* an arch that
   disagrees with `--platforms` — joining a mislabelled leg would advertise an
   arm64 image as `linux/amd64`, which is green everywhere and then dies on a
   worker with an exec-format error.

   **The per-arch tags stay in ECR on purpose.** The manifest list references
   those images, and lifecycle rule 1 expires *untagged* images after 7 days, so
   untagging them post-join would break every image a week later. That is why
   retention on the benchmark repo is 120 tagged images, not 30: 4 tags per SHA
   (the manifest list, `-amd64`, `-arm64`, and the Graviton4 `-neoverse-v2`
   variant built by the `build-tuned` job).

   **Credentials: there are none.** The workflow assumes
   `bwa-mem3-bench-image-build-role` via OIDC — GitHub mints a short-lived token
   describing the job, AWS verifies it and returns ~1-hour credentials. Nothing
   lives in repository secrets. The CDK storage stack declares the account's
   GitHub OIDC provider (with `RemovalPolicy.RETAIN`, since it is an
   account-level singleton other projects may rely on), so `cdk deploy` creates
   it — do NOT also create one by hand, which makes the deploy fail with
   `EntityAlreadyExists`. One setup step after deploying:
   `gh variable set AWS_IMAGE_BUILD_ROLE_ARN --body <ImageBuildRoleArn from cdk outputs>`

   The role's trust policy pins the subject to
   `repo:fg-labs/bwa-mem3-bench:environment:image-build`, and the `build` and
   `join` jobs declare `environment: image-build`. **Do not loosen that**, and do
   not remove the environment's required reviewers — this repo is public and the
   role can push to ECR (which the fleet then *executes*), so the approval gate is
   what an environment scope leans on in place of a branch pin. A wildcarded repo
   or an `aud`-only condition would let any repository on GitHub assume the role;
   a fork PR cannot match either form, since its subject ends `:pull_request`.

   **This is why you can test from a PR branch.** `gh workflow run
   build-image.yml --ref my-branch` runs the workflow as written on that branch
   and pauses before the credentialed jobs until the reviewer approves. With the
   older `ref:refs/heads/main` pin, STS refused any branch outright and the
   credentialed half could only be exercised after merging.

   **Approving from the CLI.** No UI trip needed — a required reviewer can
   approve the gate with `gh api`:

   ```bash
   RUN=<run-id>
   ENV_ID=$(gh api repos/fg-labs/bwa-mem3-bench/actions/runs/$RUN/pending_deployments \
       -q '.[] | select(.environment.name == "image-build") | .environment.id')
   gh api -X POST repos/fg-labs/bwa-mem3-bench/actions/runs/$RUN/pending_deployments \
       -F "environment_ids[]=$ENV_ID" -f state=approved -f comment="<why>"
   ```

   One approval releases every job waiting on the gate at that moment
   (`build` × 2 + `build-tuned`). `join` declares the same environment but
   only queues after the builds finish, so expect to approve a second time —
   check `pending_deployments` again once the builds go green.

   **If one architecture fails, prefer "Re-run failed jobs".** The two targets
   fail differently: base tags are IMMUTABLE so re-running a leg that already
   pushed errors out (loud, safe), whereas the benchmark repo is MUTABLE — it
   must be, since the coordinator resolves `:latest` — so a `per-sha` re-run
   silently overwrites. Same inputs rebuild the same source, so the image is
   equivalent, but a `<sha>` tag is not proof it was built exactly once.

   **Untrusted inputs never reach a shell by interpolation.** `fg_labs_sha` is
   validated as 40 hex chars in `prepare` (the job with no credentials) *and* in
   `sha_image_tag()`, and every `${{ }}` value is passed via `env:` and read as a
   shell variable. This matters because `FG_LABS_SHA` becomes a `--build-arg`
   that `docker/Dockerfile` expands into a `git checkout`, and the credentialed
   jobs hold an ECR token valid for **12 hours** — longer than the role session,
   so exfiltration is the risk that bounds the design, not session length.
   `make_target` is a `choice`, not free text, for the same reason: the Python
   allowlist in `build()` runs long after the shell has seen the value.

4d. **Verify the push settled before submitting.** Do NOT go straight from
   `build --push` to `submit`. Workers pull by tag and cache per host, so a
   coordinator submitted while ECR's tag pointer is still propagating runs the
   PREVIOUS image and fails in ways that look unrelated to the build. Match the
   digest ECR reports against the one buildx printed at the end of the push:

   ```bash
   aws ecr describe-images --repository-name bwa-mem3-bench \
       --image-ids imageTag=<sha> --query 'imageDetails[].imageDigest' --output text
   ```

   Run the same check, against the digest that push printed, for each
   `<tag>-<baseline_arch>` variant routed in `config/archs.yaml` (today
   `<sha>-neoverse-v2`) before any submit that includes an arch routed to it —
   c8g/c8g64 pull the core-tuned variant, not `<sha>`. `<tag>` carries any
   `-<make_target>` suffix: an LTO run pulls `<sha>-lto-build-neoverse-v2`.

   A "background build completed exit 0" notification is not a push-settled
   signal. The CI workflow's `join` step verifies the manifest list carries both
   architectures, which is a different check — it says the list is well-formed,
   not that the tag has propagated to the workers' view.
5. **Submit coordinator**: `submit --fg-labs-sha <sha> --target smoke|all`.
   The coordinator is itself a Batch job (queue `bwa-mem3-bench-coordinator`,
   instance type `c6a.large`/`c6a.xlarge`); it runs snakemake and submits
   per-rule worker jobs to arch-specific queues.
6. **Watch**: `watch` (live), or poll via `aws jobs` / `aws logs <id>`.
7. **Collect + ingest**: `collect --fg-labs-sha <sha>` pulls `runs/<sha>/`
   from S3 and populates `benchmark.db` (SQLite).
8. **Promote baseline/golden** (when blessing): `bless-baseline`, `bless-golden`.
9. **Report**: `bench summary`, `bench regression`, `bench full-report`.

## AWS ops quick reference

- `aws jobs` — active coordinator + worker jobs.
- `aws describe <job-id>` — details for one job.
- `aws logs <job-id>` — CloudWatch logs for the coordinator or any worker.
- `aws kill <job-id>` / `aws kill-all` — terminate; `kill-all` also terminates
  child workers submitted by a running coordinator.
- `aws cost` — approximate spot spend per run.
- `aws cleanup` — deregister orphaned `snakejob-def-*` job definitions.
- `aws cleanup-s3` — delete large `aligned.bam`s from old `runs/<sha>/` trees,
  keeping the `--keep-latest N` most-recent runs and every blessed-golden SHA
  (`golden/fg-labs-<sha>/`). Preserves the small per-run artifacts `collect`
  ingests and the `baseline/`/`minibwa/` caches. `--workflow-sources` also drops
  the root `snakemake-workflow-sources.*.tar.xz` bundles. Safe by default
  (preview unless `--force`); refuses to delete while any project job is active.
  It is the only thing that deletes run BAMs: the bucket lifecycle moves run
  objects over 100 MiB to Glacier IR after 30 days (smaller BAMs and indexes stay
  in Intelligent-Tiering) but never expires them, so run it after each bless.

## Queue routing

- Each arch has a dedicated Batch queue `bwa-mem3-bench-<arch>` wired to a
  compute environment with `instance_type` from `config/archs.yaml`.
- Rules pick their queue via `resources.batch_queue = CONFIG.archs[arch].batch_queue`.
- Our fork of `snakemake-executor-plugin-aws-batch` (see below) reads that
  resource. Upstream ignores it and sends every job to the profile default.

## Arch-specific baseline support

- `BASELINE_ARCHS` in `workflow/Snakefile` = archs with `platform: linux/amd64`.
- Upstream `bwa-mem2 v2.2.1` has no ARM SIMD, so `align_baseline` and
  `compare_vs_baseline` only run on x86 archs. Arm archs run fg-labs only.
- The `smoke` rule is pinned to `c6a` (cheapest x86) because it needs baseline.

## Docker image caveats

- `--provenance=false` on `docker buildx build` — OCI attestations confuse the
  ECS agent on Graviton and it ends up pulling the wrong-arch variant.
- **No `ENTRYPOINT`** — snakemake-registered worker jobs run
  `/bin/bash -c "..."`; an `ENTRYPOINT ["/bin/bash"]` would make that
  `/bin/bash /bin/bash -c ...` and bash can't exec itself as a script.
- `python` → `python3` symlink required; Debian only ships `python3`.
- `snakemake-storage-plugin-s3==0.3.1` is the last PyPI version whose
  metadata is compatible with snakemake 8.x. Newer requires
  `snakemake-interface-storage-plugins>=4.2.3` which needs snakemake 9.
- `aws-batch-task-timeout: 7200` in the profile — plugin default is 300 s
  which kills real alignments.

## Our `snakemake-executor-plugin-aws-batch` fork

Lives at <https://github.com/nh13/snakemake-executor-plugin-aws-batch>.
Pinned in `docker/Dockerfile` and `pixi.toml` by SHA — the SAME SHA in both
(`tests/test_workflow_config.py` fails otherwise), so a local dry-run exercises
the executor the coordinator image runs. Carries four
non-upstream changes:
1. `resources.batch_queue` per-rule queue override.
2. `auto_deploy_default_storage_provider=False` — we install the storage
   plugin in the image instead of on every worker.
3. `resources.shared_memory_size_mb` → `linuxParameters.sharedMemorySize`
   on the worker job definition. Needed for `bwa-mem2 shm` to stage the
   in-memory index in /dev/shm (default 64 MB is too small).
4. `resources.aws_batch_container_image` per-rule image override →
   SubmitJob's `containerProperties.image`. Used by per-arch image selection
   (see next section); falls back to the profile's `container-image` when
   unset. (The pre-#110 pin read `resources.container_image` instead; no
   pinned build reads that key now, and a test forbids it in the rules.)
Bump the pin when we add more fixes.

## Per-rule (per-arch) image selection

Each Batch worker job can pull a different ECR image, derived per-arch
from `arch.baseline_arch` in `config/archs.yaml`:

- `Arch.image_uri(ecr_repo_uri, fg_labs_sha)` returns `<ECR>:<sha>` when
  `baseline_arch == ""` (portable manifest list) or
  `<ECR>:<sha>-<baseline_arch>` otherwise (host-locked variant).
- `workflow/Snakefile` exposes a thin `image_for_arch(arch_name)` helper
  bound to `FG_LABS_SHA` + `aws_config.load().ecr_repo_uri`.
- Every arch-routed worker rule under `workflow/rules/` sets
  `resources.aws_batch_container_image = lambda wc: image_for_arch(wc.arch)`.
  The executor silently falls back to the profile's default image when it is
  unset, so `tests/test_workflow_config.py` requires it on every rule routed
  by `batch_queue_for` / `arena_queue_for`.
- **From #110 (2026-09-17) until that fix, per-arch images were silently
  ignored.** The rules set `resources.container_image`, but the executor #110
  pinned reads only `aws_batch_container_image`, so every worker pulled the
  profile's `:latest` whatever `fg_labs_sha`, `image_tag` or `baseline_arch`
  said. A run in that window measured whichever build `:latest` held, and c8g
  never ran the `neoverse-v2` variant. Check a run's image before trusting it.
- The plumbing is wired and tested but **every x86 arch is currently parked
  at `baseline_arch=""`** — empirical data on this workload shows the
  fg-labs/bwa-mem3 `BASELINE_ARCH=avx512bw` build is consistently
  slower on Zen 4 (c7a +12-17%) and only mixed/wash on Sapphire Rapids
  (c7i / m7i), against PR #84's claimed +10-15% gain. The fg-labs/bwa-mem3
  AVX-512 baseline-build Phase C benchmarking has the full numbers + likely
  root causes.
- Build side: `cli build --baseline-arch <tier>` produces the matching
  ECR tag (`<sha>-<tier>`). When upstream lands an AVX-512 fix, flip
  the relevant arch's `baseline_arch` field, build that variant via
  `cli build --baseline-arch avx512bw --push`, re-submit. No further
  workflow / plugin changes needed.
- **Graviton4 (c8g, c8g64) is NOT parked**: `baseline_arch: neoverse-v2`, a key
  of `ARM_CPU_TUNINGS` in `workflow_config.py`. `cli build --baseline-arch
  neoverse-v2` builds linux/arm64 only with the fg-labs Makefile's
  `ARM_CPU=neoverse-v2 ARM_CACHE_LINE=64` and pushes `<sha>-neoverse-v2`; the
  CI `build-tuned` job does this on every `per-sha` build. A submit whose SHA
  lacks that tag fails at image pull on c8g — for an fg-labs SHA older than
  v0.10.0 (which cannot build it), submit with `--portable-images`, which makes
  every arch pull `<sha>` for that run. Measurements record which build ran
  them (`meta.json` / `trials.image_variant`, baked into the image): `collect`
  refuses a cell whose reps mix variants (re-run it with `--forcerun`, or pass
  `--ingest-mixed-variants`), and the perf gate marks a cell whose variant
  differs from the previous release's `variant_changed` instead of gating it.
  Three traps: (1) `-mcpu=neoverse-v2`
  emits SVE2, which Graviton3 lacks, so c7g stays portable; (2) m8g, though
  Graviton4, stays portable because the arena's historical arms are generic
  builds and tuning only the candidate would skew the release-over-release
  ratio; (3) the Makefile knobs landed in fg-labs v0.10.0, and the Dockerfile
  refuses a tuned build of an older SHA rather than silently shipping a generic
  binary under the tuned tag. The Docker ARGs are `TUNE_ARM_CPU` /
  `TUNE_ARM_CACHE_LINE`, NOT the make names: BuildKit exports ARGs into the RUN
  environment, make imports the environment, and an empty `ARM_CACHE_LINE`
  there defeats the Makefile's `?= 128` and fails the portable arm64 build.

## Data locations

- See `docs/data-setup.md` for how to obtain the reference genome and
  benchmark FASTQs and stage them in your own S3 bucket.
- Local S3 mirror (for offline reproducers):
  `sync-local [--what references,data|all]` mirrors the configured S3 bucket
  to the directory at `bwa_mem3_bench.LOCAL_MIRROR_ROOT` (override via the
  `BWA_MEM3_BENCH_LOCAL_MIRROR` env var).

## Gotchas learned the hard way

- **`docker buildx`'s empty `ARG` is set-but-empty, not unset, and that
  silently breaks Makefile `?=` defaults.** Pre-PR #6 the Dockerfile passed
  `BASELINE_ARCH="$BASELINE_ARCH"` to `make` only when non-empty and
  expected upstream's `BASELINE_ARCH ?= avx2` to fire otherwise. It
  didn't — BuildKit exports `ARG BASELINE_ARCH=""` to the RUN shell as
  the env var `BASELINE_ARCH=` (set-empty), GNU make's `?=` only fires
  when unset (not when set-to-empty), so `arch=$(BASELINE_ARCH)`
  resolved to `arch=` and the build fell through every Makefile branch
  to the file-level `-msse … -msse4.1` fallback. Every bench x86 image
  shipped sse41-baselined non-kernel TUs on every AVX2-capable host.
  Per fg-labs/bwa-mem3 PR #95's multi-arch-deployment doc this costs
  10-15 % wall on AVX2 hosts; the bench's empirical multi-rep numbers
  showed -17 to -30 % wall and -22 to -36 % `process_seconds` once
  fixed (PR #6, c.f. `runs/dc7fcfe…/regression.md` vs `runs/ec67b09…`).
  Fix: always pass an explicit non-empty value, e.g.
  `make BASELINE_ARCH="${BASELINE_ARCH:-avx2}"`. The runtime banner
  added in fg-labs/bwa-mem3 PR #95 (`bwa-mem3 version` → `SIMD floor:
  <X> / SIMD runtime: <Y>`) makes this trivially diagnosable going
  forward; grep CloudWatch / `docker run … bwa-mem3 version` and
  compare the two lines. ARM is unaffected — `arch=arm64` is a separate
  Makefile path that doesn't use `BASELINE_ARCH`.
- **The bench built bwa-mem3 WITHOUT LTO from v0.15.1 to the v0.17.0
  candidate, on every arch.** fg-labs/bwa-mem3 #621 (v0.15.1) made the default
  binary link with full LTO, but only when a probe link with `-fuse-ld=lld`
  succeeds; otherwise make prints one `NOTE: building without LTO` and builds a
  non-LTO binary. The base image installed `clang-19` but not `lld-19`, so the
  probe failed in every image and the bench timed a binary the release does not
  ship (the release workflow installs `lld-19` and asserts mode `full`). #621
  measured LTO at -3.1% wall on Zen 4 and -1.7% on Graviton4, so absolute
  bwa-mem3 walls and the vs-comparator ratios drop at the fix, and the v0.15.1 /
  v0.16.0 arena arms (the only ladder releases with an LTO mode) get faster while
  older arms do not. Fixed by installing `lld-${LLVM_VERSION}` and ending every
  bwa-mem3 build (candidate and arena ladder) in `require-lto <make args>`
  (inlined in `docker/Dockerfile.base`), which fails the image build unless the
  Makefile resolved `full`; it no-ops on a pre-#621 Makefile.
  `tests/test_arena_dockerfile.py` pins all three. Like the `BASELINE_ARCH`
  gotcha below, this was invisible: the build succeeded and the binary ran.
- **A "regression" between two bench SHAs may be a bench-substrate
  artifact, not a codegen change.** fg-labs/bwa-mem3#92 hypothesised
  that PR #88's `always_inline` on `FMI_search::backwardExt` regressed
  Zen 3 by +14–19 % on wgs-5M. Phase 0 reproduction with the
  byte-identical binary extracted from the bench's own ECR image,
  run on bare-metal `c6a.4xlarge` with cold I/O, showed flat wall and
  flat CPU between the suspect pair of SHAs — the regression doesn't
  exist outside AWS Batch's spot substrate. Before opening a perf
  issue against fg-labs/bwa-mem3, repro on a bare-metal EC2 host with
  the exact ECR-extracted binary (see "AWS / EC2 Investigation Hosts"
  in user CLAUDE.md). If it doesn't repro there, the bug is in our
  measurement, not in the binary.
- **Never submit a Batch coordinator before the ECR push has fully settled.**
  Workers pull `:latest` at container start and cache it per host; if ECR's
  tag pointer update is still propagating, they'll pull the previous image
  and fail with something that looks unrelated to the build. Verify with
  `aws ecr describe-images --repository-name bwa-mem3-bench
  --image-ids imageTag=latest` and match the `imageDigest` to the digest
  printed at the end of the `docker buildx ... --push` output **before**
  running `submit`. A "background build completed exit 0" notification is
  not a push-settled signal.
- **ECS `:latest` caching has no staleness protection.** Once a worker host
  has pulled `:latest`, it won't re-pull unless the image pull policy is
  explicitly `Always`. If you push a new `:latest` and reuse a warm host,
  it runs the old image. Either terminate Batch EC2 instances between
  builds, or give each build a unique tag and reference that tag in the
  rendered `workflow/profiles/aws-batch/config.yaml`.
- **`rule all` fails the coordinator even with `keep-going: true`** when any
  one sample's outputs can't be produced. Non-failing samples still
  complete successfully and their outputs land in S3 — always grep
  `runs/<sha>/` in S3 before concluding a "FAILED" coordinator was a
  total loss. The FAILED status just means rule all's aggregate input
  set was unsatisfiable at the end.
- **compare-bams does NOT require name-sorted BAMs — only matching record
  order.** `bwa-mem2` emits records in FASTQ input order, so two runs
  over the same FASTQ produce records in the same order. The align rules
  emit unsorted BAM (timed region uncompressed — `--bam=0` for fg-labs,
  `samtools view -u` for baseline/minibwa — then an untimed `samtools view
  -b` compress to the final BAM) and compare-bams walks both streams in
  lockstep. The old `name_sort` rule was pure waste (~15-25% of per-worker
  wall). See `tools/compare-bams/src/template_reader.rs`.
- **`bwa-mem2 index --meth` peaks at ~130 GB RSS / 148 GB virt** on the
  human genome. The doubled C→T/G→A reference (~6.4 GB) drives the FMI
  build memory up. 64 GB and 128 GB hosts both OOM; budget for a 256 GB
  instance (~30 min build). The upstream README's "~10 GB for human
  genome" is the **alignment** memory, not the **index build** peak.
- **bwameth.py invokes literal `bwa-mem2`** from PATH, and the bwa-mem2
  dispatcher then invokes `bwa-mem2.{avx512bw,avx2,avx,sse41}` (no
  `.upstream` suffix). Our Docker image installs the suffixed variants
  only; the Dockerfile creates symlinks `bwa-mem2`, `bwa-mem2.avx2`,
  `bwa-mem2.avx512bw`, etc. → their `.upstream.*` counterparts so both
  the bwameth.py shell-out and the dispatcher's stat() find them.
- **Meth alignment needs `mem_mb >= 48000` and host RAM >= 64 GB.** Loading
  the 20 GB doubled `.bwameth.c2t.bwt.2bit.64` FMI plus the 6 GB packed
  reference into bwa-mem2 pushes peak RSS past 30 GB before mapping even
  starts. Meth samples are pinned to a high-memory arch via
  `_archs_for_sample()` in `workflow/Snakefile`; `_mem_mb_for()` sets the
  Batch cgroup to 48000.
- **Wait for all jobs to reach a terminal state (SUCCEEDED/FAILED) before
  deleting S3 outputs.** `aws batch terminate-job` (and `aws kill-all`)
  send SIGTERM to the container — it does NOT synchronously kill the task.
  A RUNNING meth alignment is a 20-30 min job; once it gets far enough to
  be producing output, it will continue uploading after you've hit kill.
  If you wipe `runs/<sha>/` while a doomed worker is mid-upload, the worker
  will (moments later) write `aligned.bam` into the cleaned prefix, and
  the next coordinator will see that file and skip re-alignment — silently
  serving stale output from a killed run. Before any `aws s3 rm`, poll
  `aws batch list-jobs --job-status {SUBMITTED,PENDING,RUNNABLE,STARTING,RUNNING}`
  across every project queue and wait for zero.
- **`aws kill-all` only kills jobs in queues listed in `bwa_mem3_bench.aws_config`.**
  The `archs` tuple there must stay in sync with the `ARCHS` tuple in
  `cdk/stacks/batch_stack.py`. If you add or rename an arch queue in CDK,
  update both; otherwise `kill-all` will silently skip the new queue.
- **Count pairs from the FASTQ, not from `samtools view -c -f 64` on an
  aligned BAM.** The aligned BAM's first-of-pair count is inflated by
  supplementary alignments — a multi-mapping panel can report far more
  first-of-pair records than the FASTQ has pairs.
- **`vs_default` is a same-*binary* comparison, NOT a same-*behaviour* one —
  do not reason about it by analogy to `vs_golden` / `vs_x86`.** All three
  compare bwa-mem3 against bwa-mem3, but `--fast` prunes the candidate set on
  purpose (`--smem-dedup`, the score-gated chain-extension cap) and
  `--extend-csub` repairs MAPQ. So the tags *describing* that candidate set
  diverge mechanically — on wgs-5M: `XS` 18.8%, `XA` 17.2%, `SA` 39.8%,
  `HN` 7.1% of reads — while carrying no placement information. Tags
  describing the *chosen* alignment (`AS`, `MD`, `NM`, `MC`) stay under 1%.
  Bench #34 originally set `vs_default` to "compare every tag" by analogy to
  the other two same-binary kinds; measuring it showed that costs **+21.8 pp**
  of concordance drift versus +0.42 pp for the shipped policy — wrong by
  ~200×, and it would have buried the MAPQ-stratified placement signal
  `rule fast` exists to produce. Any comparison of two *presets* (rather than
  two builds) needs its own measurement; `tag-census` does it offline against
  BAMs already on disk, no bench run required.
- **`aws cleanup-s3` reaps `aligned.bam` from older `runs/<sha>/` trees, and
  the sample directories still list afterwards.** `aws s3 ls runs/<sha>/`
  shows every sample prefix as though the run were intact; only
  `benchmarks/` and `compare/` survive underneath. Before treating an old run
  as a BAM source, sweep for the *file*:
  `aws s3 ls --recursive s3://<bucket>/runs/ | grep 'aligned\.bam$'`.
  Blessed-golden SHAs are preserved, so they are the reliable place to find
  historical BAMs — e.g. the `*-fast` arms needed for a `vs_default`
  measurement survived only under the v0.7.0 golden `04777b3`.
- **`bwa-mem3 --meth` emitted no `MQ` and no `HN` before fg-labs/bwa-mem3#304.**
  Methylation output goes through a third SAM/BAM writer (`src/meth_bam.cpp`)
  separate from the text-SAM and generic-BAM paths, and that writer simply lacked
  the two `bam_aux_append` calls (fg-labs/bwa-mem3#296, fixed by #304). bwameth
  emits neither and never will. Two consequences for this repo, and they pull in
  **opposite directions** — do not collapse them:
  - On a **pre-#304 build**, `vs_baseline`'s `ignore_tags: [MQ, HN]` is two DEAD
    entries on every meth sample, and `vs_default`'s list is two dead on meth plus
    one on single-end `sbx-1M`. Excused from the guard's dead-entry audit via
    `METH_UNEMITTED_TAGS` / `MATE_ONLY_TAGS`. Keep that exemption while any
    pre-#304 SHA is still benched (old-golden re-runs, bisects); it is merely
    redundant on newer builds, never wrong.
  - On a **post-#304 build**, meth `vs_golden` broke instead: it is strict on
    every tag, so a query that HAS both tags against a golden blessed before #304
    was 100% `query_only` on two tags, on every meth cell — a hard **Gate #2**
    failure (`>= 99.999%`) caused by an upstream *fix*. This was handled by a
    transitional `METH_GOLDEN_TRANSITION_TAGS` constant. **Resolved and gone:**
    the v0.8.0 golden (`4acb0956`) is post-#304, so both sides carry the tags and
    the constant was deleted with the re-bless. meth `vs_golden` is now strict on
    every tag, like every other `vs_golden`. If you ever bless a PRE-#304 SHA
    again, the failure returns and needs the exemption back.
- **Excuse a known-absent ignore entry from the AUDIT, never by removing it from
  `ignore_tags`.** The two look interchangeable and are not. Dropping meth's
  `MQ`/`HN` from the ignore list would make them strict, so once #296 was fixed
  (by #304) bwa-mem3 would start emitting them, bwameth still would not, and meth
  `vs_baseline` would go to ~100% `query_only` on two tags — a cratered score
  caused by an upstream *fix*. `--absent-ok-tag` exempts the check only, so the
  exemption quietly becomes redundant instead of becoming a landmine. This is not
  hypothetical: #304 landed and `vs_baseline` was unaffected precisely because the
  entries stayed on `ignore_tags`. `vs_golden`, which ignores nothing, is what
  needed a new exemption.
- **Derive per-sample tag facts from `layout` / `is_meth`, don't restate them in
  YAML.** There are ~10 meth samples × 3 comparison kinds; declaring the bisulfite
  tag set on each is ~30 places for the one fact to drift. `METH_EXTRA_TAGS` and
  friends live next to `COMPARE_KINDS` and are applied by the resolvers.
- **`sim-*` (truth) samples never run `compare-bams`.** `SWEEP_SAMPLES` filters
  on `not truth and not _is_fast_sample`, and `_accuracy_targets` requests only
  `eval/*.variants.tsv` — no compare JSON. Exactly 16 samples, i.e. 33
  (sample, kind) pairs, reach a compare rule: don't conflate the two counts.
  They are SWEEP_SAMPLES × {vs_baseline, vs_golden, +vs_x86 if non-meth},
  the six `FAST_REAL_BASES` siblings for `vs_default`, and the hard-coded
  targets in `rule fast_smoke` (`workflow/Snakefile`; named rather than cited by
  line, which had already rotted once). Don't size tag-policy or
  concordance work off `config/samples.yaml`'s ~30 samples — most never compare.
- **`--fast` does not change the emitted tag vocabulary.** Measured across all
  six `vs_default` census cells (paired, single-end, meth): the fast arm and its
  default sibling emit an identical tag set. So a `-fast` sample's tag set can be
  derived from its default arm's, which is how `smoke-1M-fast` / `smoke-meth-fast`
  (now `smoke-meth-trim-fast`) are covered despite never having been run.
- **The full tag vocabulary is statically enumerable — use that, not just the
  census.** `grep -ohE 'bam_aux_append\(b, "[A-Za-z][A-Za-z0-9]"' src/*.cpp` plus
  the `kputsn_u("\tXX:` / `ksprintf(str, "\tXX:` forms across bwa-mem3's three
  writers gives `AS HN MC MD MQ NM pa RG SA XA XG XM XR XS`. This catches tags no
  sample happens to trigger: `pa` (ALT-contig scoring, needs a `.alt` file we
  don't ship) and non-meth `RG` (needs `-R`) are emittable but unobserved in all
  46 cells. Both are deliberately left OUT of `expect_tags` so their appearance
  fails loudly. There is no production constant for the pair — nothing in
  production reads one — so the decision is pinned by
  `test_known_but_unemitted_tags_are_deliberately_not_allowlisted` in
  `tests/test_workflow_config.py`.
- **Spot capacity varies per AZ.** `InsufficientInstanceCapacity` on
  `ec2 run-instances` → iterate subnets/AZs in your VPC rather than
  retrying in the same AZ.
- **`aws batch list-jobs --query 'jobSummaryList | sort_by(@, &stoppedAt)'`
  fails with "invalid type: None"** when any listed job has a null
  `stoppedAt` (e.g., still running). Filter with `[?stoppedAt!=`null`]`
  before sorting, or skip the sort.
- **Sapphire Rapids (c7i, m7i) spot pools are ~10-15× noisier than other
  archs.** Across 56 (run × sample) cells with 3+ reps each, median
  wall-time CV is c6a 1.4%, c7a 0.8%, c7g 0.8%, c8g 0.9%, c7i 11.1%,
  m7i 11.5%. Within the same coordinator run, m7i can swing ±20-40%
  rep-to-rep on the same input; c7i swings ±10-15%. Implication: if
  you need confident m7i / c7i numbers (e.g. cross-SHA regression
  detection), bump `--reps` to 5 or higher; 3 reps masks 11% CV with
  too few samples. AMD (c6a, c7a) and Graviton (c7g, c8g) at 3 reps
  is fine. Likely cause: AWS spot host quality varies more in those
  pools, plus m7i specifically shows lower mean_load (840 vs 1119-1293
  elsewhere), suggesting it also has worse multi-tenant noise.
  **Correction (2026-07-24):** that "worse multi-tenant noise" reading was
  wrong. The low m7i mean_load was OUR OWN two jobs sharing a host —
  align jobs requested 1 vCPU while running `-t 16`, so Batch packed by
  memory alone and two 28 GB non-meth jobs fit on the 64 GB m7i.4xlarge.
  Caught red-handed in the 394f8f8 sweep: of five wgs-5M/m7i reps, four
  ran at mean_load ~780 (~8 CPUs) and one ran alone at 1521 with LESS
  THAN HALF the wall (104.6 s vs 199-239 s). Meth was immune because its
  48 GB request cannot double-pack. Fixed by the `threads:` directive plus
  `--cores`; see the vCPU-clamping gotcha below.

- **Non-overlapping rep ranges are NOT evidence of a real cross-SHA
  effect.** Rep spread measures variance *within one run, on whatever
  hosts that run happened to get*. A cross-SHA comparison is a cross-RUN,
  cross-HOST comparison made days or weeks apart, and rep ranges say
  nothing about that uncertainty. This misled a whole investigation: c6a
  hic-1M showed 0.7.0 at 25.5-26.1 s and main at 27.2-30.3 s — tight,
  non-overlapping, apparently a solid +7.5% regression. Bare-metal
  reproduction showed main is 2.2-4.5% **faster** at every SIMD tier. The
  Batch delta was substrate, not codegen. Same lesson as the #92 note
  above; it recurs because the tight ranges look so convincing.

- **Reproduce on bare metal with INTERLEAVED runs and discarded warmups.**
  Two traps beyond the #92 protocol. (1) Absolute Batch numbers are not
  comparable to bare metal at all — Batch added ~22% for v0.7.0 and ~36%
  for main on identical binaries. Only within-host deltas mean anything.
  (2) Running all of binary A's reps then all of binary B's lets page-cache
  warming masquerade as a difference: the first series drifted 23.92 ->
  21.13 s while the second sat flat at ~20.5, which would have "proved"
  B faster on ordering alone. Prewarm, discard the first N runs, then
  ALTERNATE A/B within each rep so residual drift hits both equally.

- **The arena's headline ratio must come from PAIRED runs, and its rows before
  2026-11 are a different method.** Until then the arena ran every rep of one
  label back-to-back and only shuffled label order, so all of a label's reps
  shared one moment of host state. The 0a65bec mock bless exposed it: on m8a the
  candidate's three reps all ran with 1.4-1.9 GiB of heap on 4 KB pages (BSW
  ~17% slower), while the same binary's pin probe on the same host measured
  PROCESS() 16.80 s against 18.27-18.76 s, so the reported 1.02x vs v0.15.1 was
  a position effect. The arena now runs index-family blocks of paired ROUNDS
  (`arena_arms.build_schedule`): candidate and prior release back-to-back every
  round with alternating lead, `vs_prior_release` the lead-balanced median of
  per-round ratios (with an odd round count a plain median sides with whichever
  arm led more often), cold rounds dropped, `inconclusive` below 3 clean rounds
  or above 5% spread. It also switched every
  bwa-mem3 arm to native `--bam=0` (it had been paying SAM formatting, 5.5 of
  18.7 s PROCESS() on m8a), so absolute arena walls and the vs-bwa / vs-minibwa
  ratios jump at that boundary without any code change. Rows from before carry
  NULL `block` and render as `unpaired`. `--config arena_labels=a,b,...`
  narrows a run (e.g. to two releases), stages only the index families the
  remaining arms read (the stock plain `.fasta` is always staged, as
  `{input.ref[0]}`), skips the pin probe when no candidate arm is left, and
  leaves `runs/NARROWED-arena_labels.txt` in the job's profile tarball. Never narrow an arena on a SHA whose full arena you will publish:
  its `arena.tsv` lands at the same path. Stock-ladder links run
  `context_reps` (2) rounds, below the report's 3-clean-round floor, so they are
  noted `context` by design. Every arm's output goes through `| cat > file`,
  never htslib straight to a file: htslib's `bgzf_close` fdatasync()s a regular file, and bwa-mem3's
  default single-threaded BGZF writer defers the whole ~3.5 GB sync to close
  (~6 s idle on a 500 MB/s gp3 volume, which made native BAM look 25% SLOWER
  than SAM via `samtools -@4`, whose threaded writer syncs during the run).
  The sweep (`align_fg_labs`) and thread-scaling ladder (`align_thread_scaling`)
  now write `--bam=0 -o - | cat > file` too. Before that change they wrote
  `-o file`, so their WALL times from earlier runs carry the fsync tail (a step
  down in wall at the boundary with no code change); their PROCESS()-based
  metrics never did. Compare wall across that boundary only on PROCESS().
  The SAM-emitting upstream arms (`align_baseline` both branches,
  `align_minibwa`, `align_bwa`) pipe `samtools view -u -o -` through `cat` the
  same way, but they are cached by tool version (`baseline/bwa-mem2-<tag>/`,
  `minibwa/<sha>/`, `bwa/<ver>/`): cached reps keep the old writer, so
  `wall_speedup` / `minibwa_speedup` mix the two methods until those reps are
  re-aligned (`submit --forcerun align_baseline ...`). The release perf gate
  reads wall only, so the first bless after this change gates sync-free
  candidate walls against a previous release's walls that include it.

- **Snakemake silently clamps `threads`, and `--dry-run` will not show
  it.** Our executor fork derives a Batch job's VCPU from `threads`
  (`vcpu = max(1, job.threads ...)`), so anything that shrinks `threads`
  shrinks the vCPU reservation and lets Batch over-pack hosts. THREE
  independent clamps: (a) `threads` declared as `params.threads` is
  invisible to the executor entirely (VCPU=1); (b) `--cores`, which when
  OMITTED defaults to the coordinator's own core count — a c6a.large, so
  every 16-thread alignment was submitted as **VCPU=2**; (c) `--jobs`,
  which capped the scaling ladder's `threads: 64` at 50. None of this is
  visible to `--dry-run`, which prints the unclamped rule value: a 12-core
  laptop reported `threads: 16` for the rule a real submission turned into
  VCPU=2. **Only a submitted job reveals the true reservation** — check
  `describe-jobs ... container.resourceRequirements` after any change that
  touches threads, cores, or jobs. `tests/test_thread_packing.py` pins all
  three invariants.

- **`emit_meta` recorded nothing for the project's entire history.** It
  issued a tokenless IMDSv1 GET; AL2023 enforces IMDSv2, and `curl -s`
  ignores HTTP status and exits 0, so the `|| echo local` fallback never
  fired and an empty string was written. Every `meta.json` before
  2026-07-24 has `instance_type: ""` / `availability_zone: ""`, which is
  exactly why the c6a investigation above could not be settled by
  attribution. Fixed with an IMDSv2 token PUT, `curl -sf`, a captured
  `instance-id`, and `HttpPutResponseHopLimit=2` on the launch template
  (a container sits one hop further from IMDS than the host, so the token
  PUT is dropped at the default limit of 1). Metadata still degrades to
  `unknown` rather than failing the job — which is why this went unnoticed
  so long, so verify a real worker's `meta.json` after touching it.

- **bwa-mem3's FASTQ reader does not scale — but it is overlapped, so it does
  NOT inflate `PROCESS()`.** `src/fast_reader.c` is a single-threaded
  decompress+parse loop, and it measures dead flat: **7.27 / 7.12 / 7.25 s at
  t=16 / 32 / 64** (c8g.16xlarge, wgs-5M, bare metal, index pinned in
  /dev/shm, 2 reps, spread <0.1 %). Only 0.12 s of that is disk wait with a
  warm page cache — it is CPU work, not IO. The tempting conclusion, that a
  flat 7 s inside a 25 s `PROCESS()` at t=64 makes the efficiency number
  meaningless, is **wrong**: bwa-mem3 runs a 3-step read/process/write
  pipeline with 3 workers, so reading overlaps compute and is not additive.
  The compute step scales 92.65 -> 46.51 -> 24.21 s, and only ~1.6 s of
  read+write is left unhidden as fill/drain at t=64 — reading is ~6 % of
  `PROCESS()`, not ~50 %. Core utilization inside the compute step is
  98.8 / 98.1 / 95.6 %, and kernel time scales 48.30 -> 12.67 s (95.3 %),
  independently corroborating that the efficiency dip at 64 threads is real
  compute-side loss rather than an IO artifact. Two caveats that ARE real:
  (a) `PROCESS()`-based efficiency understates pure kernel scaling by ~5 pp at
  t=64 (90.5 % vs 95.3 % over 16->64) because of that flat fill/drain, so call
  it pipeline efficiency, never kernel efficiency; (b) the flat read stage
  becomes binding once the compute step falls below it, extrapolating to
  **t ~ 256** — re-measure the phase breakdown before extending the ladder
  past ~128 threads. Note also that the 256 M-base chunk cap engages at
  t >= 26, so t=32 and t=64 use identical chunking (identical output bytes)
  while t=16 differs — expected, per the cap's comment in `fastmap.cpp`.
  **That last sentence has a shelf life:** fg-labs/bwa-mem3#298 makes the cap
  opt-in, because capping re-partitions the input and so silently diverges from
  bwa/bwa-mem2 for every `-t >= 26`. Once it lands, t=32 and t=64 get *different*
  chunking again and their outputs stop matching each other.

- **The "overhead outside `process()`" does NOT grow with thread count — that
  was a cold-cache artifact, and its mechanism is now known.** An earlier
  measurement recorded it growing 1.70 s at t=16 to 3.80 s at t=64 and concluded
  the thread-scaling gate was structurally blind to the largest source of wall
  inefficiency. Re-measured on c8g.16xlarge with the index page cache explicitly
  warmed (2 reps, spread <=0.02 s), the term is **flat at ~1.35 s** across a 4x
  thread sweep: 1.33 / 1.38 / 1.35 s at t=16 / 32 / 64. It decomposes as ~1.00 s
  of `sleep(1)` in bwa-mem3's `main()` (TSC calibration; fixed by
  fg-labs/bwa-mem3#295), ~0.25 s of warm index load, and ~0.10 s of everything
  else. Post-`main` teardown measures **0.000 s** — the "address-space teardown"
  hypothesis was wrong. Corrected loss budget for 16->64: **79 % of the scaling
  loss is INSIDE `PROCESS()`** and only ~21 % is the flat serial term, inverting
  the earlier table. So Gate #3 is *not* blind to the bulk of the loss.
  Mechanism of the original error: a cold index read costs 11.09 s versus 0.25 s
  warm, so even a fraction of one leaking into a rung fabricates growth that
  looks thread-dependent. **Warm the index page cache explicitly before any
  bare-metal timing of this term**, and prefer the binary's own
  `Time taken for main_mem function` / `Index read time` lines over inferring it
  from wall minus `PROCESS()`.

- **Meth correctness is gated on sim truth (Gate #1b), not on bwameth.** From
  bwa-mem3 v0.17.0, fg-labs/bwa-mem3#756 made `--meth-scoring genomic` the
  default. On `sim-meth-place` it is more accurate (mismapped at MAPQ >= 20:
  203 -> 84 per 10^6 reads at v0.16.0 `0a65bec1` vs the v0.17.0 candidate
  `1eaeb8ee`) yet relocates ~0.8% of confident reads against bwameth, which
  scores like the old collapsed default. So `FG-METH-DIVERGENCE` is now
  `gating: false`: Gate #1 shows the meth relocation rows labeled `report-only`
  and never fails on them. Gate #1b (`report/meth_accuracy_gate.py`) does the
  gating instead: every `truth` + `is_meth` cell graded in both releases must be
  no worse than `--prev` on mismapped-at-MAPQ>=20 ppm (2% + 1 ppm tolerance) and
  correct-at-MAPQ>=20 % (0.02 pp), bounds inclusive. Each release's median is
  over its own graded reps, restricted to its trial reps when the cell has
  trials. Scope comes from the config flags, not names. A graded cell the prior
  never RAN is shown as `new_only` and not compared; `new_only` trusts the
  prior's ingested trials as its inventory, as Gate #2 trusts the golden's. It
  fails closed on: any candidate trial rep without a grade (new cells
  included); a compared cell's prior rep without a grade; a cell the prior
  graded that the candidate did not, or ran but did not grade; a rep that
  graded fewer reads than the cell's fullest readable grade (holodeck counts only the
  records the aligner emitted, so dropped reads leave a smaller, self-consistent
  table); and an unreadable table (zero total, bins not summing to `ALL`, or
  malformed), which fails under a verdict naming the side at fault --
  `candidate_unreadable` / `prior_unreadable` / `both_unreadable` -- so a bad
  prior table is never read as the candidate regressing. A candidate with NO
  graded truth meth cell fails when `--golden-ref-sha` is given (a bless, the
  same signal Gate #2 uses to expect data) and is "not evaluated" otherwise (the
  `rule all` sweep). So a sweep checked WITH `--golden-ref-sha` fails Gate #1b
  by design: drop the flag, or run the accuracy target too.
  Prefer `gating: false` over deleting a registry entry or zeroing its budget:
  the number stays visible. A row is report-only only when every entry applying
  to it ON ITS SELECTED METRIC says `gating: false`; one gating entry on that
  metric keeps it gated (budgets on the metric are summed as usual), while an
  entry on the other metric has no say.
- **The first Gate #1b comparison spans #756.** The v0.16.0 bare `--meth` sim
  arms (`sim-meth-place`, `sim-meth-vars`, their `-fast` siblings) ran collapsed
  scoring; the v0.17.0 candidate's run genomic, and its bare arm is
  record-identical to its `-genomic` sibling. The gate passes that bless because
  genomic is better, not because the two arms measure the same configuration.
  Expect the bare and `-genomic` rows to read identically from v0.17.0 on.
- **The real meth samples are UMI-trimmed and renamed from v0.17.0.** The
  Twist EM-seq FASTQs carry a 7 bp inline UMI + spacer at the 5' end of both
  reads; untrimmed, collapsed scoring force-aligned it and genomic soft-clips it
  (53% of reads clip 5-7 bp), inflating every meth comparison. The active
  samples are `meth-twist-emseq-trim-5M`, `smoke-meth-trim` and their `-fast`
  siblings (`DataSource.trim_5p=7`, S3 `...-trim7/` prefixes). The old
  `meth-twist-emseq-5M` / `smoke-meth` DataSources stay for reproducing old
  releases, and the registry still lists them with the same relocation metric
  and budget, so a historical run is scored on the same number -- but that row
  is now report-only, so an over-budget legacy cell that used to fail Gate #1
  no longer does. New names, not a new `source` under old names, because the bwameth /
  minibwa caches and the published results key on the sample name. Consequences
  for the first bless on them: Gate #2 has no meth golden (v0.16.0 holds only the
  untrimmed names), and the bwameth and minibwa meth arms realign from scratch.
  Measurements under the two names are not comparable.

## Known issues

- fg-labs bwa-mem3 @ `690914f`: `mem_reg2aln` assertion on `avx512bw` variant
  (`src/bwamem.cpp:1795`). Affects c7a/c7i; c6a/c7g/c8g are fine. Tracked at
  fg-labs/bwa-mem3#25.
- **c6a / AVX2 MAPQ regression**: 4 of 64,763 reads in smoke-1M differ in
  MAPQ between fg-labs (AVX2) and upstream v2.2.1 — same position, same
  CIGAR. Pre-dates PR #26; reproduces on `690914f` too. c7i/c7a/c6a with
  AVX-512 show 100% concordance. Only PR #17 (`fix(mem-sam-pe):` proper-pair
  flag) is known to change alignments, and it changes FLAG not MAPQ.

## Running checks

```bash
pixi run check            # all: rust fmt/clippy/test + python fmt/lint/type/test
pixi run cargo-test       # rust only
pixi run py-test          # python only
```

## minibwa integration (`minibwa-bench`)

Adds [`lh3/minibwa`](https://github.com/lh3/minibwa) to the benchmark suite as
a third aligner — a wall-time-only probe alongside fg-labs bwa-mem3 and the
upstream bwa-mem2 baseline. Produces a defensible minibwa-vs-bwa-mem3 speed
comparison across architectures.

### What's added

- **Submodule**: `vendor/minibwa` pinned at
  `d6d9f87d300908622306382cbe17d5ffd2879d2f` (lh3/minibwa's `minibwa-0.7`
  tagged release, r421). `lh3/minibwa` is public now (it was private when
  this integration was first added). Populate with
  `git submodule update --init`. The canonical SHA also lives in
  `docker/build-arg-defaults.env` (`MINIBWA_SHA`) and is read by
  `bwa_mem3_bench.minibwa_sha()` for cache-path keying and ingest; **keep the
  two in sync** (bump the submodule, then the env file).

  Pinned to the latest TAGGED release deliberately, not master tip: as of
  this bump master carried 3 more commits past `minibwa-0.7`
  (`c42d875a`..`f0e11743`), one of which (`c42d875a`,
  `perf(bwt): prefetch the first backward-extension occ blocks after a
  k-mer lookup`) is a genuine, author-measured perf win (−1.0% WGS / −2.6%
  WES on Graviton4, byte-identical output) — deliberately left out in favor
  of pinning to a released tag over unreleased/less-vetted commits. It
  slightly favors minibwa in our own arena numbers (our comparator is ~1-3%
  slower than current master), which is the conservative direction for any
  "bwa-mem3 now beats minibwa" claim. Revisit if `minibwa-0.8`+ ships.
- **Docker**: builder stage `COPY`s `vendor/minibwa` and `make`s it. Single
  binary `/usr/local/bin/minibwa`; ksw2 uses NEON on arm64 (via `s2n-lite.h`)
  and SSE4.2 on x86 — **minibwa has no AVX path yet** (upstream WIP), so x86
  rows compare SSE4.2-minibwa against AVX2/AVX-512-bwa-mem3. No SIMD `sed`
  patch: the GCC-12 `s2n-lite.h` NEON type mismatch earlier pins needed was
  fixed upstream at this pin.
- **CLI**: `build` takes an optional `--minibwa-sha` (defaults to the
  `build-arg-defaults.env` pin) and fails fast if `vendor/minibwa/Makefile`
  is missing.
- **Index**: minibwa's `Homo_sapiens_assembly38.fasta.{l2b,mbw}` sidecars
  live in `s3://<bucket>/references/hg38/` alongside the bwa-mem2 ones
  (`upload-data --what minibwa-index`, or copied from
  `s3://fg-alignment-indexes/Homo_sapiens_assembly38/`). Format-compatible
  with the pinned SHA; the smoke validates this.
- **Workflow**: `workflow/rules/align_minibwa.smk` defines `align_minibwa`
  (untimed `.l2b`/`.mbw` page-cache prewarm — symmetric with `align_baseline`
  so the timed region excludes index load — then tricord-timed `minibwa map
  ... | samtools view -b`; `map` emits SAM by default since r387). Outputs are
  **cached by minibwa SHA**, not fg-labs SHA: they land under
  `minibwa/<minibwa_sha>/<sample>/<arch>/rep-<r>/` (mirroring the
  `baseline/bwa-mem2-<tag>/` cache), so a re-run for a new fg-labs SHA reuses
  them and **only a `MINIBWA_SHA` bump re-aligns**.
- **Targets**: `rule minibwa_smoke` (smoke-1M × MINIBWA_ARCHS × 1 rep) and
  `rule minibwa` (smoke-1M 1 rep + `{wgs-5M, wes-5M}` × MINIBWA_ARCHS × REPS).
  `MINIBWA_ARCHS` = all archs except `m7i` (meth-only).
- **Ingest + report**: `cli collect` syncs the `minibwa/` prefix and ingests
  `timing.minibwa.tsv` into `benchmark.db` as the `minibwa` tool dimension
  (synthetic SHA `minibwa-<sha>`). `bench speedup --minibwa-sha <sha>` adds
  `minibwa_speedup` (= `fg_labs_s / minibwa_s`, `>1` = minibwa faster) and
  `minibwa_s` columns. c7g is the clean same-ISA comparison (c8g is not: its
  bwa-mem3 is the `neoverse-v2` core-tuned build, minibwa stays generic);
  x86 carries the SSE4.2-vs-AVX ISA-maturity gap.

### Submit recipe

```bash
git submodule update --init                    # populate vendor/minibwa
pixi run python -m bwa_mem3_bench.cli build --fg-labs-sha <fg-sha> \
    --image-name <ecr> --push                  # MINIBWA_SHA defaults to the pin
pixi run python -m bwa_mem3_bench.cli build --fg-labs-sha <fg-sha> \
    --image-name <ecr> --baseline-arch neoverse-v2 --push   # c8g's image
pixi run python -m bwa_mem3_bench.cli submit --fg-labs-sha <fg-sha> --target minibwa_smoke
# then, once the smoke passes:
pixi run python -m bwa_mem3_bench.cli submit --fg-labs-sha <fg-sha> --target minibwa
pixi run python -m bwa_mem3_bench.cli collect --fg-labs-sha <fg-sha>
pixi run python -m bwa_mem3_bench.cli bench speedup --fg-labs-sha <fg-sha> \
    --minibwa-sha d6d9f87d300908622306382cbe17d5ffd2879d2f
```

### Intentionally NOT integrated

- No `compare_*` rule — output equivalency is out of scope (wall time only).
- minibwa meth IS supported (bisulfite `--meth` → `.meth.mbw` BS-seq index in
  `align_minibwa.smk`; the `.meth.mbw` index is staged in S3). It is excluded
  from the default `minibwa` target only because that target's `MINIBWA_ARCHS`
  drops m7i (the meth arch) — but the rule runs meth fine, and the `--fast`
  benchmark's `_fast_minibwa_targets()` runs minibwa on `meth-twist-emseq-trim-5M`
  /m7i (mem bumped to 48 GB for the 12.8 GB `.meth.mbw`). minibwa also runs the
  sim-meth accuracy datasets. Compare meth on **placement + speed + memory
  only** — do NOT frame aligner-emitted methylation calls (XM tags,
  methylation-level Pearson r) as a differentiator: methylation is called
  downstream from the placements (e.g. Biscuit doesn't use aligner XM tags), so
  minibwa emitting no XM tags is not a limitation. Drop that angle going forward.
- No Hi-C / SBX single-end rows in the default `minibwa` target — `wgs-5M` and
  `wes-5M` (standard paired-end) carry the headline cross-arch signal; the
  rule itself handles single-end via `_query_fastqs` if a target adds it.

