# Image builds

The benchmark runs from two images: a base image and a per-SHA image built
`FROM` it. Both are normally built by the `build-image` CI workflow.

## Base image

`pixi run python -m bwa_mem3_bench.cli build-base --image-name <ecr-uri> --push`,
needed after bumping a pin in `docker/build-arg-defaults.env` or editing
`docker/Dockerfile.base`, and also when the current base tag has expired: the
base repo keeps tagged images for 365 days, so a recipe and pins left unchanged
for a year leave per-SHA builds with no base to pull until it is rebuilt. The base
carries the clang toolchain, the Rust toolchains, the upstream bwa-mem2 build and
the pinned cargo tools (tricord/holodeck/fgumi/tachyon): everything
`FG_LABS_SHA` does not invalidate. Its tag is content-addressed over the recipe
plus those pins (`bwa_mem3_bench/base_image.py`), so a bump publishes a new tag
and leaves older images rebuildable. It lives in its own ECR repo
(`<ecr-uri>-base`) so the benchmark repo's tagged-image retention rule never
reaps a rarely rebuilt base.

## Local builds

A `docker-container` builder runs in its own container with its own image
store, so it cannot see a locally `--load`ed base: `FROM ${BASE_IMAGE}` becomes
a registry pull and fails with `pull access denied ... insufficient_scope`,
which looks like an ECR auth problem and is not one. To test the two-stage build
entirely locally, run both halves on a `docker`-driver builder
(`BUILDX_BUILDER=desktop-linux`); the GC ceiling in `docker/buildkitd.toml`
applies only to the `docker-container` driver, so it does not bind there.

## CI builds

`gh workflow run build-image.yml -f target=per-sha -f fg_labs_sha=<sha>` (or
`-f target=base`). It builds `linux/amd64` on `ubuntu-24.04` and `linux/arm64`
on `ubuntu-24.04-arm`, so neither half is emulated. Building both locally would
run amd64 under QEMU, 5-15x slower for a C++ compile.

The two legs push `<tag>-amd64` / `<tag>-arm64`, and a `join` job assembles them
with `docker buildx imagetools create` (metadata only). Only `target=per-sha`
with `make_target=default` also applies `:latest` to the manifest list;
`target=base` and `make_target=lto-build` publish their respective tags without
updating `:latest`. `cli build --arch-tag` suffixes a leg's tag and refuses an
arch that disagrees with `--platforms`; joining a mislabelled leg would
advertise an arm64 image as `linux/amd64` and only fail on a worker with an
exec-format error. The `build-tuned` job builds the Graviton4
`<tag>-neoverse-v2` variant, where `<tag>` carries any `-<make_target>` suffix:
`<sha>-neoverse-v2` by default, `<sha>-lto-build-neoverse-v2` with
`make_target=lto-build`.

The per-arch tags stay in ECR on purpose: the manifest list references them, and
lifecycle rule 1 expires untagged images after 7 days, so untagging them after
the join would break every image a week later. That is why the benchmark repo
keeps 120 tagged images (4 tags per SHA).

## Credentials and the environment gate

The workflow assumes `bwa-mem3-bench-image-build-role` via GitHub OIDC; nothing
lives in repository secrets. After `cdk deploy`, one setup step:
`gh variable set AWS_IMAGE_BUILD_ROLE_ARN --body <ImageBuildRoleArn from cdk outputs>`.
The CDK storage stack declares the account's GitHub OIDC provider (retained on
delete, since it is an account-level singleton), so don't create one by hand.

The role's trust policy pins the subject to
`repo:fg-labs/bwa-mem3-bench:environment:image-build`, and the credentialed
jobs declare `environment: image-build`. Keep that scope and the environment's
required reviewers: this repo is public and the role can push images the fleet
then executes, so the approval gate is what stands in for a branch pin. A
wildcarded repo or an `aud`-only condition would let any repository assume the
role. A fork cannot reach the role through this workflow: it runs only on
`workflow_dispatch`, which needs write access to this repo, and every
credentialed job still waits for an environment reviewer. The environment scope
is also what lets you test from a branch
(`gh workflow run build-image.yml --ref my-branch`): it runs as written on that
branch and pauses before the credentialed jobs for approval.

A required reviewer can approve from the CLI:

```bash
RUN=<run-id>
ENV_ID=$(gh api repos/fg-labs/bwa-mem3-bench/actions/runs/$RUN/pending_deployments \
    -q '.[] | select(.environment.name == "image-build") | .environment.id')
gh api -X POST repos/fg-labs/bwa-mem3-bench/actions/runs/$RUN/pending_deployments \
    -F "environment_ids[]=$ENV_ID" -f state=approved -f comment="<why>"
```

One approval releases every job waiting at that moment (`build` x2 and
`build-tuned`). `join` declares the same environment but queues only after the
builds finish, so expect to approve a second time.

## Re-running a failed leg

Prefer "Re-run failed jobs". Base tags are immutable, so re-running a leg that
already pushed errors out. The benchmark repo is mutable (the coordinator
resolves `:latest`), so a `per-sha` re-run silently overwrites. The rebuild
checks out the same source, but it may pick up a newer `debian:bookworm-slim`,
Debian packages or Python dependencies, so the image is not guaranteed to be
identical, and a `<sha>` tag is not proof it was built exactly once.

## Untrusted inputs

`fg_labs_sha` is validated as 40 hex chars in `prepare` (the job with no
credentials) and in `sha_image_tag()`, and every `${{ }}` value reaches the
shell via `env:`. `FG_LABS_SHA` becomes a `--build-arg` that `docker/Dockerfile`
expands into a `git checkout`, and the credentialed jobs hold an ECR token valid
for 12 hours, so exfiltration is the risk that bounds the design. `make_target`
is a `choice` input rather than free text for the same reason: the Python
allowlist in `build()` runs long after the shell has seen the value.
