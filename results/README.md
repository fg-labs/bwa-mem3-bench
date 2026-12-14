# bwa-mem3 benchmark results

Published at every bwa-mem3 release bless. Each release has its own frozen page; this index always leads with the latest. How the numbers are produced is in [methodology.md](methodology.md).

## Latest: v0.19.0

Same-host speed on `wgs-5M` (16 threads), median of the arena reps. Speedup is the other aligner's wall time divided by bwa-mem3's (above 1 means bwa-mem3 is faster).

### m8a (AMD EPYC Turin (Zen 5), AVX-512)

| aligner | median wall (s) | bwa-mem3 speedup | `--fast` speedup | peak RSS (GB) |
| --- | --- | --- | --- | --- |
| **bwa-mem3 v0.19.0** | 13.58 | 1.00x | 1.59x | 23.3 |
| **bwa-mem3 v0.19.0 `--fast`** | 8.52 | — | 1.00x | 22.6 |
| bwa | 200.75 | 14.78x | 23.56x | 7.4 |
| bwa-mem2 | 95.44 | 7.03x | 11.20x | 21.1 |
| minibwa | 31.75 | 2.34x | 3.73x | 8.7 |

### m8g (AWS Graviton4, NEON)

| aligner | median wall (s) | bwa-mem3 speedup | `--fast` speedup | peak RSS (GB) |
| --- | --- | --- | --- | --- |
| **bwa-mem3 v0.19.0** | 21.51 | 1.00x | 1.83x | 23.2 |
| **bwa-mem3 v0.19.0 `--fast`** | 11.73 | — | 1.00x | 22.7 |
| bwa | 252.25 | 11.73x | 21.50x | 7.4 |
| minibwa | 40.61 | 1.89x | 3.46x | 8.7 |

Full results: [v0.19.0](releases/v0.19.0/README.md). Per dataset: [wgs-5M](releases/v0.19.0/wgs-5M.md), [wes-5M](releases/v0.19.0/wes-5M.md), [panel-agilent-qxt-5M](releases/v0.19.0/panel-agilent-qxt-5M.md), [hic-1M](releases/v0.19.0/hic-1M.md), [sbx-1M](releases/v0.19.0/sbx-1M.md), [meth-twist-emseq-trim-5M](releases/v0.19.0/meth-twist-emseq-trim-5M.md), [wgs-5M-alt](releases/v0.19.0/wgs-5M-alt.md), [accuracy](releases/v0.19.0/accuracy.md), [thread scaling](releases/v0.19.0/scaling.md).

## All releases

| release | benchmarked at | blessed | max reps per cell |
| --- | --- | --- | --- |
| [v0.19.0](releases/v0.19.0/README.md) | `4f31cc46` | 2026-12-14 | 5 |
| [v0.18.0](releases/v0.18.0/README.md) | `0368a600` | 2026-11-16 | 5 |
| [v0.17.0](releases/v0.17.0/README.md) | `1eaeb8ee` | 2026-11-08 | 5 |
| [v0.16.0](releases/v0.16.0/README.md) | `0a65bec1` | 2026-11-02 | 5 |
| [v0.15.1](releases/v0.15.1/README.md) | `a6b2ba1e` | 2026-10-24 | 5 |
| [v0.15.0](releases/v0.15.0/README.md) | `cbe2db32` | 2026-10-14 | 5 |
| [v0.14.1](releases/v0.14.1/README.md) | `e974f266` | 2026-10-11 | 5 |
| [v0.14.0](releases/v0.14.0/README.md) | `1a6a9d56` | 2026-10-03 | 5 |
| [v0.13.0](releases/v0.13.0/README.md) | `64420af4` | 2026-09-23 | 5 |
| [v0.12.0](releases/v0.12.0/README.md) | `2e662761` | 2026-09-13 | 5 |
