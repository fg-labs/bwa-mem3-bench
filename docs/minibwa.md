# minibwa integration

[`lh3/minibwa`](https://github.com/lh3/minibwa) is benchmarked as a wall-time
comparator alongside bwa-mem3 and upstream bwa-mem2. No `compare_*` rule runs on
its output: output equivalency is out of scope (wall time only).

## Pin

`vendor/minibwa` is a submodule (`git submodule update --init`) pinned to the
`minibwa-0.7` tag (r421, `d6d9f87d`). The same SHA is `MINIBWA_SHA` in
`docker/build-arg-defaults.env`, read by `bwa_mem3_bench.minibwa_sha()` for
cache keys and ingest; bump the submodule and the env file together. The pin is
a tagged release rather than master, even though master carried a small
measured perf win past the tag; that slightly favours minibwa, the conservative
direction for any "bwa-mem3 beats minibwa" claim. Revisit when a newer tag
ships.

## Build and index

- The Docker builder stage builds `/usr/local/bin/minibwa`. ksw2 uses NEON on
  arm64 and SSE4.2 on x86; minibwa has no AVX path yet, so x86 rows compare
  SSE4.2 minibwa against AVX2/AVX-512 bwa-mem3.
- `build` takes `--minibwa-sha` (defaults to the pin) and fails fast if
  `vendor/minibwa/Makefile` is missing.
- The `.l2b` / `.mbw` sidecars live next to the bwa-mem2 index in
  `s3://<bucket>/references/hg38/`. Build them locally with
  `minibwa index $REF_ROOT/Homo_sapiens_assembly38.fasta`, then upload them with
  `REF_ROOT=/path/to/Homo_sapiens_assembly38 pixi run python -m bwa_mem3_bench.cli
  upload-data --what minibwa-index`. `REF_ROOT` must be the directory holding the
  FASTA and its `.l2b` / `.mbw` sidecars; the upload script exits before
  uploading anything when it is unset. See `docs/data-setup.md` for the
  reference itself.
  This command does not upload the bisulfite `.meth.mbw` sidecar; upload that
  separately before running meth targets:

  ```bash
  aws s3 cp /path/to/Homo_sapiens_assembly38.fasta.meth.mbw \
      s3://<bucket>/references/hg38/Homo_sapiens_assembly38.fasta.meth.mbw
  ```

## Workflow

- `workflow/rules/align_minibwa.smk` prewarms the index outside the timed region
  (symmetric with `align_baseline`), then times `minibwa map`. Meth samples use
  `map --meth` with the `.meth.mbw` index.
- Outputs are cached by minibwa SHA under
  `minibwa/<minibwa_sha>/<sample>/<arch>/rep-<r>/`, so a new fg-labs SHA reuses
  them and only a `MINIBWA_SHA` bump re-aligns.
- Targets: `minibwa_smoke` (smoke-1M, 1 rep) and `minibwa` (every non-meth bench
  sample in the explicit five-sample tuple in `rule minibwa`), both over
  `MINIBWA_ARCHS` (all archs except m7i). Meth is excluded by both that sample
  tuple and the arch selection. The `--fast`
  benchmark's `_fast_minibwa_targets()` also runs minibwa on the meth sample on
  m7i, and minibwa runs the sim-meth accuracy datasets.
- `collect` syncs the `minibwa/` prefix and ingests `timing.minibwa.tsv` as the
  `minibwa` tool (synthetic SHA `minibwa-<sha>`). `bench speedup --minibwa-sha
  <sha>` adds `minibwa_speedup` (`fg_labs_s / minibwa_s`, >1 means minibwa is
  faster) and `minibwa_s`.

c7g is the clean same-ISA comparison; c8g's bwa-mem3 is the `neoverse-v2` tuned
build while minibwa stays generic, and x86 carries the SSE4.2-vs-AVX gap.

Compare meth on placement, speed and memory only. Methylation is called
downstream from placements, so minibwa emitting no `XM` tags is not a
limitation and not a differentiator.
