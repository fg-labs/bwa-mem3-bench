"""CDK app entrypoint for bwa-mem3-bench."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import aws_cdk as cdk
from aws_cdk import Tags

from stacks import BatchStack, StorageStack


PROJECT_NAME = "bwa-mem3-bench"


_ACCOUNT_ID_RE = re.compile(r"[0-9]{12}")
_CONTEXT_FILE = Path(__file__).resolve().parent / "cdk.context.json"
# How the CDK CLI hands context to the app; when either is set, the CLI has
# already merged cdk.context.json in.
_CONTEXT_ENV_VARS = ("CDK_CONTEXT_JSON", "CONTEXT_OVERFLOW_LOCATION_ENV")
_PULL_ACCOUNTS_HELP = (
    'set "pull_account_ids" in cdk/cdk.context.json (gitignored), e.g. '
    '{"pull_account_ids": "123456789012"}, or pass -c pull_account_ids=<id>[,<id>...]; '
    'use "" if no other account pulls the images'
)


def _pull_account_ids(app: cdk.App) -> tuple[str, ...]:
    """The accounts allowed to pull the bench images, from the `pull_account_ids` context.

    The CDK CLI passes `cdk/cdk.context.json` to the app through
    ``CDK_CONTEXT_JSON`` (or a file it names); a plain `python app.py`
    (`pixi run cdk-synth`) gets neither, so only then is the file read directly.
    The key must be set: deploying without it would delete an existing grant, and
    a synth warning does not stop a deploy. An explicit empty value means no
    other account pulls the images.

    :raises SystemExit: if the key is unset or names something other than account IDs.
    """
    value = app.node.try_get_context("pull_account_ids")
    context_passed = any(var in os.environ for var in _CONTEXT_ENV_VARS)
    if value is None and not context_passed and _CONTEXT_FILE.is_file():
        try:
            value = json.loads(_CONTEXT_FILE.read_text()).get("pull_account_ids")
        except (json.JSONDecodeError, AttributeError) as e:
            raise SystemExit(f"{_CONTEXT_FILE} is not a JSON object: {e}") from e
    if value is None:
        raise SystemExit(f"pull_account_ids is not set: {_PULL_ACCOUNTS_HELP}")
    items = value if isinstance(value, list) else str(value).split(",")
    ids = tuple(dict.fromkeys(str(item).strip() for item in items if str(item).strip()))
    bad = [i for i in ids if not _ACCOUNT_ID_RE.fullmatch(i)]
    if bad:
        raise SystemExit(f"pull_account_ids must be 12-digit AWS account IDs, got {bad}")
    return ids


def main() -> None:
    outdir = os.environ.get("CDK_OUTDIR", "cdk.out")
    app = cdk.App(outdir=outdir)
    env = cdk.Environment(region="us-east-1")

    # Optional cost-center tag applied to every resource and propagated to the
    # coordinator job definition so spawned worker jobs inherit it. Pass via
    #   cdk deploy -c cost_center="Your Cost Center"
    # or set CDK_CONTEXT_JSON='{"cost_center":"..."}' before invoking the app.
    cost_center = app.node.try_get_context("cost_center")

    # Accounts allowed to pull the bench images (both ECR repos), e.g. the
    # account of a separate workflow-runner deployment. Required, so a deploy
    # from a checkout that lacks it fails instead of deleting their grant.
    pull_account_ids = _pull_account_ids(app)

    storage = StorageStack(
        app,
        "BwaMem3BenchStorage",
        env=env,
        project_name=PROJECT_NAME,
        description=f"{PROJECT_NAME} S3 bucket + ECR repo + job role",
        pull_account_ids=pull_account_ids,
    )
    if not pull_account_ids:
        cdk.Annotations.of(storage).add_warning(
            "pull_account_ids is empty: no other account may pull the bench images, and "
            "deploying removes any cross-account pull grant the repositories carry."
        )

    batch = BatchStack(
        app,
        "BwaMem3BenchBatch",
        env=env,
        project_name=PROJECT_NAME,
        job_role=storage.job_role,
        execution_role=storage.execution_role,
        instance_profile=storage.instance_profile,
        bucket_name=storage.bucket.bucket_name,
        ecr_repo_uri=storage.ecr_repo.repository_uri,
        cost_center=cost_center,
        description=f"{PROJECT_NAME} five spot compute envs + queues + coordinator",
    )

    for stack in (storage, batch):
        Tags.of(stack).add("Project", PROJECT_NAME)
        if cost_center:
            Tags.of(stack).add("Cost Center", cost_center)

    app.synth()


if __name__ == "__main__":
    main()
