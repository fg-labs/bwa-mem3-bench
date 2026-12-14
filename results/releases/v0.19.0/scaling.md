# Thread scaling: bwa-mem3 v0.19.0

[All datasets](README.md) · [methodology](../../methodology.md#thread-scaling)

One host runs every rung, timing bwa-mem3's `PROCESS()` stage (alignment pipeline, excluding index load). Efficiency is `T(1) / (n x T(n))`. This is *pipeline* efficiency: FASTQ parsing is single-threaded and overlapped with compute, so it understates pure kernel scaling slightly at high thread counts.

## wgs-5M on AWS Graviton4, NEON (64 vCPU)

| threads | PROCESS() (s) | efficiency | reps |
| --- | --- | --- | --- |
| 1 | 386.42 | 100.0% | 3 |
| 2 | 189.75 | 101.8% | 3 |
| 4 | 94.34 | 102.4% | 3 |
| 8 | 46.95 | 102.9% | 3 |
| 16 | 23.30 | 103.7% | 3 |
| 32 | 11.65 | 103.7% | 3 |
| 64 | 7.02 | 86.0% | 3 |
