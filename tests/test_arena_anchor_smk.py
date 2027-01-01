"""Workflow wiring of the anchored arena, and the command that submits it."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from bwa_mem3_bench import REPO_ROOT
from bwa_mem3_bench.arena_anchor import parse_jobs
from bwa_mem3_bench.arena_anchor_job import JobSettings, load_job
from bwa_mem3_bench.arena_ladder import arena_releases
from bwa_mem3_bench.commands import _submit as submit_module
from bwa_mem3_bench.commands._submit_arena_anchor import AnchorWork, submit_arena_anchor
from tests.arena_anchor_tools import install

SNAKEFILE = Path(REPO_ROOT) / "workflow" / "Snakefile"
SHA = "abc1234def5678"
RELEASE = "m8a/release-1-0a1b2c/5/fg-labs-default~v190+fg-labs-fast~v190-fast+v180"
COMPARATORS = "m8g/comparators-1-0a1b2c/2/bwa+minibwa+v180+v120"


def _snakemake(
    tmp_path: Path, jobs: str, *config: str, sha: str = SHA, mode: tuple[str, ...] = ("-n", "-p")
) -> str:
    """Run `arena_anchor`, creating the inputs it reports missing; what snakemake printed.

    `--cores` as on the coordinator: snakemake clamps a rule's threads to it.
    """
    settings = [f"fg_labs_sha={sha}", *config]
    settings += [f"arena_anchor_jobs={jobs}"] if jobs else []
    command = ["snakemake", "-s", str(SNAKEFILE), "--directory", str(tmp_path), *mode]
    command += ["--cores", "256"]
    command += ["--config", *settings, "--", "arena_anchor"]
    for _ in range(3):
        result = subprocess.run(  # noqa: S603 -- fixed args, no shell
            command,
            cwd=REPO_ROOT,
            env=os.environ | {"PYTHONPATH": str(REPO_ROOT)},
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
        )
        text = result.stdout + result.stderr
        if "affected files:" not in text:
            return text
        for line in text.split("affected files:", 1)[1].splitlines()[1:]:
            path = line.strip()
            if not path or " " in path or ":" in path:
                break
            (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / path).touch()
    return text


def _inputs(text: str) -> set[str]:
    (line,) = re.findall(r"^    input: (references.*)$", text, re.MULTILINE)
    return {path.strip() for path in line.split(",")}


def _rendered_job(text: str) -> tuple[JobSettings, Any]:
    (command,) = re.findall(
        r"^\s*python3 -m bwa_mem3_bench\.arena_anchor_job.*$", text, re.MULTILINE
    )
    argv = shlex.split(command)
    return load_job(argv[argv.index("--job") + 1])


def test_a_release_job_gets_its_schedule_indexes_and_settings(tmp_path: Path) -> None:
    campaign = f"arena_anchor_campaign=release-{SHA[:12]}"
    text = _snakemake(tmp_path, RELEASE, campaign, "s3_bucket=bucket")
    assert "rule align_arena_anchor:" in text, text[-3000:]
    settings, schedule = _rendered_job(text)
    directory = f"arena-anchor/v190/wgs-20M/release-{SHA[:12]}/m8a/release-1-0a1b2c"
    assert f"output: {directory}/arena.tsv" in text
    assert settings.partial_uri == ""  # these outputs are local
    assert settings.pairs == (("fg-labs-default", "v190"), ("fg-labs-fast", "v190-fast"))
    assert (settings.sample, settings.threads) == ("wgs-20M", 16)
    assert settings.mem_flags.startswith("-K ")
    # One of the five rounds of a job planned at about 48 minutes.
    assert 300 < settings.round_seconds < 600  # noqa: PLR2004
    assert settings.dense_ref.startswith("references/hg38-u1/")
    assert all("downsampled-20M" in fastq for fastq in settings.fastqs)
    assert len(schedule.rounds) == 5  # noqa: PLR2004
    inputs = _inputs(text)
    # Every arm reads the dense index, so of the stock copy only the FASTA is fetched.
    assert [path for path in inputs if path.startswith("references/hg38/")] == [settings.ref]


def test_a_comparator_job_fetches_every_index_it_reads(tmp_path: Path) -> None:
    text = _snakemake(tmp_path, COMPARATORS, "arena_anchor_campaign=backfill")
    assert "rule align_arena_anchor:" in text, text[-3000:]
    inputs = _inputs(text)
    for suffix in (".bwt", ".mbw", ".bwt.2bit.64"):
        assert f"references/hg38/Homo_sapiens_assembly38.fasta{suffix}" in inputs


@pytest.mark.parametrize(
    ("jobs", "campaign", "message"),
    [
        ("", "backfill", "submit it with `submit-arena-anchor`"),
        (RELEASE, "release", "must end with -abc1234def56"),
        (COMPARATORS.replace("m8g", "c6a"), "backfill", "c6a is not in arena.archs"),
        (COMPARATORS.replace("/2/", "/9/"), "backfill", "above the 150 min limit"),
        (COMPARATORS.replace("v120", "v999"), "backfill", "names no arena arm"),
    ],
)
def test_a_job_that_cannot_run_is_refused(
    tmp_path: Path, jobs: str, campaign: str, message: str
) -> None:
    assert message in _snakemake(tmp_path, jobs, f"arena_anchor_campaign={campaign}")


def test_the_time_factor_reaches_the_length_check(tmp_path: Path) -> None:
    jobs = COMPARATORS.replace("/2/", "/9/")
    campaign = "arena_anchor_campaign=backfill"
    text = _snakemake(tmp_path, jobs, campaign, "arena_anchor_time_factor=0.4")
    assert "rule align_arena_anchor:" in text, text[-3000:]


def test_a_candidate_already_on_the_ladder_is_refused(tmp_path: Path) -> None:
    sha = arena_releases()[-1][1]
    campaign = f"arena_anchor_campaign=release-{sha[:12]}"
    assert "already on the arena ladder" in _snakemake(tmp_path, RELEASE, campaign, sha=sha)


def test_the_rule_runs_a_job_and_writes_every_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(tmp_path, monkeypatch)
    meta = tmp_path / "bin" / "emit-host-meta"
    meta.write_text('#!/bin/bash\necho "{\\"sha\\": \\"$1\\", \\"sample\\": \\"$2\\"}"\n')
    meta.chmod(0o755)
    campaign = f"arena_anchor_campaign=release-{SHA[:12]}"
    text = _snakemake(tmp_path, RELEASE, campaign, mode=("-q",))
    job = tmp_path / "arena-anchor/v190/wgs-20M" / f"release-{SHA[:12]}" / "m8a/release-1-0a1b2c"
    assert (job / "arena.tsv").is_file(), text[-3000:]
    assert json.loads((job / "meta.json").read_text()) == {"sha": SHA, "sample": "wgs-20M"}
    assert json.loads((job / "status.json").read_text())["short"] == {}
    identity = json.loads((job / "identity.json").read_text())
    assert [entry["result"] for entry in identity] == ["identical", "identical"]


# --- submit-arena-anchor -----------------------------------------------------


def _submit(**options: Any) -> dict[str, str]:
    """The environment `submit-arena-anchor` hands the coordinator; empty if none."""
    with patch.object(submit_module, "run_cmd") as run:
        submit_arena_anchor(**{"fg_labs_sha": SHA, **options})
    if not run.call_args_list:
        return {}
    command = run.call_args_list[0].args[0]
    overrides = json.loads(command[command.index("--container-overrides") + 1])
    return {entry["name"]: entry["value"] for entry in overrides["environment"]}


def test_backfill_submits_every_job_on_both_archs(capsys: pytest.CaptureFixture[str]) -> None:
    env = _submit(work=AnchorWork.backfill)
    assert (env["TARGET"], env["ARENA_ANCHOR_CAMPAIGN"]) == ("arena_anchor", "backfill")
    jobs = parse_jobs(env["ARENA_ANCHOR_JOBS"])
    assert {job.arch for job in jobs} == {"m8a", "m8g"}
    printed = capsys.readouterr().out
    assert all(job.name in printed for job in jobs)
    assert f"{len(jobs)} jobs" in printed
    # Batch caps a job's container overrides at 8192 characters.
    assert sum(map(len, env.values())) < 6000  # noqa: PLR2004


def test_only_submits_the_named_jobs_unchanged() -> None:
    everything = parse_jobs(_submit(work=AnchorWork.backfill)["ARENA_ANCHOR_JOBS"])
    canary = parse_jobs(
        _submit(work=AnchorWork.backfill, only="comparators-1")["ARENA_ANCHOR_JOBS"]
    )
    assert [job.arch for job in canary] == ["m8a", "m8g"]
    assert set(canary) <= set(everything)
    assert all(job.checks for job in canary)


def test_a_release_campaign_is_named_after_its_sha() -> None:
    env = _submit(work=AnchorWork.release, archs="m8a")
    assert env["ARENA_ANCHOR_CAMPAIGN"] == f"release-{SHA[:12]}"
    units = {job.units for job in parse_jobs(env["ARENA_ANCHOR_JOBS"])}
    previous = arena_releases()[-1][0]
    assert next(iter(units))[0] == ("fg-labs-default", previous)


def test_a_release_on_the_ladder_is_paired_with_the_one_before_it() -> None:
    env = _submit(work=AnchorWork.release, archs="m8a", new="v180", campaign="again")
    assert parse_jobs(env["ARENA_ANCHOR_JOBS"])[0].units == (
        ("v180", "v170"),
        ("v180-fast", "v170-fast"),
    )


def test_the_time_factor_changes_the_plan_and_is_passed_on() -> None:
    slower = _submit(work=AnchorWork.backfill, time_factor=1.2)
    assert slower["ARENA_ANCHOR_TIME_FACTOR"] == "1.2"
    assert slower["ARENA_ANCHOR_JOBS"] != _submit(work=AnchorWork.backfill)["ARENA_ANCHOR_JOBS"]


@pytest.mark.parametrize("dry_run", [True, False])
def test_dry_run_reaches_the_submission(dry_run: bool) -> None:
    with patch.object(submit_module, "run_cmd") as run:
        submit_arena_anchor(fg_labs_sha=SHA, work=AnchorWork.release, dry_run=dry_run)
    assert run.call_args.kwargs["dry_run"] is dry_run


def test_only_takes_a_job_that_one_arch_has_and_ignores_repeats() -> None:
    # m8g, where the old releases are slower, needs more stock jobs than m8a.
    env = _submit(work=AnchorWork.backfill, only="stock-5,stock-5", archs="m8a,m8g,m8g")
    assert [job.arch for job in parse_jobs(env["ARENA_ANCHOR_JOBS"])] == ["m8g"]


def _finish(results: Path, env: dict[str, str]) -> None:
    """Write the table every submitted job would leave, in a copy of the results."""
    for job in parse_jobs(env["ARENA_ANCHOR_JOBS"]):
        table = results / env["ARENA_ANCHOR_CAMPAIGN"] / job.arch / job.name / "arena.tsv"
        table.parent.mkdir(parents=True)
        arms = "".join(f"{label}\tarm\tok\n" for label in job.labels)
        anchor = "v190\tanchor\tok\n"
        table.write_text("label\trole\tstatus\n" + (anchor + arms) * job.rounds + anchor)


def test_a_finished_campaign_submits_nothing(tmp_path: Path) -> None:
    options = {"work": AnchorWork.retime, "labels": "minibwa", "campaign": "again"}
    _finish(tmp_path, _submit(**options, archs="m8a"))
    assert _submit(**options, archs="m8a", resume_from=tmp_path) == {}
    # No m8g job has saved anything yet, so all of them are still to run.
    rest = parse_jobs(_submit(**options, resume_from=tmp_path)["ARENA_ANCHOR_JOBS"])
    assert {job.arch for job in rest} == {"m8g"}
    with pytest.raises(ValueError, match="--resume-from: no "):
        _submit(**options, resume_from=tmp_path / "again")


def test_results_of_another_candidate_do_not_count(tmp_path: Path) -> None:
    _finish(tmp_path, _submit(work=AnchorWork.release))
    other = {"work": AnchorWork.release, "fg_labs_sha": "ffff1111222233334444"}
    with pytest.raises(ValueError, match="--resume-from: no "):
        _submit(**other, resume_from=tmp_path)
    with pytest.raises(ValueError, match="must end with -ffff11112222"):
        _submit(**other, campaign=f"release-{SHA[:12]}", resume_from=tmp_path)


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"work": AnchorWork.backfill, "labels": "bwa"}, "--labels is required for retime"),
        ({"work": AnchorWork.retime}, "--labels is required for retime"),
        ({"work": AnchorWork.backfill, "new": "v180"}, "--new is used only for release"),
        ({"work": AnchorWork.release, "new": "v021"}, "not a release with one before it"),
        ({"work": AnchorWork.backfill, "archs": "c6a"}, "not arena archs"),
        ({"work": AnchorWork.backfill, "only": "dense-99"}, "names no planned job"),
        ({"work": AnchorWork.release, "campaign": "mine"}, "must end with"),
        ({"work": AnchorWork.retime, "labels": "bwa"}, "--campaign is required for retime"),
        ({"work": AnchorWork.retime, "labels": ","}, "--labels is required for retime"),
        (
            {"work": AnchorWork.retime, "labels": "bwa-mem2-upstream", "campaign": "again"},
            "does not run on m8g",
        ),
        (
            {"work": AnchorWork.release, "fg_labs_sha": arena_releases()[-1][1]},
            "already on the arena ladder",
        ),
    ],
)
def test_bad_options_are_refused_before_submitting(options: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _submit(**options)
