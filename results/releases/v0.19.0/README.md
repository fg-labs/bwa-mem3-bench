# bwa-mem3 v0.19.0 benchmark results

Benchmarked at fg-labs/bwa-mem3 `4f31cc467cf6d7e8df20ce6442134cf7d60b40b6` (release tag commit `616bcb13100e1c5a85499a9ffbfb7241c6864b82`), blessed 2026-12-14 ([fg-labs/bwa-mem3#817](https://github.com/fg-labs/bwa-mem3/pull/817)).
Release notes: <https://github.com/fg-labs/bwa-mem3/releases/tag/v0.19.0>.

Comparators: bwa 0.7.19, bwa-mem2 v2.2.1, bwameth 0.2.7, minibwa `d6d9f87d`.

How these numbers were produced, and what each comparison means, is in [the methodology page](../../methodology.md).

## Headline: same-host speed (arena)

Every aligner below ran on one dedicated on-demand host per architecture, aligning `wgs-5M` with 16 threads. Runs were grouped into blocks by index family, and in each round of a block every arm ran once, in shuffled order. This release and the previous one always ran back-to-back, so their ratio is a paired, like-for-like estimate. Other arms in a block shared its rounds but were not always adjacent, and a ratio across blocks, such as against another aligner, can also carry a change in host state between them. Speedup is the other aligner's wall time divided by bwa-mem3's: above 1 means bwa-mem3 is faster. bwa-mem3 v0.19.0 and releases v0.13.0 to v0.18.0 used a denser stride-2 suffix-array index (identical alignment records, more memory, reflected in their RSS); v0.12.0 and older releases, and the other aligners, used their stock index.

Every row, earlier releases included, was re-measured in this release's arena run, so the rows compare with each other but not with the walls on another release's page: the arena's method has changed between releases (see [the methodology page](../../methodology.md)).

### m8a (AMD EPYC Turin (Zen 5), AVX-512), 5 paired rounds (comparators 2), median

| aligner | median wall (s) | bwa-mem3 speedup | `--fast` speedup | peak RSS (GB) |
| --- | --- | --- | --- | --- |
| **bwa-mem3 v0.19.0** | 13.58 | 1.00x | 1.59x | 23.3 |
| **bwa-mem3 v0.19.0 `--fast`** | 8.52 | — | 1.00x | 22.6 |
| bwa | 200.75 | 14.78x | 23.56x | 7.4 |
| bwa-mem2 | 95.44 | 7.03x | 11.20x | 21.1 |
| minibwa | 31.75 | 2.34x | 3.73x | 8.7 |

<details><summary>Every bwa-mem3 release on this host</summary>

| release | median wall (s) | `--fast` wall (s) | vs previous row | peak RSS (GB) |
| --- | --- | --- | --- | --- |
| v0.2.1 | 56.71 | — | — | 22.5 |
| v0.2.2 | 54.78 | — | 1.04x (context) | 22.6 |
| v0.3.0 | 50.74 | — | 1.08x (context) | 22.7 |
| v0.4.0 | 51.72 | — | 0.98x (context) | 17.1 |
| v0.5.0 | 54.37 | 23.55 | 0.95x (context) | 17.0 |
| v0.6.0 | 50.58 | 22.25 | 1.07x (context) | 17.0 |
| v0.7.0 | 50.46 | 22.52 | 1.00x (context) | 17.1 |
| 394f8f8 (interim build) | 46.49 | 22.20 | 1.08x (context) | 16.6 |
| v0.8.0 | 44.37 | 18.59 | 1.05x (context) | 14.6 |
| v0.9.0 | 44.56 | 18.86 | 1.00x (context) | 14.6 |
| v0.10.0 | 45.34 | 18.78 | 0.98x (context) | 14.6 |
| v0.11.0 | 42.57 | 17.69 | 1.06x (context) | 14.8 |
| v0.12.0 | 32.76 | 14.10 | 1.30x (context) | 14.8 |
| v0.13.0 | 29.79 | 13.51 | 1.10x (unpaired) | 26.1 |
| v0.14.0 | 23.73 | 12.45 | 1.25x (same-round) | 26.7 |
| v0.14.1 | 22.03 | 12.13 | 1.07x (inconclusive) | 26.8 |
| v0.15.0 | 20.72 | 11.21 | 1.06x (same-round) | 26.8 |
| v0.15.1 | 18.64 | 10.59 | 1.11x (same-round) | 26.8 |
| v0.16.0 | 16.59 | 9.35 | 1.14x (same-round) | 26.8 |
| v0.17.0 | 15.63 | 9.25 | 1.05x (same-round) | 26.3 |
| v0.18.0 | 15.73 | 9.16 | 0.99x (same-round) | 26.3 |
| v0.19.0 | 13.58 | 8.52 | 1.15x | 23.3 |

</details>

### m8g (AWS Graviton4, NEON), 5 paired rounds (comparators 2), median

| aligner | median wall (s) | bwa-mem3 speedup | `--fast` speedup | peak RSS (GB) |
| --- | --- | --- | --- | --- |
| **bwa-mem3 v0.19.0** | 21.51 | 1.00x | 1.83x | 23.2 |
| **bwa-mem3 v0.19.0 `--fast`** | 11.73 | — | 1.00x | 22.7 |
| bwa | 252.25 | 11.73x | 21.50x | 7.4 |
| minibwa | 40.61 | 1.89x | 3.46x | 8.7 |

<details><summary>Every bwa-mem3 release on this host</summary>

| release | median wall (s) | `--fast` wall (s) | vs previous row | peak RSS (GB) |
| --- | --- | --- | --- | --- |
| v0.2.1 | 120.59 | — | — | 22.3 |
| v0.2.2 | 118.14 | — | 1.02x (context) | 22.3 |
| v0.3.0 | 102.83 | — | 1.16x (context) | 22.6 |
| v0.4.0 | 105.09 | — | 0.98x (context) | 16.8 |
| v0.5.0 | 104.33 | 36.76 | 1.01x (context) | 16.8 |
| v0.6.0 | 97.17 | 35.98 | 1.07x (context) | 16.8 |
| v0.7.0 | 92.26 | 39.26 | 1.05x (context) | 16.8 |
| 394f8f8 (interim build) | 85.79 | 36.35 | 1.07x (context) | 16.6 |
| v0.8.0 | 76.14 | 27.53 | 1.13x (context) | 14.5 |
| v0.9.0 | 76.27 | 27.78 | 1.00x (context) | 14.5 |
| v0.10.0 | 71.12 | 27.30 | 1.07x (context) | 14.4 |
| v0.11.0 | 63.74 | 25.84 | 1.12x (context) | 14.5 |
| v0.12.0 | 58.75 | 18.67 | 1.08x (context) | 14.6 |
| v0.13.0 | 54.58 | 18.29 | 1.08x (unpaired) | 25.9 |
| v0.14.0 | 41.63 | 17.34 | 1.31x (same-round) | 26.7 |
| v0.14.1 | 35.19 | 16.11 | 1.19x (same-round) | 26.7 |
| v0.15.0 | 34.52 | 15.60 | 1.02x (same-round) | 26.7 |
| v0.15.1 | 31.48 | 14.32 | 1.10x (same-round) | 26.8 |
| v0.16.0 | 28.95 | 12.76 | 1.09x (same-round) | 26.7 |
| v0.17.0 | 28.53 | 12.60 | 1.01x (same-round) | 26.4 |
| v0.18.0 | 28.65 | 12.64 | 1.00x (same-round) | 26.5 |
| v0.19.0 | 21.51 | 11.73 | 1.33x | 23.2 |

</details>

## Datasets

Speed and agreement for each dataset, across 6 AWS instance types:

- [wgs-5M](wgs-5M.md): Whole genome (HG00096)
- [wes-5M](wes-5M.md): Whole exome (HG00100)
- [panel-agilent-qxt-5M](panel-agilent-qxt-5M.md): Targeted panel (Agilent SureSelect QXT)
- [hic-1M](hic-1M.md): Hi-C (HG002)
- [sbx-1M](sbx-1M.md): Roche SBX (HG002, single-end)
- [meth-twist-emseq-trim-5M](meth-twist-emseq-trim-5M.md): Methylation (Twist EM-seq) (m7i only)
- [wgs-5M-alt](wgs-5M-alt.md): Whole genome, ALT-aware (HG00096)

## Also

- [Accuracy against simulated truth](accuracy.md)
- [Thread scaling](scaling.md)
- Agreement with the previous release (v0.18.0) is on the pages for [wgs-5M](wgs-5M.md), [wes-5M](wes-5M.md), [panel-agilent-qxt-5M](panel-agilent-qxt-5M.md), [hic-1M](hic-1M.md), [sbx-1M](sbx-1M.md), [meth-twist-emseq-trim-5M](meth-twist-emseq-trim-5M.md); it was not measured for wgs-5M-alt.
- Raw aggregates: [`data.json`](data.json)
