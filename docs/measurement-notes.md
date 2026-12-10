# Measurement notes

Findings about how this benchmark measures, and which historical runs carry
known artifacts. `results/methodology.md` describes the current method; this
file is for interpreting deltas and older data.

## Batch deltas are not codegen deltas

- A "regression" between two bench SHAs may be a bench-substrate artifact.
  fg-labs/bwa-mem3#92 hypothesised that an `always_inline` change regressed Zen 3
  by 14-19% on wgs-5M; the byte-identical binary extracted from the bench's ECR
  image, run on bare-metal `c6a.4xlarge` with cold I/O, showed flat wall and CPU
  between the two SHAs. If a regression does not reproduce on bare metal with
  the exact ECR-extracted binary, the problem is in the measurement.
- Non-overlapping rep ranges are not evidence of a cross-SHA effect. Rep spread
  measures variance within one run on whatever hosts it got; a cross-SHA
  comparison is cross-run and cross-host. c6a hic-1M once showed a tight,
  non-overlapping +7.5% regression that bare metal showed to be 2-4.5% faster.
- Bare-metal reproduction: absolute Batch numbers are not comparable to bare
  metal (Batch added ~22-36% on identical binaries); only within-host deltas
  mean anything. Running all of A's reps then all of B's lets page-cache warming
  masquerade as a difference. Prewarm, discard the first runs, then alternate
  A/B within each rep.
- Sapphire Rapids (c7i, m7i) spot pools are about 10x noisier than other archs:
  median wall-time CV c6a 1.4%, c7a 0.8%, c7g 0.8%, c8g 0.9%, c7i 11.1%, m7i
  11.5%. Use 5+ reps for confident numbers there. Part of the m7i noise was our
  own jobs double-packing a host before the `threads:` / `--cores` fix (see the
  thread-clamping note in `CLAUDE.md`).

## Arena pairing

The arena's headline ratio comes from paired rounds
(`arena_arms.build_schedule`): candidate and prior release back-to-back each
round with alternating lead, `vs_prior_release` the lead-balanced median of
per-round ratios, cold rounds dropped, `inconclusive` below 3 clean rounds or
above 5% spread. Stock-ladder links run `context_reps` (2) rounds, below that
floor, so they are labelled `context` by design. Before 2026-11 the arena ran
every rep of one label back-to-back, so all of a label's reps shared one moment
of host state (a mock bless showed a 1.02x ratio that was a position effect).
Those rows have NULL `block` and render as `unpaired`.

`--config arena_labels=a,b,...` stages only the index families the remaining
arms read, skips the pin probe when no candidate arm is left, and leaves
`runs/NARROWED-arena_labels.txt` in the job's profile tarball.

## Eras with known artifacts

- Writer fsync tail. htslib's `bgzf_close` fdatasyncs a regular file, and
  bwa-mem3's single-threaded BGZF writer defers the whole sync to close (~6 s on
  a gp3 volume). The arena, sweep (`align_fg_labs`) and scaling ladder
  (`align_thread_scaling`) now write `--bam=0 -o - | cat > file`; earlier wall
  times carry the tail, PROCESS()-based metrics never did. The arena also
  switched bwa-mem3 arms from SAM to native BAM at the same time, so absolute
  arena walls and vs-bwa / vs-minibwa ratios step at that boundary. Upstream arms
  (`align_baseline`, `align_minibwa`, `align_bwa`) are cached by tool version, so
  cached reps keep the old writer until re-aligned (`submit --forcerun
  align_baseline ...`), and the first bless after the change gated sync-free
  candidate walls against prior walls that included it.
- Per-arch images ignored. From #110 until the rules switched to
  `aws_batch_container_image`, every worker pulled the profile's `:latest`
  regardless of SHA or variant, and c8g never ran the `neoverse-v2` build.
- No LTO, v0.15.1 to the v0.17.0 candidate. bwa-mem3 links with full LTO only
  when a `-fuse-ld=lld` probe succeeds; the base image lacked `lld`, so every
  image timed a non-LTO binary (#621 measured LTO at -3.1% wall on Zen 4, -1.7%
  on Graviton4). Absolute walls and vs-comparator ratios drop at the fix.
- Empty `BASELINE_ARCH`. Before bench PR #6, x86 images were built with an empty
  `BASELINE_ARCH`, so non-kernel code was SSE4.1-baselined on AVX2 hosts; the fix
  cut wall 17-30%.
- No host metadata before 2026-07-24. `emit_meta` used tokenless IMDSv1, which
  AL2023 rejects, and `curl -s` hid the failure, so `instance_type` and
  `availability_zone` are empty in every earlier `meta.json`. The fix needs an
  IMDSv2 token and `HttpPutResponseHopLimit=2` on the launch template (a
  container is one hop further from IMDS than the host). Metadata still degrades
  to `unknown` rather than failing, so check a real worker's `meta.json` after
  touching it.
- Meth `--meth-scoring genomic` became the default in bwa-mem3 v0.17.0
  (fg-labs/bwa-mem3#756). The first Gate #1b comparison spans it: v0.16.0 bare
  `--meth` sim arms ran collapsed scoring, the v0.17.0 ones run genomic and are
  record-identical to their `-genomic` siblings from then on.
- Meth `MQ` / `HN`. bwa-mem3 builds before fg-labs/bwa-mem3#304 emit neither tag
  on meth output. The `--absent-ok-tag` audit exemption is needed only while such
  a build is benched (old-golden re-runs, bisects). Blessing a pre-#304 SHA as
  golden again would make meth `vs_golden` fail Gate #2 on those two tags.

## bwa-mem3 thread scaling

Bare metal, c8g.16xlarge, wgs-5M, index in /dev/shm:

- The FASTQ reader (`src/fast_reader.c`) is single-threaded and flat at ~7.2 s
  for t=16/32/64, but it runs in a 3-stage pipeline overlapped with compute, so
  only ~1.6 s of read+write is unhidden at t=64 (~6% of `PROCESS()`). The
  compute step scales 92.65 -> 46.51 -> 24.21 s. `PROCESS()`-based efficiency is
  pipeline efficiency and understates kernel scaling by ~5 pp at t=64. The read
  stage becomes binding around t~256; re-measure before extending the ladder
  past ~128 threads.
- The time outside `process()` is flat at ~1.35 s across thread counts (~1.0 s
  `sleep(1)` TSC calibration, fixed by fg-labs/bwa-mem3#295; ~0.25 s warm index
  load). An earlier reading that it grew with threads was cold index cache (11 s
  cold vs 0.25 s warm). Warm the index explicitly before timing it, and prefer
  the binary's `Time taken for main_mem function` / `Index read time` lines over
  wall minus `PROCESS()`.
- The 256 M-base chunk cap engages at t >= 26, so t=32 and t=64 chunk
  identically while t=16 differs. fg-labs/bwa-mem3#298 makes the cap opt-in;
  once it lands that no longer holds.
