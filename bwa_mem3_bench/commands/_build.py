"""`build` — build the multi-arch Docker image for a given fg-labs SHA."""

from __future__ import annotations

import platform
import re
import subprocess
import sys

from bwa_mem3_bench import REPO_ROOT, _build_arg_default
from bwa_mem3_bench import minibwa_sha as _pinned_minibwa_sha
from bwa_mem3_bench.base_image import base_image_tag, base_image_uri, base_pins
from bwa_mem3_bench.commands._run import run_cmd
from bwa_mem3_bench.workflow_config import (
    ARM_CPU_TUNINGS,
    ARM_PLATFORM,
    X86_PLATFORM,
    variant_platform,
)

#: Platforms an image must carry to run on the whole bench fleet: x86 (c6a/c7i/c7a)
#: and Graviton (c7g/c8g). Only meaningful for images that get pushed to ECR.
FLEET_PLATFORMS = f"{X86_PLATFORM},{ARM_PLATFORM}"

#: A full git object name: exactly 40 lowercase hex characters.
#:
#: Enforced because `FG_LABS_SHA` is not merely a label. It becomes a Docker
#: `--build-arg` that `docker/Dockerfile` expands into a `git fetch` and
#: `git checkout` shell command, and it becomes part of a published image tag. A
#: value carrying shell metacharacters could therefore run inside the builder and
#: bake whatever it produced into an image the benchmark fleet then executes.
#: The Dockerfile quotes those expansions as well -- two layers, because the CLI
#: is reachable from a laptop and the Dockerfile from any other caller.
#: Abbreviated SHAs are rejected too: the tag is how a benchmark result is
#: attributed to a commit, and two different abbreviations of one commit would
#: publish as two unrelated images.
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")

#: `platform.machine()` values mapped onto the OCI architecture names buildx wants.
_OCI_ARCH_BY_MACHINE = {
    "x86_64": "amd64",
    "amd64": "amd64",
    "aarch64": "arm64",
    "arm64": "arm64",
}


#: The buildx driver `docker/buildkitd.toml` binds to. A `--config` is only read
#: by a builder that runs its own buildkitd, which is what this driver does; the
#: `docker` driver shares the daemon's built-in builder and ignores the file.
GC_BOUND_BUILDX_DRIVER = "docker-container"

#: The builder `pixi run docker-builder-create` makes, i.e. the only one this repo
#: knows was created WITH `--config docker/buildkitd.toml`. The driver alone is not
#: sufficient: a hand-rolled `docker-container` builder has the right driver and no
#: config, so its cache is unbounded exactly like the default builder's.
GC_BOUND_BUILDX_BUILDER = "bwa-mem3-bench-builder"

#: Seconds to wait for the advisory driver probe. An unresponsive daemon must not
#: stall a build on a check that only prints a warning.
_BUILDER_PROBE_TIMEOUT_S = 5


def _native_platform() -> str:
    """Return the OCI platform string for the machine running the build.

    Resolved from `platform.machine()` rather than by shelling out to
    `docker version`, so it stays usable under --dry-run and in tests.

    :return: e.g. `linux/arm64` on Apple Silicon, `linux/amd64` on an x86 host.
    :raises ValueError: if the machine type is empty or not a known architecture.
    """
    machine = platform.machine().lower()
    # `platform.machine()` is documented to return an EMPTY STRING when the value
    # cannot be determined, and it returns plenty of arches buildx has no business
    # building for (i386, ppc64le). Forwarding either produces `--platform linux/`
    # or `--platform linux/ppc64le`, and buildx's own error names neither the
    # empty value nor where it came from.
    if machine not in _OCI_ARCH_BY_MACHINE:
        raise ValueError(
            f"cannot map this host's architecture to an OCI platform: "
            f"platform.machine() returned {platform.machine()!r}. "
            f"Known values: {sorted(_OCI_ARCH_BY_MACHINE)}. "
            "Pass --platforms explicitly to build for a specific platform."
        )
    return f"linux/{_OCI_ARCH_BY_MACHINE[machine]}"


def _warn_if_builder_is_not_gc_bounded(*, dry_run: bool) -> None:
    """Warn when the active buildx builder ignores `docker/buildkitd.toml`.

    That config is the only thing bounding this repo's build cache, and it binds
    ONLY to a `docker-container` builder created with `--config`. Every other
    builder -- the daemon's default, anything selected via `BUILDX_BUILDER` --
    silently ignores it, so the cache grows without bound exactly as it did
    before the config existed. The failure has no symptom until the disk is full,
    which is how it reached ~95 GB unnoticed, so it is worth a line on stderr.

    Advisory only: a wrong builder is not a reason to refuse a build, and the
    driver probe needs a live daemon that `--dry-run` should not require.

    :param dry_run: skip the probe entirely.
    """
    if dry_run:
        return
    try:
        probe = subprocess.run(
            ["docker", "buildx", "inspect", "--format", "{{.Name}} {{.Driver}}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=_BUILDER_PROBE_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        # An unresponsive or absent docker must not stall the build on a check
        # that only ever prints a warning.
        return
    # A failed probe means no daemon or no such builder; the build itself is
    # about to report that far better than a warning would.
    if probe.returncode != 0:
        return

    name, _, driver = probe.stdout.strip().partition(" ")
    if not driver:
        return

    if driver != GC_BOUND_BUILDX_DRIVER:
        reason = (
            f"the active buildx builder {name!r} uses the {driver!r} driver, and "
            f"only the {GC_BOUND_BUILDX_DRIVER!r} driver reads a --config"
        )
    elif name != GC_BOUND_BUILDX_BUILDER:
        # Right driver, unknown provenance. buildx does not report which config
        # file a builder was created with, so a `docker-container` builder that
        # is not the one `docker-builder-create` makes cannot be assumed to carry
        # the ceiling -- and silently assuming it would defeat the check.
        reason = (
            f"the active buildx builder {name!r} has the right driver but is not "
            f"{GC_BOUND_BUILDX_BUILDER!r}, so it may have been created without "
            "`--config docker/buildkitd.toml`"
        )
    else:
        return

    print(
        f"warning: {reason}. docker/buildkitd.toml's cache ceiling may NOT apply, "
        "leaving this build's layers unbounded. Create or select the project "
        "builder with `pixi run docker-builder-create`.",
        file=sys.stderr,
    )


def _ecr_login(image_name: str, *, dry_run: bool) -> None:
    """Authenticate Docker to ECR when `image_name` is an ECR URI."""
    if ".dkr.ecr." not in image_name:
        return  # not an ECR URI
    registry = image_name.split("/", maxsplit=1)[0]  # "<acct>.dkr.ecr.<region>.amazonaws.com"
    region = registry.split(".")[3]
    login_cmd = (
        f"aws ecr get-login-password --region {region} | "
        f"docker login --username AWS --password-stdin {registry}"
    )
    if dry_run:
        print(f"[dry-run] {login_cmd}")
        return
    subprocess.run(["bash", "-c", login_cmd], check=True)


def _image_in_local_daemon(image: str) -> bool:
    """Return whether `image` is present in the local Docker daemon's image store.

    :param image: full image reference.
    :return: True if `docker image inspect` finds it.
    """
    return (
        subprocess.run(
            ["docker", "image", "inspect", image],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def _base_image_is_resolvable(base_image: str) -> bool:
    """Return whether `base_image` can actually be fetched right now.

    Used only on the failure path, to decide whether a failed build is plausibly
    a base-resolution failure at all. A compile error inside the build is far
    more common than an unresolvable base, and appending the base-image
    diagnosis to a broken C++ compile sends the reader somewhere useless.

    Parsing buildx's output would be the obvious test and is not available:
    `run_cmd` streams rather than captures, precisely so a long build shows
    progress. So this asks the registry instead. It costs a round-trip, but only
    after a build has ALREADY failed -- never on the happy path, which is what
    the original "no pre-flight" reasoning was protecting.

    :param base_image: full image reference.
    :return: True if present locally or resolvable in its registry.
    """
    if _image_in_local_daemon(base_image):
        return True
    try:
        probe = subprocess.run(
            ["docker", "manifest", "inspect", base_image],
            capture_output=True,
            check=False,
            timeout=_BUILDER_PROBE_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        # Unknown. Prefer offering the diagnosis over withholding it: the caller
        # is already looking at a failure, and a hint that turns out not to apply
        # is cheaper than a missing one that did.
        return False
    return probe.returncode == 0


def _explain_base_image_failure(base_image: str) -> str:
    """Return guidance for a build that failed while resolving BASE_IMAGE.

    buildx's own error for this is `pull access denied ... insufficient_scope`,
    which points at authentication and not at the actual cause. There are two
    distinct causes and they need opposite fixes, so name which one applies.

    :param base_image: the base image reference the build was given.
    :return: a message naming the cause and the remedy.
    """
    if _image_in_local_daemon(base_image):
        return (
            f"\n\nThe build could not resolve BASE_IMAGE={base_image}, but that image "
            "IS in your local Docker daemon.\n"
            "The active buildx builder almost certainly uses the `docker-container` "
            "driver, which runs in its own container with its own image store and so "
            "cannot see locally-loaded images -- it tries to PULL them instead.\n"
            "Either:\n"
            "  - push the base so any builder can fetch it:  "
            "pixi run build-docker-base --image-name <ecr-uri>\n"
            "  - or build on a `docker`-driver builder, which shares the daemon's "
            "store:  BUILDX_BUILDER=desktop-linux pixi run ...\n"
            "Note the GC ceiling in docker/buildkitd.toml only binds to the "
            "`docker-container` driver, so the second option trades the cache bound "
            "for local convenience."
        )
    return (
        f"\n\nThe build could not resolve BASE_IMAGE={base_image}, and it is not in "
        "your local Docker daemon either.\n"
        "The base image tag is content-addressed over docker/Dockerfile.base and the "
        "pins in docker/build-arg-defaults.env, so editing either publishes a NEW tag "
        "that has to be built and pushed:\n"
        "  pixi run build-docker-base --image-name <ecr-uri>"
    )


def _check_full_sha(name: str, value: str) -> None:
    """Reject a commit SHA that is not a full 40-character hex object name.

    :param name: parameter name, for the error message.
    :param value: the candidate SHA.
    :raises ValueError: if `value` is not 40 lowercase hex characters.
    """
    if not _FULL_SHA.match(value):
        raise ValueError(
            f"{name} must be a full 40-character lowercase hex commit SHA, got {value!r}. "
            "It is expanded into a shell command inside the image build and "
            "becomes part of the published tag, so abbreviations and anything "
            "non-hex are refused."
        )


def sha_image_tag(
    *,
    fg_labs_sha: str,
    baseline_arch: str = "",
    make_target: str = "",
    arch_tag: str = "",
) -> str:
    """Return the tag a per-SHA build publishes.

    Suffix order is `make_target`, then `baseline_arch`, then `arch_tag`.

    `make_target` comes first because that is how workers compose the tag they
    pull: `submit --make-target` makes the coordinator's image tag
    `<sha>-<make_target>` (docker/coordinator-entrypoint.sh), and
    `Arch.image_uri` then appends `-<baseline_arch>`. Any other order publishes
    a host-locked build-variant image under a tag no worker requests.

    `arch_tag` goes last, so stripping it off the end yields the tag the manifest
    list will carry. A join step can therefore name its per-architecture sources
    by appending to the final tag rather than splicing into the middle of it.

    Shared with the `image-tag` subcommand so that a caller which needs to know
    the tag in advance -- the manifest-list join in
    `.github/workflows/build-image.yml` -- derives it from this function instead
    of reimplementing the suffix rules and drifting from them.

    :param fg_labs_sha: fg-labs/bwa-mem3 commit SHA.
    :param baseline_arch: x86 SIMD tier or arm64 core tuning the image is
        host-locked to, if any.
    :param make_target: fg-labs/bwa-mem3 Makefile target, if not the default.
    :param arch_tag: architecture name, when one architecture is built per push.
    :return: the tag, sans repository and sans a leading colon.
    :raises ValueError: if `fg_labs_sha` is not a full 40-char hex SHA.
    """
    _check_full_sha("fg_labs_sha", fg_labs_sha)
    suffix_parts = [part for part in (make_target, baseline_arch, arch_tag) if part]
    suffix = "-" + "-".join(suffix_parts) if suffix_parts else ""
    return f"{fg_labs_sha}{suffix}"


def image_tag(
    *,
    fg_labs_sha: str | None = None,
    base: bool = False,
    baseline_arch: str = "",
    make_target: str = "",
) -> None:
    """Print the tag a build would publish, without building anything.

    Exists because the base image's tag is content-addressed over
    ``docker/Dockerfile.base`` and the pins in
    ``docker/build-arg-defaults.env``, so it cannot be known by reading the
    command line. Two callers need it: a human asking "which base tag does my
    build want?" after a pin bump, and the manifest-list join in CI, which has
    to name the tag its per-architecture legs pushed under.

    :param fg_labs_sha: fg-labs/bwa-mem3 commit SHA. Required unless ``base``.
    :param base: print the builder base image's content-addressed tag instead.
    :param baseline_arch: x86 SIMD tier or arm64 core-tuning suffix, matching
        ``build``'s.
    :param make_target: Makefile target suffix, matching ``build``'s.
    :raises ValueError: if neither or both of ``fg_labs_sha`` and ``base`` are given.
    """
    if bool(fg_labs_sha) == bool(base):
        raise ValueError("pass exactly one of --fg-labs-sha or --base")
    if base:
        print(base_image_tag())
        return
    print(
        sha_image_tag(
            fg_labs_sha=str(fg_labs_sha),
            baseline_arch=baseline_arch,
            make_target=make_target,
        )
    )


def _check_arch_tag(arch_tag: str, resolved_platforms: str) -> None:
    """Reject an `arch_tag` that does not describe the platform actually being built.

    The tag suffix is what a later `imagetools create` uses to decide which
    single-platform push belongs in which slot of the manifest list. Get it wrong
    and the join succeeds, producing a manifest list whose `amd64` entry holds an
    arm64 image -- so the build is green, ECR looks right, and every worker on one
    architecture dies with an exec-format error at run time. Nothing downstream can
    catch that, which is why it is caught here.

    :param arch_tag: architecture name that will be appended to the pushed tag.
    :param resolved_platforms: the platform value handed to buildx.
    :raises ValueError: if `arch_tag` is set alongside several platforms, or names
        an architecture other than the one being built.
    """
    if not arch_tag:
        return
    if "," in resolved_platforms:
        raise ValueError(
            f"--arch-tag {arch_tag} builds one architecture per invocation, but "
            f"--platforms is {resolved_platforms}. A multi-platform build already "
            "produces a manifest list and needs no per-arch tag."
        )
    built = resolved_platforms.split("/")[1] if "/" in resolved_platforms else resolved_platforms
    if arch_tag != built:
        raise ValueError(
            f"--arch-tag {arch_tag} disagrees with --platforms {resolved_platforms}, "
            f"which builds {built}. Joining a mislabelled push into a manifest list "
            "yields an image that runs on neither architecture reliably."
        )


def _resolve_platforms(platforms: str | None, *, push: bool, baseline_arch: str) -> str:
    """Return the buildx platform value for a per-SHA (or base) build.

    A portable build defaults to the whole fleet when pushed and to the host's
    own architecture otherwise. A multi-arch build is only worth its cost when
    the result is pushed as a manifest list for the fleet to pull; a local build
    that is neither pushed nor loaded leaves its layers in the build cache and
    nowhere else, so defaulting to both architectures there is pure cache growth.

    The default is short-circuited, so `_native_platform()` runs ONLY when no
    override was given. Evaluating it eagerly would make an unmappable host arch
    raise even when `--platforms` was passed -- which is precisely the escape
    hatch that error message recommends, so it has to still work on such a host.

    A host-locked variant (see `variant_platform`) has exactly one valid platform,
    so it defaults to that and refuses any other: the other half of a fleet build
    would ignore the variant's build-args and publish a generic binary under the
    variant's tag, which a worker of that architecture could then pull.

    :param platforms: the explicit ``--platforms`` value, if any.
    :param push: whether the build is pushed (selects the fleet default).
    :param baseline_arch: the host-locked variant being built, or "" for portable.
    :return: the resolved platform value.
    :raises ValueError: if a host-locked variant is asked to build another platform.
    """
    built_for = variant_platform(baseline_arch)
    if built_for is None:
        return platforms or (FLEET_PLATFORMS if push else _native_platform())
    resolved = platforms or built_for
    if resolved != built_for:
        raise ValueError(
            f"--baseline-arch {baseline_arch} is host-locked to {built_for} and "
            f"builds only that platform, but --platforms is {resolved}."
        )
    return resolved


def _variant_build_args(baseline_arch: str) -> dict[str, str]:
    """The Dockerfile build-args that select a host-locked variant ("" = portable).

    An arm64 tuning travels as ``TUNE_ARM_CPU`` / ``TUNE_ARM_CACHE_LINE``, never
    as ``BASELINE_ARCH``, which the Dockerfile reads as an x86 tier. Every key is
    always passed, empty when unused, so the Dockerfile never falls back to an ARG
    default that differs from what this build meant. ``IMAGE_VARIANT`` is baked
    into the image for ``emit-host-meta`` to record.

    :param baseline_arch: the host-locked variant, or "" for the portable image.
    :return: build-arg name -> value.
    """
    arm_cache_line = ARM_CPU_TUNINGS.get(baseline_arch)
    is_arm = arm_cache_line is not None
    return {
        "BASELINE_ARCH": "" if is_arm else baseline_arch,
        "TUNE_ARM_CPU": baseline_arch if is_arm else "",
        "TUNE_ARM_CACHE_LINE": str(arm_cache_line) if is_arm else "",
        "IMAGE_VARIANT": baseline_arch,
    }


def build(  # noqa: PLR0913
    *,
    fg_labs_sha: str,
    minibwa_sha: str | None = None,
    base_image: str | None = None,
    platforms: str | None = None,
    image_name: str = "bwa-mem3-bench",
    baseline_arch: str = "",
    make_target: str = "",
    arch_tag: str = "",
    push: bool = False,
    load: bool = False,
    also_tag_latest: bool = True,
    dry_run: bool = False,
) -> None:
    """Build the bwa-mem3-bench Docker image for a given fg-labs SHA.

    :param fg_labs_sha: fg-labs/bwa-mem3 commit SHA.
    :param minibwa_sha: lh3/minibwa commit SHA recorded as the image's
        ``MINIBWA_SHA`` build-arg label. Defaults to the canonical pin in
        ``docker/build-arg-defaults.env`` (which must match the vendored
        ``vendor/minibwa`` submodule commit — the real source of truth).
        Pass explicitly only to override the label.
    :param base_image: full reference of the builder base image to build FROM.
        Defaults to the sibling ECR repository at the content-addressed tag
        derived from ``docker/Dockerfile.base`` and the pins in
        ``docker/build-arg-defaults.env`` (see ``bwa_mem3_bench.base_image``).
        The base must already exist in the registry -- build and push it with
        ``cli build-base --push`` after any pin bump or edit to
        ``Dockerfile.base``, which both change the computed tag.
    :param platforms: comma-separated platforms for buildx. Defaults to the
        whole fleet (`linux/amd64,linux/arm64`) when ``push`` is set, and to
        the host's own architecture otherwise. Building both architectures is
        only useful for an image that will actually be pulled by both x86 and
        Graviton workers; for a local build it doubles the layers deposited in
        the build cache and, on Apple Silicon, runs the amd64 half under QEMU
        emulation for no benefit. Pass explicitly to override either default.
    :param image_name: image name, sans `:<tag>`. Use an ECR URI to tag for
        push, e.g. `<account-id>.dkr.ecr.<region>.amazonaws.com/bwa-mem3-bench`.
    :param baseline_arch: fg-labs/bwa-mem3 ``BASELINE_ARCH`` build-arg
        (e.g. ``avx2``, ``avx512bw``). Empty string means "no override" — the
        upstream default is used and the image stays portable across x86
        SIMD tiers. When set, the image is host-locked to that tier or
        higher and the SHA tag is suffixed (e.g. ``<sha>-avx512bw``); the
        portable ``:latest`` tag is NOT updated to avoid clobbering it with
        a host-locked variant. An x86 tier builds ``linux/amd64`` only (the
        default when ``platforms`` is unset; any other platform is refused).
        Every x86 arch in ``config/archs.yaml`` is currently parked at
        ``baseline_arch=""`` — empirical data showed the avx512bw variant
        is not a perf win on this workload (see the fg-labs/bwa-mem3 AVX-512
        baseline-build Phase C benchmarking). The flag is preserved for
        re-enablement once upstream lands a fix. arm64 is NOT parked: c8g and
        c8g64 pull the ``neoverse-v2`` variant described next.

        A key of ``ARM_CPU_TUNINGS`` (e.g. ``neoverse-v2``) instead builds a
        core-tuned arm64 image: it passes the fg-labs Makefile's ``ARM_CPU``
        and ``ARM_CACHE_LINE``, builds ``linux/arm64`` only (the default when
        ``platforms`` is unset; any other platform is refused), and tags
        ``<sha>-<tuning>`` with ``:latest`` left alone. The tuned binary can
        SIGILL on older ARM cores, so it is never the portable arm64 image.
    :param make_target: fg-labs/bwa-mem3 Makefile target to invoke when
        building. Empty (default) runs ``make`` (target ``all``) and installs
        ``bwa-mem3``. ``lto-build`` runs ``make lto-build`` and installs the
        resulting ``bwa-mem3.lto`` under the canonical path. The SHA tag is
        suffixed (e.g. ``<sha>-lto-build``) and ``:latest`` is NOT updated.
        Used for A/B'ing build-flag perf experiments (LTO, future PGO)
        against the same fg-labs SHA without re-tagging branches upstream.
        The matching ``submit --make-target ...`` propagates the suffix to
        worker image tags.
    :param arch_tag: architecture name to append to the pushed tag, e.g.
        ``amd64``. Set only when building ONE architecture per invocation so
        that a separate step can join the single-platform pushes into a
        manifest list -- which is how the GitHub Actions build works, since
        the two architectures run on different native runners and cannot be
        one buildx invocation. Requires a single ``platforms`` value, and
        forces ``also_tag_latest`` off: a single-platform image published as
        ``:latest`` would be pulled by the whole fleet and fail to execute on
        the other architecture. Leave empty for an ordinary local or
        multi-platform build.
    :param push: push to ECR after build (mutually exclusive with --load).
    :param load: load into local docker (single-arch only).
    :param also_tag_latest: when pushing, also tag + push as `:latest`. The
        coordinator Batch job definition references `:latest`, so every new
        image needs it. Default True; set False to only push the SHA tag.
        Forced False when ``baseline_arch``, ``make_target`` or ``arch_tag``
        is set — a host-locked or build-variant image tagged ``:latest`` would
        silently become the default for any submit that didn't specify the
        matching arg.
    :param dry_run: print the command without executing.
    """
    if push and load:
        raise ValueError("--push and --load are mutually exclusive")

    # Validated FIRST, before the ECR login or anything else with a side effect:
    # both values become unquoted `--build-arg` expansions inside the Dockerfile's
    # shell, so a hostile value must never reach a step that has authenticated.
    _check_full_sha("fg_labs_sha", fg_labs_sha)

    resolved_platforms = _resolve_platforms(platforms, push=push, baseline_arch=baseline_arch)

    # `--load` exports through the docker exporter, which writes into the local
    # daemon's image store -- and that store has no concept of a manifest list. A
    # multi-platform build with --load therefore dies inside buildx with "docker
    # exporter does not currently support exporting manifest lists", after doing
    # all the compiling. Checked here so the failure is instant and says what to
    # do instead. Checked AFTER resolution so an explicit --platforms is caught
    # too, not just a default.
    if load and "," in resolved_platforms:
        raise ValueError(
            f"--load cannot export multiple platforms ({resolved_platforms}): the local "
            "docker image store holds no manifest lists. Build a single platform, or "
            "use --push to publish a manifest list to a registry."
        )

    _check_arch_tag(arch_tag, resolved_platforms)

    make_target = make_target.strip()
    _supported_make_targets = {"", "lto-build"}
    if make_target not in _supported_make_targets:
        raise ValueError(
            f"--make-target must be one of {sorted(_supported_make_targets)}, got {make_target!r}"
        )

    # Default the MINIBWA_SHA label to the canonical pin (build-arg-defaults.env)
    # so a plain `build` matches the vendored submodule without an explicit flag.
    resolved_minibwa_sha = minibwa_sha or _pinned_minibwa_sha()
    _check_full_sha("minibwa_sha", resolved_minibwa_sha)

    # The base image carries every build input FG_LABS_SHA does not invalidate.
    # Its tag is content-addressed over Dockerfile.base plus the pins, so a pin
    # bump or a recipe edit produces a new tag instead of silently reusing a
    # stale toolchain -- but that also means the matching base must have been
    # pushed. `cli build-base --push` does that.
    resolved_base_image = base_image or base_image_uri(image_name)

    # minibwa is vendored as a git submodule (not published as a package,
    # so this is the reproducible way to build it, not a Dockerfile clone).
    # Confirm it has been populated before invoking buildx. Skipped on
    # --dry-run so the print path works on a fresh clone.
    minibwa_makefile = REPO_ROOT / "vendor" / "minibwa" / "Makefile"
    if not dry_run and not minibwa_makefile.is_file():
        raise FileNotFoundError(
            f"vendored minibwa source missing at {minibwa_makefile.parent}; "
            "run `git submodule update --init`."
        )

    # Authenticate whenever ECR is involved AT ALL, not only when pushing. The
    # base image lives in a private ECR repository and buildx must PULL it to
    # satisfy `FROM ${BASE_IMAGE}` before any of this build runs -- so a plain
    # `--load` build against an ECR base fails on an expired credential even
    # though it publishes nothing. `_ecr_login` is a no-op for non-ECR names.
    #
    # Deduped by REGISTRY, not by reference: the base is a sibling repository in
    # the same registry, so one login covers both and a second would just be
    # another `aws ecr get-login-password` round-trip.
    for registry in dict.fromkeys(
        r.split("/", maxsplit=1)[0] for r in (image_name, resolved_base_image)
    ):
        _ecr_login(registry, dry_run=dry_run)

    # Suffix order is make_target first, baseline_arch second, so e.g.
    # `--baseline-arch=avx512bw --make-target=lto-build` produces
    # `<sha>-lto-build-avx512bw` -- the tag a worker composes (see
    # `sha_image_tag`).
    sha_tag = sha_image_tag(
        fg_labs_sha=fg_labs_sha,
        baseline_arch=baseline_arch,
        make_target=make_target,
        arch_tag=arch_tag,
    )

    cmd = [
        "docker",
        "buildx",
        "build",
        "--file",
        "docker/Dockerfile",
        "--platform",
        resolved_platforms,
        # OCI attestation manifests confuse the AWS ECS agent, which then pulls the
        # wrong-arch variant onto Graviton nodes. Plain manifest lists are fine.
        "--provenance=false",
        "--build-arg",
        f"BASE_IMAGE={resolved_base_image}",
        "--build-arg",
        "FG_LABS_REPO=https://github.com/fg-labs/bwa-mem3",
        "--build-arg",
        f"FG_LABS_SHA={fg_labs_sha}",
        *(
            arg
            for name, value in _variant_build_args(baseline_arch).items()
            for arg in ("--build-arg", f"{name}={value}")
        ),
        "--build-arg",
        f"FG_LABS_MAKE_TARGET={make_target}",
        "--build-arg",
        "SAMTOOLS_VERSION=1.23.1",
        "--build-arg",
        f"BWA_VERSION={_build_arg_default('BWA_VERSION')}",
        "--build-arg",
        "BWAMETH_VERSION=0.2.7",
        "--build-arg",
        f"MINIBWA_SHA={resolved_minibwa_sha}",
        "--tag",
        f"{image_name}:{sha_tag}",
    ]
    # Only update :latest for vanilla portable builds. A host-locked avx512bw
    # image tagged :latest would crash all c6a workers on next pull, and an
    # LTO (or other build-flag variant) image tagged :latest would silently
    # become the new "default" for any submit that didn't specify make_target.
    # A single-platform push must never claim :latest -- the coordinator and every
    # worker resolve that tag, so publishing one architecture under it takes the
    # whole fleet down on the other. When arch_tag is set the join step applies
    # :latest to the finished manifest list instead.
    if push and also_tag_latest and not baseline_arch and not make_target and not arch_tag:
        cmd.extend(["--tag", f"{image_name}:latest"])
    if push:
        cmd.append("--push")
    if load:
        cmd.append("--load")
    cmd.append(".")

    _warn_if_builder_is_not_gc_bounded(dry_run=dry_run)

    try:
        run_cmd(cmd, dry_run=dry_run, cwd=REPO_ROOT)
    except subprocess.CalledProcessError as error:
        # Re-raised rather than pre-flighted: a pre-flight would need a registry
        # round-trip on every build to tell "missing" from "unreachable", and
        # would still be wrong whenever the active builder's driver disagreed
        # with what the probe could see. Diagnosing after the fact costs nothing
        # on the happy path and inspects the state that actually failed.
        #
        # Only when the failure LOOKS like base resolution, though: a failed
        # minibwa or bwa-mem3 compile is far more common, and telling someone
        # their BASE_IMAGE could not resolve when their C++ did not compile sends
        # them to the wrong place entirely.
        if not _base_image_is_resolvable(resolved_base_image):
            raise RuntimeError(
                str(error) + _explain_base_image_failure(resolved_base_image)
            ) from error
        raise


def build_base(  # noqa: PLR0913
    *,
    platforms: str | None = None,
    image_name: str = "bwa-mem3-bench",
    arch_tag: str = "",
    push: bool = False,
    load: bool = False,
    dry_run: bool = False,
) -> None:
    """Build the builder base image `docker/Dockerfile` starts FROM.

    The base carries the clang-19 toolchain, the Rust toolchains, the upstream
    bwa-mem2 build and the four cargo-installed pinned tools -- everything
    ``FG_LABS_SHA`` does not invalidate. Rebuild and push it after bumping any
    pin in ``docker/build-arg-defaults.env`` or editing ``Dockerfile.base``;
    both change the content-addressed tag, so the old base stays valid for
    older builds rather than being overwritten.

    :param platforms: comma-separated platforms for buildx. Same defaults as
        :func:`build` -- the whole fleet when pushing, the host's own
        architecture otherwise.
    :param image_name: benchmark image name, sans `:<tag>`. The base is built
        for the sibling repository (``<image_name>-base``), which must exist;
        the CDK storage stack provisions it.
    :param arch_tag: architecture name to append to the pushed tag. Same
        contract as :func:`build`'s -- set it only when building one
        architecture per invocation, for a later manifest-list join. The base
        image has no ``:latest`` to protect, but the mislabelling hazard is
        identical and is checked the same way.
    :param push: push to ECR after build (mutually exclusive with --load).
    :param load: load into local docker (single-arch only).
    :param dry_run: print the command without executing.
    :raises ValueError: if both ``push`` and ``load`` are set.
    """
    if push and load:
        raise ValueError("--push and --load are mutually exclusive")

    resolved_platforms = _resolve_platforms(platforms, push=push, baseline_arch="")

    # Same manifest-list limitation as `build` -- see the comment there.
    if load and "," in resolved_platforms:
        raise ValueError(
            f"--load cannot export multiple platforms ({resolved_platforms}): the local "
            "docker image store holds no manifest lists. Build a single platform, or "
            "use --push to publish a manifest list to a registry."
        )

    _check_arch_tag(arch_tag, resolved_platforms)

    base_tag = base_image_tag()
    target = base_image_uri(image_name, tag=f"{base_tag}-{arch_tag}" if arch_tag else base_tag)

    if push:
        _ecr_login(image_name, dry_run=dry_run)

    cmd = [
        "docker",
        "buildx",
        "build",
        "--file",
        "docker/Dockerfile.base",
        "--platform",
        resolved_platforms,
        # Same rationale as the per-SHA build: OCI attestation manifests confuse
        # the AWS ECS agent into pulling the wrong-arch variant on Graviton.
        "--provenance=false",
    ]
    for name, value in sorted(base_pins().items()):
        cmd.extend(["--build-arg", f"{name}={value}"])
    cmd.extend(["--tag", target])
    if push:
        cmd.append("--push")
    if load:
        cmd.append("--load")
    cmd.append(".")

    # Warned here as well as in `build`, and it matters MORE here: the base is the
    # expensive half (a full upstream bwa-mem2 build plus four cargo installs), so
    # an unbounded builder deposits far more cache per invocation.
    _warn_if_builder_is_not_gc_bounded(dry_run=dry_run)

    run_cmd(cmd, dry_run=dry_run, cwd=REPO_ROOT)
