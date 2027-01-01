"""Smoke-tests CDK synth: both stacks emit templates with key resources."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from bwa_mem3_bench.workflow_config import load_config

REPO_ROOT = Path(__file__).resolve().parents[1]
CDK_DIR = REPO_ROOT / "cdk"

# 9 per-arch queues + 1 coordinator. The per-arch set is the 6 sweep archs
# (c8g, c7g, c6a, c7i, c7a, m7i) plus c8g64 (the 64-vCPU Graviton4 host the
# thread-scaling ladder runs on) and m8a + m8g (the arena's x86 / arm64 legs) —
# all three intentionally NOT in `full_archs` — plus the coordinator queue, plus
# the two on-demand arena queues (m8a-arena, m8g-arena — workflow/rules/
# arena.smk's ARENA_QUEUES; m8a/m8g's regular spot queues above are separate,
# unused-for-now queues kept only for config/archs.yaml <-> ARCHS parity).
EXPECTED_BATCH_QUEUE_COUNT = 12

# A container is one hop further from IMDS than its host, so the default of 1
# drops the IMDSv2 token PUT; 2 is AWS's documented minimum for containers.
EXPECTED_IMDS_HOP_LIMIT = 2

# m8a-arena, m8g-arena — workflow/rules/arena.smk's ARENA_QUEUES.
EXPECTED_ARENA_QUEUE_COUNT = 2
# Arena hosts each arch may run at once (ARENA_MAX_HOSTS in batch_stack.py).
EXPECTED_ARENA_MAX_HOSTS = 5
VCPUS_PER_4XLARGE = 16

# The ONLY GitHub Actions subject allowed to assume the image-build role. Written
# out literally rather than imported from the stack: the point of the assertion is
# to pin this exact value, and a test that reads the constant it is checking would
# happily follow it wherever it moved.
EXPECTED_OIDC_SUBJECT = "repo:fg-labs/bwa-mem3-bench:environment:image-build"


def _synth(
    out_dir: Path, context: dict[str, object] | None = None
) -> subprocess.CompletedProcess[str]:
    """Invoke `python app.py` from the cdk dir with CDK_OUTDIR override.

    ``context`` reaches the app as the CDK CLI passes it: through CDK_CONTEXT_JSON.
    It defaults to no pull accounts, which the app requires to be stated.
    """
    env = {**os.environ, "CDK_OUTDIR": str(out_dir)}
    env["CDK_CONTEXT_JSON"] = json.dumps({"pull_account_ids": ""} if context is None else context)
    return subprocess.run(
        ["python", "app.py"],
        cwd=CDK_DIR,
        check=True,
        env=env,
        capture_output=True,
        text=True,
    )


def test_cdk_synth_produces_both_stacks(tmp_path: Path) -> None:
    out_dir = tmp_path / "cdk.out"
    _synth(out_dir)
    templates = sorted(out_dir.glob("*.template.json"))
    names = {t.name for t in templates}
    assert "BwaMem3BenchStorage.template.json" in names
    assert "BwaMem3BenchBatch.template.json" in names


def test_storage_stack_has_bucket_and_ecr(tmp_path: Path) -> None:
    out_dir = tmp_path / "cdk.out"
    _synth(out_dir)
    template = json.loads((out_dir / "BwaMem3BenchStorage.template.json").read_text())
    resource_types = {r["Type"] for r in template["Resources"].values()}
    assert "AWS::S3::Bucket" in resource_types
    assert "AWS::ECR::Repository" in resource_types


def test_image_build_role_is_pinned_to_one_repository_and_ref(tmp_path: Path) -> None:
    """The single most dangerous thing in the GitHub Actions build path.

    This repository is PUBLIC and the role can push to ECR. A `sub` condition that
    wildcards the repository (`repo:fg-labs/*`), or a trust policy that checks only
    `aud`, lets ANY repository on GitHub — anyone's, worldwide — assume the role and
    overwrite our images. A fork's pull request carries `...:pull_request` as its
    subject and cannot match this form either.

    The subject is scoped to a GitHub ENVIRONMENT, which trades the ref pin for an
    approval gate: any branch may dispatch, but the environment's required
    reviewer must approve the run before credentials are minted. That gate is
    therefore load-bearing — `test_the_image_build_environment_requires_approval`
    pins it, and without it this subject would let any branch push unattended.

    Asserted on the synthesized template rather than the construct call, because
    what protects the account is the policy CloudFormation actually deploys.
    """
    out_dir = tmp_path / "cdk.out"
    _synth(out_dir)
    template = json.loads((out_dir / "BwaMem3BenchStorage.template.json").read_text())

    roles = [
        r["Properties"]
        for r in template["Resources"].values()
        if r["Type"] == "AWS::IAM::Role"
        and r["Properties"].get("RoleName") == "bwa-mem3-bench-image-build-role"
    ]
    assert len(roles) == 1, "expected exactly one image-build role"
    statements = roles[0]["AssumeRolePolicyDocument"]["Statement"]
    assert len(statements) == 1, f"exactly one trust statement expected, got {statements}"
    statement = statements[0]

    assert statement["Action"] == "sts:AssumeRoleWithWebIdentity"
    assert statement["Effect"] == "Allow"
    assert "Federated" in statement["Principal"], (
        "the role must be assumable only via the OIDC provider, not by a service or account"
    )

    equals = statement["Condition"]["StringEquals"]
    assert equals["token.actions.githubusercontent.com:sub"] == EXPECTED_OIDC_SUBJECT
    assert equals["token.actions.githubusercontent.com:aud"] == "sts.amazonaws.com"
    assert "StringLike" not in statement["Condition"], (
        "a StringLike subject condition permits wildcards; this must be an exact match"
    )


def test_batch_stack_has_a_queue_per_arch(tmp_path: Path) -> None:
    """One worker queue per configured arch (incl. the c8g64 scaling host),
    the coordinator, and the two on-demand arena queues."""
    out_dir = tmp_path / "cdk.out"
    _synth(out_dir)
    template = json.loads((out_dir / "BwaMem3BenchBatch.template.json").read_text())
    queues = [r for r in template["Resources"].values() if r["Type"] == "AWS::Batch::JobQueue"]
    assert len(queues) == EXPECTED_BATCH_QUEUE_COUNT


def test_arena_queues_are_on_demand(tmp_path: Path) -> None:
    """The two arena queues (m8a-arena, m8g-arena) exist, are ON-DEMAND and run five hosts.

    A spot reclaim mid-arena-job would corrupt every interleaved arm's timing
    at once (workflow/rules/arena.smk) — the same reasoning that keeps the
    coordinator on-demand. `AllocateStrategy` alone doesn't say spot-vs-
    on-demand; the compute environment's `Type` (`EC2`, not `SPOT`) does.
    """
    out_dir = tmp_path / "cdk.out"
    _synth(out_dir)
    template = json.loads((out_dir / "BwaMem3BenchBatch.template.json").read_text())
    queue_names = {
        r["Properties"]["JobQueueName"]
        for r in template["Resources"].values()
        if r["Type"] == "AWS::Batch::JobQueue"
    }
    assert "bwa-mem3-bench-m8a-arena" in queue_names
    assert "bwa-mem3-bench-m8g-arena" in queue_names

    # The synthesized resource KEY carries the construct-id chain (e.g.
    # "ArenaCeM8aArena<hash>" for construct id "ArenaCeM8aArena" + CDK's
    # address hash) — unlike `ComputeEnvironmentName`, which is left
    # CDK-auto-generated (no `compute_environment_name=` is passed) and so
    # cannot be matched on.
    arena_ces = [
        v
        for k, v in template["Resources"].items()
        if v["Type"] == "AWS::Batch::ComputeEnvironment" and k.startswith("ArenaCe")
    ]
    assert len(arena_ces) == EXPECTED_ARENA_QUEUE_COUNT, "expected two arena compute environments"
    for ce in arena_ces:
        assert ce["Properties"]["ComputeResources"]["Type"] == "EC2"
        # The cap is a whole number of hosts, and a timing job fills one.
        (instance_type,) = ce["Properties"]["ComputeResources"]["InstanceTypes"]
        assert instance_type.endswith(".4xlarge")
        assert (
            ce["Properties"]["ComputeResources"]["MaxvCpus"]
            == EXPECTED_ARENA_MAX_HOSTS * VCPUS_PER_4XLARGE
        )
    assert load_config(REPO_ROOT / "config").arena.threads == VCPUS_PER_4XLARGE

    # The checks above only prove an on-demand CE exists SOMEWHERE and that
    # both queue names exist -- neither proves the two are actually wired
    # together. A queue's `ComputeEnvironmentOrder` could reference the wrong
    # (spot) CE and both assertions above would still pass. Resolve each
    # arena queue's OWN referenced compute environment and check THAT one.
    arena_queues = {
        r["Properties"]["JobQueueName"]: r["Properties"]["ComputeEnvironmentOrder"]
        for r in template["Resources"].values()
        if r["Type"] == "AWS::Batch::JobQueue"
        and r["Properties"]["JobQueueName"]
        in {"bwa-mem3-bench-m8a-arena", "bwa-mem3-bench-m8g-arena"}
    }
    assert set(arena_queues) == {"bwa-mem3-bench-m8a-arena", "bwa-mem3-bench-m8g-arena"}
    for queue_name, order in arena_queues.items():
        assert len(order) == 1, f"{queue_name}: expected exactly one ComputeEnvironmentOrder entry"
        ce_ref = order[0]["ComputeEnvironment"]["Fn::GetAtt"][0]
        ce_resource = template["Resources"][ce_ref]
        assert ce_resource["Type"] == "AWS::Batch::ComputeEnvironment"
        assert ce_resource["Properties"]["ComputeResources"]["Type"] == "EC2", (
            f"{queue_name} is wired to {ce_ref}, which is not an on-demand (EC2) compute "
            "environment -- a spot reclaim mid-arena-job would corrupt every interleaved "
            "arm's timing at once"
        )


def test_launch_template_reaches_imds_from_the_container_with_v2_required(tmp_path: Path) -> None:
    """Workers need IMDS from inside the container, and only via IMDSv2.

    The hop limit of 2 is what lets `emit-host-meta` obtain a token at all (at
    the default of 1 the token PUT is dropped before it arrives, so host
    attribution silently degrades to "unknown"). Requiring tokens is what keeps
    that widened reach from also exposing the instance role's credentials to an
    unauthenticated IMDSv1 GET from inside the container.
    """
    out_dir = tmp_path / "cdk.out"
    _synth(out_dir)
    template = json.loads((out_dir / "BwaMem3BenchBatch.template.json").read_text())
    templates = [
        r for r in template["Resources"].values() if r["Type"] == "AWS::EC2::LaunchTemplate"
    ]
    assert len(templates) == 1, "expected exactly one worker launch template"
    metadata = templates[0]["Properties"]["LaunchTemplateData"]["MetadataOptions"]
    assert metadata["HttpPutResponseHopLimit"] == EXPECTED_IMDS_HOP_LIMIT
    assert metadata["HttpTokens"] == "required"


def test_the_image_build_environment_requires_approval() -> None:
    """The approval gate is the only thing the environment-scoped subject leans on.

    Scoping the trust policy to an environment rather than to `refs/heads/main`
    lets ANY branch dispatch the workflow — which is the point, since it makes the
    credentialed half testable from a PR. What keeps that from also letting an
    unreviewed branch push images the benchmark fleet executes is the
    environment's `required_reviewers` rule. Remove the reviewers and the subject
    silently becomes "any branch, unattended".

    Queried live rather than from config: the gate lives in GitHub's settings, not
    in this repository, so nothing in the tree would show its removal. Skipped
    when `gh` cannot reach the API, so the suite still runs offline.
    """
    probe = subprocess.run(
        [
            "gh",
            "api",
            "/repos/fg-labs/bwa-mem3-bench/environments/image-build",
            "--jq",
            '[.protection_rules[]?|select(.type=="required_reviewers")]|length',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        pytest.skip(f"cannot query the environment: {probe.stderr.strip()[:120]}")
    assert probe.stdout.strip() == "1", (
        "the `image-build` environment has no required_reviewers rule, so the "
        "OIDC subject pinned to it would let any branch push to ECR unattended"
    )


def _bucket_lifecycle(tmp_path: Path) -> dict[str, object]:
    out_dir = tmp_path / "cdk.out"
    _synth(out_dir)
    template = json.loads((out_dir / "BwaMem3BenchStorage.template.json").read_text())
    (bucket,) = (
        r["Properties"] for r in template["Resources"].values() if r["Type"] == "AWS::S3::Bucket"
    )
    lifecycle: dict[str, object] = bucket["LifecycleConfiguration"]
    return lifecycle


def test_bucket_lifecycle_matches_the_deployed_rules(tmp_path: Path) -> None:
    """The stack declares every rule the live bucket runs, so a deploy cannot drop one.

    The run-BAM rule filters by size (the workflow never tags its BAMs) and never
    expires (``aws cleanup-s3`` deletes run BAMs), objects over 1 MiB start in
    Intelligent-Tiering, deleted versions expire after 7 days (the bucket is
    versioned), and stalled multipart uploads are aborted after 7.
    """
    lifecycle = _bucket_lifecycle(tmp_path)
    assert lifecycle["TransitionDefaultMinimumObjectSize"] == "all_storage_classes_128K"
    rules = {r["Id"]: r for r in lifecycle["Rules"]}  # type: ignore[attr-defined]
    assert set(rules) == {
        "intelligent-tiering",
        "runs-aligned-bam-lifecycle",
        "golden-bam-archive",
        "expire-noncurrent-versions",
        "abort-incomplete-multipart-uploads",
    }
    assert all(r["Status"] == "Enabled" for r in rules.values())
    runs = rules["runs-aligned-bam-lifecycle"]
    assert runs["Prefix"] == "runs/"
    assert runs["ObjectSizeGreaterThan"] == 100 * 1024 * 1024
    assert "TagFilters" not in runs
    assert runs["Transitions"] == [{"StorageClass": "GLACIER_IR", "TransitionInDays": 30}]
    # `aws cleanup-s3` owns run-BAM deletion (it keeps blessed-golden run trees), so
    # no enabled rule whose prefix covers runs/ may expire current versions.
    for rule in rules.values():
        prefix = rule.get("Prefix", "")
        if rule["Status"] == "Enabled" and (
            "runs/".startswith(prefix) or prefix.startswith("runs/")
        ):
            assert "ExpirationInDays" not in rule, rule["Id"]
            assert "ExpirationDate" not in rule, rule["Id"]
    # The housekeeping rules cover the whole bucket: no prefix, size or tag filter.
    for rule_id in ("expire-noncurrent-versions", "abort-incomplete-multipart-uploads"):
        rule = rules[rule_id]
        assert rule.get("Prefix", "") == "", rule_id
        assert "TagFilters" not in rule, rule_id
        assert "ObjectSizeGreaterThan" not in rule, rule_id
        assert "ObjectSizeLessThan" not in rule, rule_id
    noncurrent = rules["expire-noncurrent-versions"]
    assert noncurrent["NoncurrentVersionExpiration"] == {"NoncurrentDays": 7}
    # Tiering covers every prefix but skips objects too small for its monitoring fee to pay off.
    tiering = rules["intelligent-tiering"]
    assert tiering.get("Prefix", "") == ""
    assert "TagFilters" not in tiering
    assert tiering["ObjectSizeGreaterThan"] == 1024 * 1024
    assert tiering["Transitions"] == [
        {"StorageClass": "INTELLIGENT_TIERING", "TransitionInDays": 0}
    ]
    multipart = rules["abort-incomplete-multipart-uploads"]
    assert multipart["AbortIncompleteMultipartUpload"] == {"DaysAfterInitiation": 7}


def test_golden_bams_move_to_glacier_ir_and_never_expire(tmp_path: Path) -> None:
    """Old goldens are kept (any release stays reproducible) but move to Glacier IR.

    Gate #2 reads only the current golden, which a release cadence under 30 days
    keeps in Intelligent-Tiering's frequent-access tier; older goldens move to
    Glacier IR and are never expired.
    """
    lifecycle = _bucket_lifecycle(tmp_path)
    rules = {r["Id"]: r for r in lifecycle["Rules"]}  # type: ignore[attr-defined]
    golden = rules["golden-bam-archive"]
    assert golden["Status"] == "Enabled"
    assert golden["Prefix"] == "golden/"
    assert golden["ObjectSizeGreaterThan"] == 100 * 1024 * 1024
    assert "TagFilters" not in golden
    assert golden["Transitions"] == [{"StorageClass": "GLACIER_IR", "TransitionInDays": 30}]
    # No enabled rule whose prefix covers golden/ may expire current versions.
    for rule in rules.values():
        prefix = rule.get("Prefix", "")
        if rule["Status"] == "Enabled" and (
            "golden/".startswith(prefix) or prefix.startswith("golden/")
        ):
            assert "ExpirationInDays" not in rule, rule["Id"]
            assert "ExpirationDate" not in rule, rule["Id"]


_PULL_ACTIONS = {
    "ecr:BatchGetImage",
    "ecr:GetDownloadUrlForLayer",
    "ecr:BatchCheckLayerAvailability",
}


def _repository_policies(out_dir: Path) -> dict[str, object]:
    template = json.loads((out_dir / "BwaMem3BenchStorage.template.json").read_text())
    return {
        r["Properties"]["RepositoryName"]: r["Properties"].get("RepositoryPolicyText")
        for r in template["Resources"].values()
        if r["Type"] == "AWS::ECR::Repository"
    }


def test_both_repositories_grant_pull_only_to_the_configured_accounts(tmp_path: Path) -> None:
    """A hand-set grant is deleted by the next deploy; the stack must declare it."""
    out_dir = tmp_path / "cdk.out"
    accounts = ["111111111111", "222222222222"]
    _synth(out_dir, {"pull_account_ids": ",".join(accounts)})
    policies = _repository_policies(out_dir)
    assert set(policies) == {"bwa-mem3-bench", "bwa-mem3-bench-base"}
    for name, policy in policies.items():
        assert isinstance(policy, dict), name
        statements = policy["Statement"]
        granted = [json.dumps(s["Principal"]["AWS"]) for s in statements]
        assert len(granted) == len(accounts), name
        for account in accounts:
            assert sum(account in principal for principal in granted) == 1, (name, account)
        for statement in statements:
            assert statement["Effect"] == "Allow"
            assert set(statement["Action"]) == _PULL_ACTIONS, name


def test_list_form_of_pull_accounts_grants_the_same(tmp_path: Path) -> None:
    out_dir = tmp_path / "cdk.out"
    _synth(out_dir, {"pull_account_ids": ["111111111111", "111111111111"]})
    for policy in _repository_policies(out_dir).values():
        assert isinstance(policy, dict)
        assert len(policy["Statement"]) == 1, "a repeated account is granted once"
        assert "111111111111" in json.dumps(policy["Statement"])


def test_explicitly_empty_pull_accounts_synth_no_policy_and_warn(tmp_path: Path) -> None:
    out_dir = tmp_path / "cdk.out"
    _synth(out_dir, {"pull_account_ids": ""})
    assert all(policy is None for policy in _repository_policies(out_dir).values())
    metadata = (out_dir / "BwaMem3BenchStorage.metadata.json").read_text()
    assert "pull_account_ids is empty" in metadata


@pytest.mark.parametrize(
    ("context", "message"),
    [
        ({}, "pull_account_ids is not set"),
        ({"pull_account_ids": "not-an-account"}, "must be 12-digit AWS account IDs"),
        ({"pull_account_ids": "\u0661" * 12}, "must be 12-digit AWS account IDs"),
    ],
)
def test_pull_accounts_must_be_set_to_account_ids(
    tmp_path: Path, context: dict[str, object], message: str
) -> None:
    """Unset fails rather than deploying a stack that deletes the grant."""
    with pytest.raises(subprocess.CalledProcessError) as exc:
        _synth(tmp_path / "cdk.out", context)
    assert message in exc.value.stderr
