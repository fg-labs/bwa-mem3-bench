"""SQLite schema definitions for the benchmark.db."""

from __future__ import annotations

# Increment this whenever the schema changes in a backward-incompatible way.
SCHEMA_VERSION = 15

# The table definitions only. `user_version` is deliberately NOT set here:
# `storage.sqlite.connect` stamps it from SCHEMA_VERSION in the same transaction
# as the column migrations, so an interrupted upgrade can never leave a DB
# claiming a version whose columns it lacks. (It used to be set here, first as a
# hardcoded literal and then interpolated, and was committed before the ALTERs.)
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    fg_labs_sha     TEXT PRIMARY KEY,
    fg_labs_branch  TEXT,
    upstream_tag    TEXT,
    submitted_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    status          TEXT
);

CREATE TABLE IF NOT EXISTS trials (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    fg_labs_sha         TEXT NOT NULL REFERENCES runs(fg_labs_sha),
    sample              TEXT NOT NULL,
    arch                TEXT NOT NULL,
    rep                 INTEGER NOT NULL,
    instance_type       TEXT,
    availability_zone   TEXT,
    -- The specific EC2 instance, not just its type. `instance_type` cannot
    -- identify a host -- every m7i trial shares `m7i.4xlarge` -- and the host is
    -- what varies: the same binary measured 18.89-25.01 s across reps on one
    -- (sample, arch), while two reps that shared an instance agreed to 0.36%.
    -- NULL for trials predating the IMDSv2 fix, whose meta.json has no host at
    -- all. See fg-labs/bwa-mem3-bench#56.
    instance_id         TEXT,
    -- UTC ISO-8601 stamp of WHEN the worker measured this cell, from meta.json.
    -- A run's S3 prefix is not proof that everything under it belongs to that
    -- run: re-running one sample against an old SHA (a control, a bisect, a
    -- reproduction) writes into that SHA's tree, and ingest then folds those
    -- measurements into the release's medians. The v0.8.0 golden carries 23 such
    -- cells, benched three days after the release. NULL for trials predating the
    -- stamp -- `late_cells` falls back to artifact mtime for those.
    measured_at         TEXT,
    -- Which host-locked build produced this cell, from meta.json: "" for the
    -- portable image, else its `baseline_arch` (e.g. `neoverse-v2` on c8g).
    -- Baked into the image, so it describes the binary that actually ran. A
    -- tuned and a portable measurement are different binaries and must never be
    -- pooled into one median or compared across SHAs as one cell. NULL for
    -- trials measured before the field existed -- every sweep image was
    -- portable then (all `baseline_arch` values were parked), so reports read
    -- NULL as "".
    image_variant       TEXT,
    spot_price          REAL,
    wall_seconds        REAL,
    max_rss_mb          REAL,
    cpu_time            REAL,
    io_read_mb          REAL,
    io_write_mb         REAL,
    mean_load           REAL,
    reads_processed     INTEGER,
    -- Parsed from bwa-mem2's stderr profiling output. process_seconds is
    -- the value of `PROCESS() (Total compute time + (read + SAM) IO time)`
    -- and excludes index loading, making it the apples-to-apples kernel
    -- speedup metric. index_read_seconds is `Index read time avg`,
    -- diagnostic for warm-vs-cold cache behavior. NULL when bwa.stderr.log
    -- is missing or unparseable.
    process_seconds     REAL,
    index_read_seconds  REAL,
    status              TEXT,
    UNIQUE (fg_labs_sha, sample, arch, rep)
);

CREATE TABLE IF NOT EXISTS comparisons (
    trial_id         INTEGER NOT NULL REFERENCES trials(id),
    kind             TEXT NOT NULL,
    concordant       INTEGER,
    total            INTEGER,
    concordance_pct  REAL,
    by_class_json    TEXT,
    -- JSON blob of compare-bams NON-PRIMARY divergence metrics: the
    -- supplementary axis (supp_*) and the secondary axis (sec_*), each carrying
    -- totals, count-mismatch templates, unmatched, matched, and content_diffs,
    -- plus total_templates. NULL for older rows / comparisons produced before
    -- compare-bams emitted them; the sec_*/matched/content_diffs members are
    -- likewise absent from rows written before those axes existed.
    -- NOTE: supp_unmatched's DEFINITION changed when the pairing key gained the
    -- read end, so values are not comparable across that boundary -- see
    -- NonPrimaryTally::unmatched in tools/compare-bams/src/report.rs.
    supp_json        TEXT,
    -- JSON blob of compare-bams' confident-placement axis (the report's
    -- `placement` block): thresholds, confident_reads, shifted, relocated,
    -- relocated_pct and the both/query_only/baseline_only split. NULL for rows
    -- written before compare-bams emitted it. Gate #1 reads it for samples
    -- whose drift budget is declared with `metric: confident_relocation`.
    placement_json   TEXT,
    -- The SHA of the reference the query was compared against, stamped into the
    -- compare JSON by the workflow. Recorded for vs-golden so Gate #2 can tell a
    -- comparison against the requested golden from one reused from an earlier
    -- golden. NULL for rows written before it was recorded (provenance unknown).
    reference_sha    TEXT,
    UNIQUE (trial_id, kind)
);

-- Truth-based accuracy results (holodeck eval), one row per
-- (run, sim-sample, arch, rep, aligner arm). Distinct from `comparisons`,
-- which is tool-vs-tool agreement; this is graded against simulation truth.
-- `tool` is the aligner arm (`fg-labs`, `baseline`, `minibwa`); all arms of a
-- run share the run's `fg_labs_sha` (the eval outputs all live under
-- runs/<sha>/), so `tool` disambiguates them.
CREATE TABLE IF NOT EXISTS accuracy (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    fg_labs_sha             TEXT NOT NULL REFERENCES runs(fg_labs_sha),
    sample                  TEXT NOT NULL,
    arch                    TEXT NOT NULL,
    rep                     INTEGER NOT NULL,
    tool                    TEXT NOT NULL,
    -- Placement + MAPQ calibration (<tool>.eval.txt). Headline ALL-bin rates as
    -- columns; the full per-MAPQ-bin table as JSON in placement_json.
    placement_total         INTEGER,
    placement_correct_pct   REAL,
    placement_mismapped_pct REAL,
    placement_unmapped_pct  REAL,
    placement_json          TEXT,
    -- Per-read variant representation (<tool>.variants.tsv). Per-class
    -- accumulators as JSON in by_class_json; the footer concordance stats as
    -- columns (NULL when holodeck wrote "NA" — no comparable golden tag).
    variant_bearing_reads   INTEGER,
    md_concordant_pct       REAL,
    nm_concordant_pct       REAL,
    by_class_json           TEXT,
    -- Methylation-level correlation (<tool>.meth.tsv; meth samples only —
    -- NULL columns for non-meth, whose .meth.tsv is an empty placeholder).
    meth_n_cpg              INTEGER,
    meth_pearson_r          REAL,
    meth_rmse               REAL,
    UNIQUE (fg_labs_sha, sample, arch, rep, tool)
);

-- Thread-scaling ladder (workflow/rules/scaling.smk), one row per
-- (sha, sample, arch, threads, rep).
--
-- A SEPARATE table rather than a `threads` column on trials: trials is
-- UNIQUE(fg_labs_sha, sample, arch, rep), and the ladder runs the same sample
-- and arch at several thread counts within one rep, which that constraint
-- forbids. Keeping it separate also keeps `trials` meaning "one row per
-- benchmark cell at the standard thread count", which every existing report
-- assumes.
--
-- Every row of a given (sha, sample, arch) comes from ONE Batch job on ONE
-- host, by construction — see the rule's docstring for why efficiency is only
-- meaningful measured that way.
CREATE TABLE IF NOT EXISTS scaling (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    fg_labs_sha     TEXT NOT NULL REFERENCES runs(fg_labs_sha),
    sample          TEXT NOT NULL,
    arch            TEXT NOT NULL,
    threads         INTEGER NOT NULL,
    rep             INTEGER NOT NULL,
    wall_seconds    REAL,
    cpu_time        REAL,
    max_rss_mb      REAL,
    -- The aligner's own PROCESS() compute time, parsed with the same regex as
    -- trials.process_seconds so the two are directly comparable.
    process_seconds REAL,
    -- Phase breakdown from bwa-mem3's runtime profile. These EXPLAIN the
    -- efficiency number rather than just reporting it.
    --
    -- Critically, read_io_seconds lives INSIDE process_seconds. If FASTQ
    -- reading does not scale with thread count it becomes a large fraction of
    -- PROCESS() at high thread counts, so an efficiency computed from PROCESS()
    -- alone would attribute an IO limit to the aligner. Keeping the phases
    -- separate is what distinguishes those two cases.
    main_mem_seconds REAL,
    read_io_seconds  REAL,
    sam_io_seconds   REAL,
    kernel_seconds   REAL,
    -- The EC2 instance the whole ladder ran on. Constant across every row of a
    -- given (sha, sample, arch) by construction, and denormalised onto each row
    -- so a rung can be joined to `host_probes` without a second lookup.
    --
    -- The ladder had no host attribution at all before this column, which is why
    -- the v0.9.0 T(1) anomaly needed a same-day control run to settle: T(1) fell
    -- 17% across three releases whose diffs contain no SIMD, FMI or Makefile
    -- change, and nothing on record could say whether the three anchors were even
    -- comparable machines. NULL for ladders ingested before the rule emitted
    -- meta.json.
    instance_id      TEXT,
    UNIQUE (fg_labs_sha, sample, arch, threads, rep)
);

-- tachyon host-contention readings, one row per (run, sample, arch, phase).
--
-- WHY A SEPARATE TABLE. The reading describes the HOST, not the trial: many
-- trials (every rung of a ladder) share one instance and therefore one reading.
-- Denormalising it onto `trials`/`scaling` would repeat the same measurement
-- across rows and imply a per-row precision it does not have. Keyed by the cell
-- that produced it, with `instance_id` recorded as the join column to whatever
-- else ran on that machine.
--
-- WHAT THE SCORE IS FOR. `instance_id` says two runs used different hosts; it
-- cannot say one was starved of memory bandwidth by a co-tenant. That is the
-- mechanism actually observed on the v0.9.0 bless: cpu_seconds rose ~20% for
-- byte-identical work while all 16 vCPUs stayed present and mean_load stayed
-- flat, so no vCPU was lost — each core simply retired instructions more slowly.
--
-- USE IT TO FILTER, NEVER AS A DIVISOR. Normalising a wall time by this score
-- assumes probe and workload degrade proportionally, which is plausible and
-- unverified; and the probe is not purely a memory probe (per its own docs, 8
-- CPU-only spinners with no memory traffic still cost ~18% of the score).
-- Filtering only assumes a bad score means a bad host. See
-- fg-labs/bwa-mem3-bench#56.
CREATE TABLE IF NOT EXISTS host_probes (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    fg_labs_sha         TEXT NOT NULL REFERENCES runs(fg_labs_sha),
    sample              TEXT NOT NULL,
    arch                TEXT NOT NULL,
    -- 0 for a job-level probe (the thread-scaling ladder: one job, one host, no
    -- single rep to attribute it to — mirrors `emit-host-meta`'s own "rep 0
    -- denotes the job" convention), or the real rep for a per-cell probe from
    -- the regular sweep (`align_fg_labs`), where each rep is an independent
    -- Batch job that may land on a different host.
    rep                 INTEGER NOT NULL DEFAULT 0,
    -- 'pre' / 'post' — the probe runs either side of the timed work. A pair that
    -- agrees is evidence the work ran under stable conditions; a pair that
    -- diverges says the measurements it brackets are not comparable to each
    -- other, which no amount of within-run replication can detect.
    phase               TEXT NOT NULL,
    instance_id         TEXT,
    -- Provenance, because a score is only comparable to another score taken with
    -- the same probe. `probe_version` is what tachyon REPORTED (authoritative)
    -- rather than the version the image meant to install; `rustc` is captured at
    -- image build time because the runtime image has no Rust toolchain and
    -- `cargo +stable install` floats the compiler between rebuilds.
    probe_version       TEXT,
    rustc               TEXT,
    -- NULL when the probe could not run (`status` = 'unavailable'), which reads
    -- as "not measured" rather than as a fast host.
    m_accesses_per_sec  REAL,
    ns_per_access       REAL,
    threads             INTEGER,
    working_set_mb_per_thread REAL,
    seconds             REAL,
    status              TEXT,
    UNIQUE (fg_labs_sha, sample, arch, rep, phase)
);

-- The "arena" release-history comparison (workflow/rules/arena.smk), one row
-- per (sha, arch, label, mode, rep). Every arm of a given (sha, arch) runs
-- INTERLEAVED on ONE on-demand host, by construction -- see the rule's
-- docstring for why that is the whole point (a release-over-release wall-time
-- claim measured under identical conditions, not two separate spot runs'
-- medians weeks apart).
--
-- `label` identifies the arm: 'bwa', 'bwa-mem2-upstream', 'minibwa', a
-- historical release tag ('v021' .. 'v090'), or the run's own candidate
-- ('fg-labs-default' / 'fg-labs-fast'). `mode` is 'default' or 'fast' --
-- always 'default' for every arm except the run's own candidate, since
-- `--fast` (fg-labs/bwa-mem3 PR #189) postdates several of the historical
-- releases and this rule has no reliable way to know which ones support it.
--
-- NULL wall_seconds/cpu_time/max_rss_mb/process_seconds means the arm's shell
-- loop recorded it as SKIPPED (an old binary that could not run at all --
-- unsupported flag, subcommand, or crash) rather than a real 0-record BAM;
-- see arena.smk's "Never hard-fail on an old binary" for why that arm still
-- gets a row instead of the whole job failing.
CREATE TABLE IF NOT EXISTS arena (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    fg_labs_sha     TEXT NOT NULL REFERENCES runs(fg_labs_sha),
    arch            TEXT NOT NULL,
    label           TEXT NOT NULL,
    mode            TEXT NOT NULL,
    rep             INTEGER NOT NULL,
    wall_seconds    REAL,
    cpu_time        REAL,
    max_rss_mb      REAL,
    process_seconds REAL,
    -- The single on-demand instance the whole (sha, arch) arena job ran on,
    -- constant across every row for that pair by construction. NULL for
    -- arenas ingested before the rule emitted meta.json.
    instance_id     TEXT,
    -- Per-run schedule position and host state, added with the paired-round
    -- schedule (2026-11). NULL on every row from earlier arenas, which is how
    -- the report tells the two protocols apart: `rep` there was a back-to-back
    -- rep of one label, here it is a schedule ROUND (0 = discarded warmup)
    -- shared by every arm of the same `block`.
    block               TEXT,
    position            INTEGER,
    writer              TEXT,
    index_read_seconds  REAL,
    io_in_mb            REAL,
    page_cache_start_mb REAL,
    thp_fault_fallback  INTEGER,
    compact_stall       INTEGER,
    pgmajfault          INTEGER,
    memfree_mb          REAL,
    anon_huge_mb        REAL,
    UNIQUE (fg_labs_sha, arch, label, mode, rep)
);

CREATE INDEX IF NOT EXISTS idx_arena_run ON arena(fg_labs_sha);

CREATE INDEX IF NOT EXISTS idx_trials_run ON trials(fg_labs_sha);
CREATE INDEX IF NOT EXISTS idx_trials_sample_arch ON trials(sample, arch);
CREATE INDEX IF NOT EXISTS idx_accuracy_run ON accuracy(fg_labs_sha);
CREATE INDEX IF NOT EXISTS idx_scaling_run ON scaling(fg_labs_sha);
-- On instance_id, for the CROSS-CELL question: "what else ran on that machine, and
-- how contended was it", which is a join across runs. The within-cell question --
-- "what were this ladder's own readings" -- joins on
-- (fg_labs_sha, sample, arch) instead, served by the UNIQUE constraint above.
--
-- Keep the two apart. One instance can run more than one ladder, so joining a
-- ladder to its probes on instance_id ALONE cross-joins: measured on a
-- two-cell fixture it returned 8 rows where 4 are correct.
CREATE INDEX IF NOT EXISTS idx_host_probes_instance ON host_probes(instance_id);
"""
