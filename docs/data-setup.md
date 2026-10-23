# Data setup

This benchmark needs three kinds of inputs staged in your S3 bucket before
you can run the AWS Batch workflow:

1. The hg38 reference genome (FASTA + bwa-mem2 indexes), under
   `s3://<your-bucket>/references/`.
2. Paired-end FASTQs for the benchmark samples, under
   `s3://<your-bucket>/data/`.
3. (Optional, for methylation) the bwameth doubled-strand index of the same
   reference, under `s3://<your-bucket>/references/hg38-meth/`.

All inputs are derived from public datasets — none of the source data is
included in this repository. This document explains where to get each piece
and how to upload it.

---

## 1. Reference genome (hg38)

We use the Broad Institute's `Homo_sapiens_assembly38.fasta` (the GRCh38
analysis set with decoy contigs and HLA alts), the same reference used by
GATK Best Practices. It is publicly hosted on both Google Cloud Storage and
AWS S3; download from whichever is closer to your compute.

### Download

```bash
mkdir -p ~/refs/Homo_sapiens_assembly38 && cd ~/refs/Homo_sapiens_assembly38

# Pick one bucket. AWS S3 is the same files, served from us-east-1.
BASE=https://storage.googleapis.com/gcp-public-data--broad-references/hg38/v0
# BASE=https://broad-references.s3.amazonaws.com/hg38/v0

# FASTA (~3 GB)
curl -O "$BASE/Homo_sapiens_assembly38.fasta"

# Index files
curl -O "$BASE/Homo_sapiens_assembly38.fasta.fai"
curl -O "$BASE/Homo_sapiens_assembly38.dict"
```

Both buckets are listed in the GATK [Resource Bundle docs][gatk-bundle]
(scroll to the "Bucket details" section); the file layout is identical and
files are byte-for-byte equal between mirrors.

[gatk-bundle]: https://gatk.broadinstitute.org/hc/en-us/articles/360035890811-Resource-bundle

### Build bwa-mem2 indexes

```bash
# Standard (DNA) index — ~1 hour, ~30 GB RAM
bwa-mem2 index Homo_sapiens_assembly38.fasta

# Methylation (doubled-strand) index — only needed for the meth samples.
# Peaks at ~150 GB RAM during FMI construction; budget for a 256 GB host
# (e.g. r7i.8xlarge), ~30 minutes.
bwa-mem2 index --meth Homo_sapiens_assembly38.fasta
```

The DNA index produces six files alongside the FASTA: `.0123`, `.amb`,
`.ann`, `.bwt.2bit.64`, `.pac`, plus the existing `.fai` and `.dict`. The
meth index adds `.bwameth.c2t*` variants.

### Upload to S3

```bash
REF_ROOT=~/refs/Homo_sapiens_assembly38 \
    bash scripts/upload_reference.sh <your-bucket> hg38

# (optional) meth index
REF_ROOT=~/refs/Homo_sapiens_assembly38 \
    bash scripts/upload_reference.sh <your-bucket> hg38-meth
```

### Stride-2 arena index (`hg38-u1`, optional)

The arena runs its `> v0.12.0` arms against a denser SA-sample table
(`arena.dense_sa_shift: 1` → stride-2), which trades ~+12 GB resident RAM for
~-4% alignment CPU. It lives as a SEPARATE index copy so the arena's older
fg-labs releases, upstream bwa-mem2, and minibwa arms keep the stock stride-8
index — a pre-#510 or foreign reader may not parse a densified on-disk SA
table. Generate it once with the fg-labs binary's `re-sa` subcommand
(fg-labs/bwa-mem3#510, needs a `> v0.12.0` build). The bench image installs that
binary as `bwa-mem2.fg-labs` (a locally built one may be named `bwa-mem3`); the
`BWA` variable below stands in for whichever name yours has:

```bash
# The fg-labs binary that carries `re-sa` (#510) -- named bwa-mem2.fg-labs in
# the bench image; set this to your binary's name.
BWA=bwa-mem2.fg-labs

# Full copy of the stock index; re-sa rewrites only <idxbase>.bwt.2bit.64.
cp -r ~/refs/Homo_sapiens_assembly38 ~/refs/Homo_sapiens_assembly38-u1
cd ~/refs/Homo_sapiens_assembly38-u1

# Rewrite the SA sample table to stride-2 (rate 1/(1<<1)). Near-linear in -t.
"$BWA" re-sa -u 1 -t 16 Homo_sapiens_assembly38.fasta
# Sanity: `"$BWA" re-sa Homo_sapiens_assembly38.fasta` (no -u) should now
# report the on-disk rate as stride-2.

# Upload under references/hg38-u1/ (matches config/defaults.yaml's
# references.hg38-u1 key). The .fasta and every sidecar except .bwt.2bit.64
# are byte-identical to hg38, but a self-contained copy keeps staging simple.
REF_ROOT=~/refs/Homo_sapiens_assembly38-u1 \
    bash scripts/upload_reference.sh <your-bucket> hg38-u1
```

To disable the feature entirely (all arena arms on the stock index, no separate
copy needed), set `arena.dense_sa_shift: 3` in `config/defaults.yaml`.

### Stride-4 sweep indexes (`hg38-u2`, `hg38-meth-u2`, optional)

The regular sweep and thread-scaling ladder densify their `> v0.12.0` fg-labs
alignments to **stride-4** (`sweep_dense_sa_shift: 2`) — a shallower step than
the arena's stride-2, because the sweep runs on 32 GB hosts where stride-2's
~+12 GB would not fit but stride-4's ~+4 GB does. Same "separate copy,
byte-identical alignment" contract. Two copies are needed — the DNA index and
the meth seed:

```bash
# Same fg-labs binary as the arena section above (bwa-mem2.fg-labs in the image).
BWA=bwa-mem2.fg-labs

# DNA index (hg38-u2): full copy, re-sa the SA to stride-4 (rate 1/(1<<2)).
cp -r ~/refs/Homo_sapiens_assembly38 ~/refs/Homo_sapiens_assembly38-u2
cd ~/refs/Homo_sapiens_assembly38-u2
"$BWA" re-sa -u 2 -t 16 Homo_sapiens_assembly38.fasta
REF_ROOT=~/refs/Homo_sapiens_assembly38-u2 \
    bash scripts/upload_reference.sh <your-bucket> hg38-u2

# Meth index (hg38-meth-u2): copy the meth reference tree, then densify ONLY
# the `.meth` SEED index (D3 seeds against it and pac-fetches the original, so
# only the seed SA is resolved). The idxbase for re-sa is `<ref>.meth`.
cp -r ~/refs/hg38-meth ~/refs/hg38-meth-u2
cd ~/refs/hg38-meth-u2
"$BWA" re-sa -u 2 -t 16 Homo_sapiens_assembly38.fasta.meth
REF_ROOT=~/refs/hg38-meth-u2 \
    bash scripts/upload_reference.sh <your-bucket> hg38-meth-u2
```

To disable, set `sweep_dense_sa_shift: 3`. Set it to `3` too when benchmarking a
**pre-#510 (≤ v0.12.0) SHA** (bisect / historical re-run) — that binary cannot
read a densified on-disk SA. For a SHA older than **v0.10.0**, also submit with
`--portable-images`: its Makefile has no `ARM_CPU` knob, so the `neoverse-v2`
image c8g/c8g64 normally pull cannot be built.

---

## 2. Benchmark FASTQs

Four of the production samples in `config/samples.yaml`, plus the three opt-in
nested WGS subsets:

| Sample              | Source                                                       | Pairs |
| ------------------- | ------------------------------------------------------------ | ----- |
| `wgs-5M`            | 1000 Genomes WGS HG00096 (downsampled)                       | 5M    |
| `wes-5M`            | 1000 Genomes WES HG00100 (downsampled)                       | 5M    |
| `panel-agilent-qxt-5M` | Agilent SureSelect QXT hereditary-cancer panel — SRR15497869 (PRJNA755485), human germline, public | 5M |
| `meth-twist-emseq-trim-5M` | Twist EM-seq dataset, provided by Twist; 7 bp 5' trim | 5M |
| `wgs-10M`           | 1000 Genomes WGS HG00096 (nested superset of `wgs-5M`; `sweep: false`) | 10M |
| `wgs-20M`           | 1000 Genomes WGS HG00096 (nested superset of `wgs-10M`; `sweep: false`) | 20M |
| `wgs-40M`           | 1000 Genomes WGS HG00096 (nested superset of `wgs-20M`; `sweep: false`) | 40M |

The two smoke samples (`smoke-1M` and `smoke-meth-trim`) are heavy downsamples
of the panel-agilent-qxt and twist-emseq sources respectively.

The Twist EM-seq reads carry a 7 bp inline UMI + spacer (a 5-base UMI, then a
2-base skip) at the 5' end of **both** R1 and R2. bwa-mem3's `--meth` expects
inline UMIs trimmed first (fg-labs/bwa-mem3#756), so the meth samples set
`trim_5p=7` in `bwa_mem3_bench/data_sources.py`: `upload-data` drops the first 7
characters of every SEQ and QUAL line after downsampling, leaving the header and
`+` lines alone (a kept read of 7 bases or fewer fails the staging rather than
becoming an empty read, as does a kept record cut short or with SEQ and QUAL of
different lengths), and uploads to
`data/meth/twist-emseq/downsampled-5M-trim7/` and `data/smoke-meth/10K-trim7/`. The untrimmed `meth-twist-emseq-5M` / `smoke-meth`
sources (`downsampled-5M/`, `10K/`) are kept for reproducing releases up to
v0.16.0, which aligned them.

### 1000 Genomes (HG00096 WGS, HG00100 WES)

Both samples are part of the [International Genome Sample Resource
(IGSR)][igsr] hosted at EBI. Direct download URLs for the artifacts we use:

[igsr]: https://www.internationalgenome.org/

| Sample / data type | URL | Size |
| ------------------ | --- | ---- |
| HG00096 30x WGS CRAM (NYGC, GRCh38) | <https://ftp.sra.ebi.ac.uk/vol1/run/ERR324/ERR3240114/HG00096.final.cram> | 15.7 GB |
| HG00100 phase-3 exome BAM (Illumina, GRCh37→GRCh38 lifted, "mapped" subset) | <https://ftp.1000genomes.ebi.ac.uk/vol1/ftp/phase3/data/HG00100/exome_alignment/HG00100.mapped.ILLUMINA.bwa.GBR.exome.20121211.bam> | 15.1 GB |

Both URLs were resolvable as of last verification (HTTP 200, accept-ranges,
served from `ftp.sra.ebi.ac.uk` / `ftp.1000genomes.ebi.ac.uk`). If the EBI
file layout changes, the canonical lookup is the
[IGSR sample portal](https://www.internationalgenome.org/data-portal/sample/HG00096):
filter by data collection and pick the alignment file for the corresponding
study.

```bash
mkdir -p ~/data-stage && cd ~/data-stage

curl -O https://ftp.sra.ebi.ac.uk/vol1/run/ERR324/ERR3240114/HG00096.final.cram
curl -O https://ftp.1000genomes.ebi.ac.uk/vol1/ftp/phase3/data/HG00100/exome_alignment/HG00100.mapped.ILLUMINA.bwa.GBR.exome.20121211.bam

# The reference the CRAM was compressed against (~3 GB), not the Broad FASTA above
curl -O https://ftp.1000genomes.ebi.ac.uk/vol1/ftp/technical/reference/GRCh38_reference_genome/GRCh38_full_analysis_set_plus_decoy_hla.fa

# WGS — subsample primaries to ~5M pairs (CRAM needs the matching reference)
samtools view -u -F 0x900 -s 42.013 \
    --reference GRCh38_full_analysis_set_plus_decoy_hla.fa HG00096.final.cram \
    | samtools collate -O -u - \
    | samtools fastq -n -1 wgs-5M_1.fastq.gz -2 wgs-5M_2.fastq.gz \
        -0 /dev/null -s /dev/null -

# WES — same, BAM does not need --reference
samtools view -u -F 0x900 -s 42.049 \
    HG00100.mapped.ILLUMINA.bwa.GBR.exome.20121211.bam \
    | samtools collate -O -u - \
    | samtools fastq -n -1 wes-5M_1.fastq.gz -2 wes-5M_2.fastq.gz \
        -0 /dev/null -s /dev/null -
```

`upload-data` uploads these files as they are.

**Run the subsampling on macOS.** `samtools view -s` mixes the seed through the
platform's `rand()`, so the same command on Linux keeps different reads. The
published WGS subsets were made on macOS. Check the pair counts below before
uploading.

### `wgs-10M` / `wgs-20M` / `wgs-40M` — nested long-run WGS subsets

Larger subsets of the same `HG00096.final.cram`, for timing aligners that finish
`wgs-5M` in seconds. They carry `sweep: false` in `config/samples.yaml`, so they
run only when named:

```bash
pixi run python -m bwa_mem3_bench.cli submit \
    --fg-labs-sha <sha> --target all --samples wgs-40M
```

`--target all` is required: the default target, `smoke`, ignores `--samples`. This
runs bwa-mem3's default mode and bwa-mem2. To time `--fast`, bwa and minibwa on
one of them, use the serialization target (`docs/SERIALIZATION.md`) with
`serialization_samples`. `upload-data` also skips them unless named
(`upload-data --what wgs-40M`).

```bash
# In ~/data-stage, with the CRAM and reference downloaded above
# One pass over the CRAM -> 40M-pair primary-only superset
samtools view -F 0x900 -s 42.104 -b \
    --reference GRCh38_full_analysis_set_plus_decoy_hla.fa \
    -o wgs-40M.superset.bam HG00096.final.cram

# Each subset, from the superset (frac 026 -> 10M, 052 -> 20M, 104 -> 40M)
for spec in 10M:026 20M:052 40M:104; do
    n=${spec%%:*}; frac=${spec##*:}
    samtools view -u -s "42.${frac}" wgs-40M.superset.bam \
        | samtools collate -O -u - \
        | samtools fastq -n -1 "wgs-${n}_1.fastq.gz" -2 "wgs-${n}_2.fastq.gz" \
            -0 /dev/null -s /dev/null -
done
```

| Sample    | `-s`     | Pairs      | S3 prefix                                |
| --------- | -------- | ---------- | ---------------------------------------- |
| `wgs-5M`  | `42.013` | 4,990,436  | `data/wgs/1kg-HG00096/downsampled-5M/`  |
| `wgs-10M` | `42.026` | 9,984,691  | `data/wgs/1kg-HG00096/downsampled-10M/` |
| `wgs-20M` | `42.052` | 19,971,300 | `data/wgs/1kg-HG00096/downsampled-20M/` |
| `wgs-40M` | `42.104` | 39,936,730 | `data/wgs/1kg-HG00096/downsampled-40M/` |

The subsets nest: for one seed on one platform, `samtools view -s` keeps every
template at a larger fraction that it kept at a smaller one. Re-running `42.013`
this way reproduced the published `wgs-5M` FASTQs byte for byte, and all of its
read names are in each larger subset.

### `panel-agilent-qxt-5M` — Agilent SureSelect QXT cancer panel (public)

`agilent-qxt` is a **public** human germline dataset: run **SRR15497869**
(BioProject **PRJNA755485**), an Agilent SureSelect QXT 93-gene
hereditary/colorectal-cancer panel (2×151 bp, non-UMI, blood), from Beltrami
et al., *Cancer Commun* 2022 (PMID 35029067). Fetch it from SRA:

```sh
prefetch SRR15497869
fasterq-dump --split-files --skip-technical SRR15497869
gzip -c SRR15497869_1.fastq > agilent-qxt_1.fastq.gz
gzip -c SRR15497869_2.fastq > agilent-qxt_2.fastq.gz
```

Place the two `agilent-qxt_{1,2}.fastq.gz` files under
`$BWA_MEM3_BENCH_VENDOR_ROOT/data/raw/vendor/`. This replaces the previous panel
sample, which was found to be a mislabeled non-human sample (see CHANGELOG).

### Twist Bioscience sample (EM-seq)

`twist-emseq` (enzymatic methylation sequencing) is a vendor-distributed
example dataset, **provided to us by Twist Bioscience** and not redistributed
in this repository. To obtain the equivalent input, contact Twist directly and
request the Twist NGS Methylation Detection Kit (EM-seq workflow) example QC
dataset. If you cannot obtain the exact files, substitute any paired-end FASTQ
pair from an equivalent kit — the benchmark measures relative throughput
between builds, not sample-specific behaviour, so the exact provenance does not
affect the comparison.

### `hic-1M` — HG002 Hi-C (Zenodo)

1M Hi-C read pairs (2×151 bp, paired-end), HG002.

- **Source:** Zenodo record <https://zenodo.org/records/19703025>, DOI `10.5281/zenodo.19703025` (CC BY 4.0, Heng Li). File pair `HG002.HiC-1M_{1,2}.fq.gz`.
- **Local root:** download the two files, then set `BWA_MEM3_BENCH_ZENODO_ROOT` to the directory holding them (defaults to `./zenodo-fastqs` under the repo root).
- **Staging:** already 1M pairs — no downsample. `upload-data --what hic-1M` uploads them verbatim to `data/hic/hg002-1M/{r1,r2}.fq.gz`.

### `sbx-1M` — HG002 Roche SBX (single-end)

~1M single-end Roche SBX (Sequencing by eXpansion) reads, 50–974 bp (median ~224), HG002.

- **Source:** Roche SBX (Axelios "xoos") GIAB demonstration data — dataset "091025 Webinar GIAB BAMs BWA Non Downsampled" ("Genomic dataset containing 091025-Webinar-GIAB-BAMs-BWA-Non-Downsampled data"), from <https://roche-axelios.gitbook.io/xoos/tutorials/measuring-error-rate-for-sbx-duplex-data>. **License: CC BY-NC 4.0 (Attribution-NonCommercial), Roche** — note this is *non-commercial* use only, unlike the CC BY 4.0 Hi-C data above.
- **Local root:** download the HG002 SBX BAM, then set `BWA_MEM3_BENCH_SBX_ROOT` to the directory holding the SBX BAM tree (defaults to `./sbx-bams` under the repo root); the sample reads `<SBX_ROOT>/2026/HG002.bam`.
- **Staging:** `upload-data --what sbx-1M` subsamples primary reads genome-wide and converts to a single FASTQ:

  ```sh
  samtools view -h -F 0x900 -s 42.001166 <SBX_ROOT>/2026/HG002.bam \
    | samtools fastq -0 sbx-1M.fq.gz -
  ```

  `-F 0x900` keeps primary reads only (secondary + supplementary dropped); **duplicates (0x400) are intentionally kept** as real reads to align. The fraction `0.001166 = 1,000,000 / ~858M primary` (874.2M idxstats records minus ~1.9% supplementary). Uploaded to `data/sbx/hg002-1M/r1.fq.gz`.
- **Recompute the fraction** if the source BAM changes: `frac = 1_000_000 / $(samtools view -c -F 0x900 <bam>)`.

### Stage and upload

`bwa_mem3_bench.cli upload-data` deterministically downsamples the vendor
FASTQs (every-Nth-pair via `mawk`) and uploads to
`s3://<your-bucket>/data/<sample>/`. Vendor files are read from
`$BWA_MEM3_BENCH_VENDOR_ROOT/data/raw/vendor/` (root defaults to `./vendor-fastqs`).

Place the source FASTQs into `$BWA_MEM3_BENCH_VENDOR_ROOT/data/raw/vendor/` with these names:

| Filename                | Contents                            |
| ----------------------- | ----------------------------------- |
| `agilent-qxt_1.fastq.gz`| Agilent QXT panel R1 (SRR15497869)  |
| `agilent-qxt_2.fastq.gz`| Agilent QXT panel R2 (SRR15497869)  |
| `twist-emseq_1.fastq.gz`| Twist EM-seq R1                     |
| `twist-emseq_2.fastq.gz`| Twist EM-seq R2                     |

For the WGS / WES samples, place the converted FASTQs as
`BWA_MEM3_BENCH_STAGE_ROOT/wgs-5M_{1,2}.fastq.gz` (and likewise
`wgs-{10M,20M,40M}_{1,2}.fastq.gz`) and
`BWA_MEM3_BENCH_STAGE_ROOT/wes-5M_{1,2}.fastq.gz` (`STAGE_ROOT` defaults
to `./data-stage`).

Then upload everything except the opt-in WGS subsets, which upload by name:

```bash
BWA_MEM3_BENCH_VENDOR_ROOT=/path/to/vendor-fastqs \
BWA_MEM3_BENCH_STAGE_ROOT=/path/to/data-stage \
    pixi run python -m bwa_mem3_bench.cli upload-data --what data
```

Or upload one sample at a time by passing the sample name as `--what`
(e.g. `--what smoke-1M`).

---

## 3. Simulated truth datasets (holodeck)

The truth-based accuracy benchmark (`--target accuracy` / `accuracy_smoke`)
runs on reads simulated by [fg-labs/holodeck](https://github.com/fg-labs/holodeck),
which emits each read's true placement, the variant it carries, and (for
methylation) per-CpG truth. These are scored by `holodeck eval` against the
aligners' BAMs — see `README.md` and `workflow/rules/eval.smk`.

One command generates all of them and (optionally) stages them to S3:

```bash
# holodeck must be on PATH — build fg-labs/holodeck at the
# docker/build-arg-defaults.env HOLODECK_REF pin, or extract the binary from the
# bench image. Then:
scripts/gen_all_sim_datasets.sh \
    ~/work/references/hg38/Homo_sapiens_assembly38.fasta \
    /tmp/sim 42 s3://<your-bucket>/data/sim
```

`scripts/gen_all_sim_datasets.sh` is the single source of truth for the dataset
matrix; it drives the per-dataset `scripts/gen_holodeck_dataset.sh`
(`mutate` → optional `methylate` → `simulate`, renaming outputs to canonical
bare names). Per-kind coverage is fixed inside that script.

| Dataset | Kind | Coverage | Target | Chemistry |
|---|---|---|---|---|
| `sim-wgs-place` | `wgs-place` | 0.5× (~5M pairs) | genome-wide | DNA |
| `sim-meth-place` | `meth-place` | 0.5× (~5M pairs) | genome-wide | EM-seq |
| `sim-wgs-vars` | `wgs-vars` | 30× | `scripts/sim-targets/chr22.bed` | DNA |
| `sim-meth-vars` | `meth-vars` | 30× | `scripts/sim-targets/chr22.bed` | EM-seq |

The `-place` datasets sweep the whole genome at low coverage to probe placement
and MAPQ calibration across hard/repetitive loci; the `-vars` datasets put depth
over a **target BED** (real targeted-seq style — never a reduced reference, so
off-target mismapping is still observable) to probe per-read variant
representation. The meth arms also emit `cpg-truth.bedGraph` for methylation-level
correlation. Each dataset directory holds exactly the files the workflow resolves
from a sample's `source` prefix:

```text
data/sim/<name>/
  r1.fq.gz  r2.fq.gz        # simulated reads (truth encoded in read names)
  golden.bam                # ground-truth alignment (eval --truth)
  truth.vcf                 # simulated SNVs (eval --variants)
  cpg-truth.bedGraph        # per-CpG methylation truth (meth kinds; eval --cpg-truth)
```

**Provenance / reproducibility.** Everything is seeded (default `--seed 42`), so
regenerating reproduces byte-identical inputs. Record the seed and the holodeck
SHA (the `HOLODECK_REF` in `docker/build-arg-defaults.env`) alongside any run.
The `-vars` target region is versioned at `scripts/sim-targets/chr22.bed`.

A chr22-slice smoke variant (`sim-smoke-*`, used by `accuracy_smoke` for fast
CI/harness validation) is generated the same way against the full reference but
with a small chr22 target BED (`scripts/sim-targets/smoke.bed`), so the inputs
stay tiny while off-target mismapping is still observable.

---

## 4. Adapt to your own samples

The set of samples is defined in `config/samples.yaml`. Each entry needs:

```yaml
my-sample:
  baseline_tool: bwa-mem2-upstream      # or bwameth (for methylation samples)
  reference: hg38                       # or hg38-meth
  source: data/my-org/my-sample/        # bucket-relative key prefix; the
                                        # workflow reads
                                        # s3://<bucket>/<source>r{1,2}.fq.gz
  fg_labs_flags: []                     # extra args passed to bwa-mem2.fg-labs
```

`source` must be a bucket-relative key prefix — the loader rejects values
that start with `s3://`, since the bucket comes from `defaults.yaml` /
`BWA_MEM3_BENCH_S3_BUCKET` / `cdk/outputs.json`.

Upload your `r1.fq.gz` / `r2.fq.gz` to the matching key prefix in your
bucket and add a `DataSource` entry to `bwa_mem3_bench/data_sources.py` if
you want to use `cli upload-data` for staging. Otherwise upload directly
with `aws s3 cp` and the workflow will pick them up.

---

## Local mirror for offline reproducers

`pixi run python -m bwa_mem3_bench.cli sync-local --what references,data`
mirrors the configured S3 prefixes into the local mirror directory
(default `./local-mirror/`, override via `BWA_MEM3_BENCH_LOCAL_MIRROR`).
Useful for running the workflow against an air-gapped or low-bandwidth
environment, and for the `scripts/local-smoke.sh` developer smoke test.
