"""Project Initialization and Host Bootstrap adapters, and the Docker build steps behind the
image lifecycle's build ports."""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NoReturn
from uuid import uuid4

from booley.core import docker_cli
from booley.harness.setup.common import err, hint, info, ok, warn
from booley.harness.setup.docker_image import (
    DOCKER_IMAGE,
    LABEL_FINGERPRINT,
    LOCAL_RUNTIME_BASE_IMAGE,
    remote_tag,
    wheel_build_environment_error,
)
from booley.runtime import host_docker as idk
from booley.runtime import image_lifecycle as runtime_lifecycle
from booley.runtime import project_image
from booley.runtime.booley_dir import resolve_checkout_booley_dir
from booley.runtime.build_stamp import (
    embedded_official_release,
    embedded_payload_fingerprint,
    extracted_development_context,
    resolve_build_commit,
    resolve_payload_fingerprint,
    resolve_source_updated_at,
    runtime_image_build_stamp,
    stamp_constants,
    wheel_embedded_commit,
    wheel_embedded_source_fingerprint,
)
from booley.runtime.docker_build import DockerBuildResult, run_docker_build
from booley.runtime.docker_capacity import (
    BuildEstimateClass,
    DockerBuildPlan,
    DockerBuildRequest,
    DockerCacheEvidence,
    DockerCapacityError,
    ensure_docker_build_capacity,
)
from booley.runtime.guarded_write import SymlinkTargetError, replace_regular_file
from booley.runtime.host_base_acquisition import RuntimeBaseBuildError, acquire, build_timeout
from booley.runtime.image_build_contracts import source_image_build_contracts
from booley.runtime.image_lifecycle import (
    BASE_IMAGE,
    FLAVOR_RECIPES,
    ArtifactPolicy,
    ArtifactSource,
    BuildPort,
    DockerPort,
    ImageLifecycleError,
    ImageNode,
    ImageRole,
    Intent,
    LifecyclePlan,
    LifecycleResult,
    PlanAction,
    PreparedConvergence,
    ProjectImageScope,
    Status,
)
from booley.runtime.image_provenance import (
    LABEL_BUILD_ORIGIN,
    LABEL_PARENT_ARTIFACT,
    LABEL_PARENT_ARTIFACT_KIND,
    LABEL_PAYLOAD_FINGERPRINT,
    LABEL_RECIPE_FINGERPRINT,
    LABEL_RUNTIME_BASE_CONTRACT,
    LABEL_SCHEMA,
    PARENT_ARTIFACT_LOCAL_IMAGE_ID,
    PROVENANCE_SCHEMA,
    resolve_recipe_fingerprint,
)
from booley.runtime.paths import docker_data_dir
from booley.runtime.platform_paths import run_captured_bounded
from booley.runtime.project_resources import own_tag_snapshot, record_superseded_images
from booley.runtime.timefmt import format_duration, utc_now_rfc3339
from booley.runtime.version_attribution import VersionOrigin

logger = logging.getLogger(__name__)


DEFAULT_IMAGE_PULL_TIMEOUT_S = 7200
_WHEEL_GLOB = "booley_rtl-*.whl"


def _expected_version(booley_root: Path) -> str:
    """Version the image built from *booley_root* must advertise."""
    try:
        value = (booley_root / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        value = ""
    if value:
        return value
    import booley

    return booley.__version__


def _image_label(image: str, label: str) -> str | None:
    """Return *image*'s *label* value, or ``None`` if absent/unavailable."""
    try:
        return docker_cli.inspect_label(idk.relay_docker, "image", image, label, timeout=15)
    except (docker_cli.InspectError, subprocess.SubprocessError, FileNotFoundError):
        return None


def _image_build_fingerprint(booley_root: Path) -> str | None:
    """SHA-256 over every source baked into the sandbox image.

    Returns ``None`` when the source tree is absent (e.g. a pip-installed Booley
    with no checkout), which disables the staleness check. Path-then-content is
    hashed so a rename or deletion changes the digest, not just an edit.
    """
    return resolve_payload_fingerprint(booley_root) or embedded_payload_fingerprint()


def _image_build_metadata_args(booley_root: Path) -> list[str]:
    """Docker build args that make image provenance visible in-container."""
    built_at = utc_now_rfc3339()
    is_checkout = (booley_root / ".git").exists()
    values = {
        "BOOLEY_IMAGE_BUILT_AT": built_at,
        "BOOLEY_PAYLOAD_FINGERPRINT": (
            resolve_payload_fingerprint(booley_root) or embedded_payload_fingerprint() or "unknown"
        ),
        "BOOLEY_SOURCE_REVISION": (
            resolve_build_commit(booley_root) if is_checkout else "unknown"
        ),
        "BOOLEY_SOURCE_UPDATED_AT": (
            resolve_source_updated_at(booley_root) if is_checkout else "unknown"
        ),
        "BOOLEY_VERSION": _expected_version(booley_root),
    }
    return [
        item
        for name, value in values.items()
        for item in ("--build-arg", f"{name}={value or 'unknown'}")
    ]


@dataclass(frozen=True)
class _DockerBuildSpec:
    """Inputs that vary between sandbox, runtime-base, and image-lifecycle builds."""

    dockerfile: Path
    context: Path
    exists: bool
    fingerprint: str | None = None
    image: str = DOCKER_IMAGE
    build_note: str = "this can take 20-30 minutes on first build"
    build_contexts: tuple[tuple[str, str], ...] = ()
    build_args: tuple[str, ...] = ()
    parent_artifact: str | None = None
    labels: tuple[tuple[str, str], ...] = ()
    capacity_request: DockerBuildRequest | None = None
    capacity_plan: DockerBuildPlan | None = None
    network: str | None = None


def _image_pull_timeout_seconds() -> int:
    """Return the bounded registry-pull deadline, accepting a host override."""
    raw = os.environ.get("BOOLEY_IMAGE_PULL_TIMEOUT", str(DEFAULT_IMAGE_PULL_TIMEOUT_S))
    try:
        timeout = int(raw)
    except ValueError:
        warn(
            f"invalid BOOLEY_IMAGE_PULL_TIMEOUT={raw!r}; "
            f"using {DEFAULT_IMAGE_PULL_TIMEOUT_S} seconds"
        )
        return DEFAULT_IMAGE_PULL_TIMEOUT_S
    if timeout <= 0:
        warn(
            f"invalid BOOLEY_IMAGE_PULL_TIMEOUT={raw!r}; "
            f"using {DEFAULT_IMAGE_PULL_TIMEOUT_S} seconds"
        )
        return DEFAULT_IMAGE_PULL_TIMEOUT_S
    return timeout


def _try_pull_image(version: str, image: str = DOCKER_IMAGE) -> bool:
    """Pull the published *image* at *version*; the lifecycle adopts it after verification."""
    tag = remote_tag(image, version)
    info(f"trying to pull pre-built image: {tag}")
    timeout = _image_pull_timeout_seconds()
    try:
        result = subprocess.run(["docker", "pull", tag], text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        warn(
            f"pre-built image pull timed out after {timeout} seconds; "
            "override with BOOLEY_IMAGE_PULL_TIMEOUT (seconds)"
        )
        return False
    except (subprocess.SubprocessError, FileNotFoundError) as exc:
        warn(f"pre-built image pull failed for {tag}: {exc}")
        return False
    if result.returncode != 0:
        warn(f"pre-built image pull failed for {tag} (docker exited {result.returncode})")
        return False
    return True


def _local_build_inputs(docker_dir: Path) -> tuple[Path, Path, Path]:
    """Validate and return candidate Dockerfile, base Dockerfile, and Booley repository root."""
    dockerfile = docker_dir / "Dockerfile"
    base_dockerfile = docker_dir / "Dockerfile.base"
    missing_dockerfile = next(
        (path for path in (base_dockerfile, dockerfile) if not path.is_file()), None
    )
    if missing_dockerfile:
        err(f"Dockerfile not found at {missing_dockerfile}")
        raise ImageLifecycleError("Dockerfile missing")

    booley_root = docker_dir.parent.parent.parent.parent
    if not (booley_root / "pyproject.toml").is_file():
        err("cannot determine Booley repository root for docker build context")
        info("  build manually: ./src/booley/data/docker/build.sh")
        raise ImageLifecycleError("Booley repository root not found")
    return dockerfile, base_dockerfile, booley_root


def _docker_local_build(
    docker_dir: Path,
    exists: bool,
    fingerprint: str | None = None,
    *,
    verbose: bool,
    preserve_build_stamp: bool = False,
    rebuild_runtime_base: bool = False,
    capacity_plan: DockerBuildPlan | None = None,
) -> None:
    """Build the runtime base, wheel, and candidate image from local sources."""
    dockerfile, base_dockerfile, booley_root = _local_build_inputs(docker_dir)
    if fingerprint is None:
        fingerprint = _image_build_fingerprint(booley_root)
    try:
        capacity_plan = _resolved_local_capacity_plan(
            base_dockerfile,
            dockerfile,
            booley_root,
            fingerprint,
            rebuild_runtime_base=rebuild_runtime_base,
            supplied=capacity_plan,
        )
    except (OSError, ValueError) as error:
        err(f"stable runtime-base contract failed: {error}")
        raise ImageLifecycleError("runtime-base contract failed") from error
    except ImageLifecycleError as error:
        err(f"Sandbox Image capacity check failed: {error}")
        raise ImageLifecycleError(f"Sandbox Image capacity check failed: {error}") from error
    runtime_base_id = _acquire_runtime_base(
        booley_root, rebuild=rebuild_runtime_base, verbose=verbose, capacity_plan=capacity_plan
    )
    _complete_local_sandbox_build(
        dockerfile,
        booley_root,
        exists=exists,
        fingerprint=fingerprint,
        runtime_base_id=runtime_base_id,
        capacity_plan=capacity_plan.tail_from_output(DOCKER_IMAGE),
        preserve_build_stamp=preserve_build_stamp,
        verbose=verbose,
    )


def _complete_local_sandbox_build(
    dockerfile: Path,
    booley_root: Path,
    *,
    exists: bool,
    fingerprint: str | None,
    runtime_base_id: str,
    capacity_plan: DockerBuildPlan,
    preserve_build_stamp: bool,
    verbose: bool,
) -> None:
    """Build the wheel and final Sandbox candidate after the base is ready."""
    _docker_build_wheel(booley_root, verbose=verbose, preserve_stamp=preserve_build_stamp)
    returncode = _build_local_sandbox_candidate(
        dockerfile,
        booley_root,
        exists=exists,
        fingerprint=fingerprint,
        runtime_base_id=runtime_base_id,
        capacity_plan=capacity_plan,
        verbose=verbose,
    )
    if returncode != 0:
        err("docker build failed — re-run with -v for full output")
        raise ImageLifecycleError("build failed")

    ok(f"{DOCKER_IMAGE} image built successfully")
    _report_build_cache()


def _resolved_local_capacity_plan(
    base_dockerfile: Path,
    dockerfile: Path,
    booley_root: Path,
    fingerprint: str | None,
    *,
    rebuild_runtime_base: bool,
    supplied: DockerBuildPlan | None,
) -> DockerBuildPlan:
    """Replan the local prefix while retaining any later command-level builds."""
    local_requests = _local_build_capacity_requests(
        base_dockerfile,
        dockerfile,
        booley_root,
        fingerprint,
        rebuild_runtime_base=rebuild_runtime_base,
    )
    if supplied is None:
        return DockerBuildPlan(local_requests)
    local_outputs = {LOCAL_RUNTIME_BASE_IMAGE, DOCKER_IMAGE}
    future = tuple(
        request for request in supplied.requests if request.output_tag not in local_outputs
    )
    return DockerBuildPlan((*local_requests, *future))


def _build_local_sandbox_candidate(
    dockerfile: Path,
    booley_root: Path,
    *,
    exists: bool,
    fingerprint: str | None,
    runtime_base_id: str,
    capacity_plan: DockerBuildPlan | None,
    verbose: bool,
) -> int:
    try:
        base_before = idk.image_id(LOCAL_RUNTIME_BASE_IMAGE)
    except idk.ImageInspectError as exc:
        err(f"cannot verify the stable runtime-base tag before the Sandbox Image build: {exc}")
        raise ImageLifecycleError(str(exc)) from exc
    if base_before != runtime_base_id:
        err("stable runtime-base tag changed before the Sandbox Image build")
        raise ImageLifecycleError("runtime-base identity changed")
    build = _DockerBuildSpec(
        dockerfile=dockerfile,
        context=booley_root,
        exists=exists,
        fingerprint=fingerprint,
        build_contexts=(("booley-runtime-base", f"docker-image://{LOCAL_RUNTIME_BASE_IMAGE}"),),
        build_args=("--build-arg", f"BOOLEY_RUNTIME_BASE_IMAGE={runtime_base_id}"),
        parent_artifact=runtime_base_id,
        capacity_request=capacity_plan.current if capacity_plan is not None else None,
        capacity_plan=capacity_plan,
    )
    returncode = _docker_build_image(build, verbose=verbose)
    if returncode != 0:
        return returncode
    try:
        base_after = idk.image_id(LOCAL_RUNTIME_BASE_IMAGE)
    except idk.ImageInspectError as exc:
        err(f"cannot verify the stable runtime-base tag after the Sandbox Image build: {exc}")
        raise ImageLifecycleError(str(exc)) from exc
    if base_after != runtime_base_id:
        err("stable runtime-base tag changed during the Sandbox Image build")
        raise ImageLifecycleError("runtime-base identity changed")
    return returncode


def _acquire_runtime_base(
    booley_root: Path,
    *,
    rebuild: bool,
    verbose: bool,
    capacity_plan: DockerBuildPlan | None = None,
) -> str:
    """Return one compatible immutable runtime-base ID, building when required."""
    try:
        return acquire(booley_root, rebuild=rebuild, capacity_plan=capacity_plan, verbose=verbose)
    except RuntimeBaseBuildError as exc:
        _report_runtime_base_build_failure(exc)
    except (OSError, ValueError, RuntimeError) as exc:
        err(f"runtime-base acquisition failed: {exc}")
        raise ImageLifecycleError(str(exc)) from exc


def _report_runtime_base_build_failure(failure: RuntimeBaseBuildError) -> NoReturn:
    """Report a failed runtime-base build the way every Docker image build reports it."""
    result = failure.result
    if result is None:
        cause = failure.__cause__
        err(f"docker build failed: {cause}")
        raise ImageLifecycleError(str(cause)) from failure
    _render_build_diagnostics(result)
    if result.timed_out:
        err(
            f"docker build timed out after {format_duration(build_timeout())} "
            "(override with BOOLEY_IMAGE_BUILD_TIMEOUT)"
        )
        raise ImageLifecycleError("build timed out") from failure
    err("stable runtime-base build failed — re-run with -v for full output")
    raise ImageLifecycleError("runtime-base build failed") from failure


def _local_build_capacity_requests(
    base_dockerfile: Path,
    dockerfile: Path,
    booley_root: Path,
    fingerprint: str | None,
    *,
    rebuild_runtime_base: bool,
) -> tuple[DockerBuildRequest, ...]:
    """Resolve the exact legacy local-build sequence before Docker mutation."""
    contract = source_image_build_contracts(booley_root).runtime_base
    try:
        runtime_id = idk.image_id(LOCAL_RUNTIME_BASE_IMAGE)
    except idk.ImageInspectError as exc:
        raise ImageLifecycleError(str(exc)) from exc
    runtime_current = (
        runtime_id is not None
        and _image_label(runtime_id, LABEL_RUNTIME_BASE_CONTRACT) == contract
        and not rebuild_runtime_base
    )
    requests: list[DockerBuildRequest] = []
    if not runtime_current:
        requests.append(
            DockerBuildRequest(
                "runtime base",
                LOCAL_RUNTIME_BASE_IMAGE,
                BuildEstimateClass.HEAVYWEIGHT,
                DockerCacheEvidence(
                    LOCAL_RUNTIME_BASE_IMAGE,
                    (
                        (LABEL_RUNTIME_BASE_CONTRACT, contract),
                        (LABEL_RECIPE_FINGERPRINT, resolve_recipe_fingerprint((base_dockerfile,))),
                    ),
                ),
            )
        )
    sandbox_labels = (
        (LABEL_FINGERPRINT, fingerprint or ""),
        (LABEL_RECIPE_FINGERPRINT, resolve_recipe_fingerprint((dockerfile,))),
    )
    requests.append(
        DockerBuildRequest(
            "Sandbox Image",
            DOCKER_IMAGE,
            BuildEstimateClass.HEAVYWEIGHT,
            DockerCacheEvidence(DOCKER_IMAGE, sandbox_labels),
        )
    )
    return tuple(requests)


def _size_to_gb(size: str) -> float:
    """Parse a docker size string ("29.3GB", "512MB", "1.2kB") into GB (base-10)."""
    m = re.match(r"\s*([0-9.]+)\s*([kKmMgGtT]?)i?B", size)
    if not m:
        return 0.0
    to_gb = {"": 1e-9, "k": 1e-6, "m": 1e-3, "g": 1.0, "t": 1e3}
    return float(m.group(1)) * to_gb.get(m.group(2).lower(), 0.0)


def _report_build_cache(prune_hint_gb: float = 10.0) -> None:
    """Report the docker build-cache size after a build so it can't balloon silently.

    A first sandbox build leaves a large builder cache — Ibex onboarding saw
    ~29 GB, which filled the disk and killed a running synth (SETUP-24). init
    does not prune automatically (the cache may be shared with other projects/
    images), but it surfaces the size and hints at ``docker builder prune`` once
    it grows past a threshold so the growth is visible rather than a surprise.
    """
    try:
        result = run_captured_bounded(
            ["docker", "system", "df", "--format", "{{.Type}}\t{{.Size}}\t{{.Reclaimable}}"],
            timeout=15,
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        return
    if result.returncode != 0:
        return
    for line in result.stdout.splitlines():
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) >= 2 and parts[0].lower() == "build cache":
            reclaimable = f" ({parts[2]} reclaimable)" if len(parts) >= 3 and parts[2] else ""
            info(f"docker build cache: {parts[1]}{reclaimable}")
            if _size_to_gb(parts[1]) >= prune_hint_gb:
                info(
                    "  large — docker builder prune can reclaim unused cache, but may "
                    "evict layers a retry would otherwise reuse"
                )
            return


def _wheel_build_stamp(booley_root: Path, *, preserve_stamp: bool):
    if not preserve_stamp:
        return runtime_image_build_stamp(booley_root)
    stamp_file = booley_root / "src" / "booley" / "_build_commit.py"
    if not stamp_file.is_file():
        raise OSError("verified development build stamp is missing")
    try:
        constants = stamp_constants(stamp_file.read_text(encoding="utf-8"), {"COMMIT"})
    except ValueError as exc:
        raise OSError("verified development build stamp is invalid") from exc
    commit = constants.get("COMMIT", "")
    if not isinstance(commit, str) or not commit:
        raise OSError("verified development build commit is missing")
    return contextlib.nullcontext(commit)


def _docker_build_wheel(booley_root: Path, *, verbose: bool, preserve_stamp: bool) -> None:
    """Build the provenance-stamped Booley wheel into ``dist/``."""
    dist_dir = booley_root / "dist"
    build_dir = booley_root / "build"
    info("building booley wheel...")
    try:
        with _wheel_build_stamp(booley_root, preserve_stamp=preserve_stamp) as commit:
            info(f"  build commit: {commit or '<unknown — not a git checkout>'}")
            # setuptools incrementally reuses build/lib. Package moves otherwise
            # leave deleted modules in the next wheel after a package move.
            shutil.rmtree(build_dir, ignore_errors=True)
            # Docker COPY and pip both expand this glob. A wheel from an older
            # Booley version would therefore make pip resolve two explicit
            # versions of the same package and fail with ResolutionImpossible.
            for wheel in dist_dir.glob(_WHEEL_GLOB):
                wheel.unlink()
            # -P keeps the repo-root ``build/`` setuptools artifact dir from
            # shadowing the pypa ``build`` module (cwd is prepended to sys.path
            # for ``-m`` otherwise, and the failure mode is a stale wheel being
            # silently reused by the docker COPY layer on the next image build).
            subprocess.run(
                [sys.executable, "-P", "-m", "build", "--wheel", "--outdir", str(dist_dir)],
                cwd=str(booley_root),
                check=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=not verbose,
                timeout=120,
            )
        wheels = sorted(dist_dir.glob(_WHEEL_GLOB))
        if len(wheels) != 1:
            names = ", ".join(wheel.name for wheel in wheels) or "none"
            _report_wheel_failure(
                RuntimeError(
                    f"wheel build produced {len(wheels)} matching wheels ({names}); "
                    "expected exactly one"
                )
            )
        if commit and wheel_embedded_commit(wheels[0]) != commit:
            _report_wheel_failure(
                RuntimeError("built wheel commit differs from the expected nonempty build stamp")
            )
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        _report_wheel_failure(e)


def _report_wheel_failure(exc: Exception) -> NoReturn:
    """Explain a failed wheel build, then raise the lifecycle's error."""
    err(f"wheel build failed: {exc}")
    # A bare exit status is undebuggable (F-4) — surface the EDA tool's own
    # words. BOTH streams: pypa ``build`` writes its progress log *and* the
    # actual diagnosis to STDOUT and leaves stderr empty, so a stderr-only
    # report showed one useless "Creating isolated environment" line and hid
    # the real cause (fpu F-1). The common failures get their exact fix named.
    stdout = (getattr(exc, "stdout", "") or "").strip()
    stderr = (getattr(exc, "stderr", "") or "").strip()
    combined = "\n".join(part for part in (stdout, stderr) if part)
    for line in combined.splitlines()[-12:]:
        info(f"  {line}")
    if "No module named build" in combined or isinstance(exc, FileNotFoundError):
        hint("pip install build   (or: pip install -e '.[dev]')")
    elif "ensurepip is not available" in combined:
        # Debian/Ubuntu split venv out of the interpreter package; ``build``
        # needs it to make its isolated environment. The version must match the
        # interpreter running init, not the distro default.
        pyver = f"{sys.version_info.major}.{sys.version_info.minor}"
        hint(f"sudo apt install python{pyver}-venv   (matches this interpreter)")
        hint("or: pip install build && python -m build --wheel --no-isolation")
    raise ImageLifecycleError("wheel build failed") from exc


def _local_parent_label_args(parent_artifact: str) -> list[str]:
    """Return Docker label arguments for exact local-image ancestry."""
    return [
        "--label",
        f"{LABEL_PARENT_ARTIFACT_KIND}={PARENT_ARTIFACT_LOCAL_IMAGE_ID}",
        "--label",
        f"{LABEL_PARENT_ARTIFACT}={parent_artifact}",
    ]


def _docker_build_command(spec: _DockerBuildSpec) -> list[str]:
    """Translate a build specification into the Docker CLI command."""
    build_cmd = ["docker", "build"]
    if spec.network is not None:
        if spec.network != "none":
            raise ValueError("unsupported layout build network")
        build_cmd += ["--network", "none", "--pull=false"]
    # ``ctx.force`` means "run the local build even if the image fingerprint is
    # current"; it must not mean "discard Docker's layer cache".  The current
    # wheel COPY invalidates Booley's own layers, while changed Dockerfile inputs
    # invalidate their normal descendants.  Keeping earlier EDA-tool layers is
    # what makes an explicit session refresh practical instead of another cold
    # 20-60 minute build.
    if spec.fingerprint:
        build_cmd += ["--label", f"{LABEL_FINGERPRINT}={spec.fingerprint}"]
        build_cmd += [
            "--label",
            f"{LABEL_SCHEMA}={PROVENANCE_SCHEMA}",
            "--label",
            f"{LABEL_PAYLOAD_FINGERPRINT}={spec.fingerprint}",
            "--label",
            f"{LABEL_RECIPE_FINGERPRINT}={resolve_recipe_fingerprint((spec.dockerfile,))}",
            "--label",
            f"{LABEL_BUILD_ORIGIN}=local",
        ]
    if spec.parent_artifact:
        build_cmd += _local_parent_label_args(spec.parent_artifact)
    for name, value in spec.labels:
        build_cmd += ["--label", f"{name}={value}"]
    if spec.image == DOCKER_IMAGE:
        build_cmd += _image_build_metadata_args(spec.context)
    build_cmd += spec.build_args
    for name, source in sorted(spec.build_contexts):
        build_cmd += ["--build-context", f"{name}={source}"]
    build_cmd += ["-t", spec.image, "-f", str(spec.dockerfile), str(spec.context)]
    return build_cmd


def _render_build_diagnostics(result: DockerBuildResult) -> None:
    if not result.diagnostics:
        return
    info("recent Docker output:")
    for line in result.diagnostics:
        info(f"  {line}")


def _docker_build_image(spec: _DockerBuildSpec, *, verbose: bool) -> int:
    """Run one specified image build and return Docker's exit status."""
    action = "Rebuilding" if spec.exists else "Building"
    info(f"{action} {spec.image} image — {spec.build_note}.")
    timeout_seconds = build_timeout()
    try:
        result = run_docker_build(
            _docker_build_command(spec),
            image=spec.image,
            verbose=verbose,
            timeout=timeout_seconds,
            current_request=spec.capacity_request,
            remaining_plan=spec.capacity_plan,
        )
        _render_build_diagnostics(result)
        if result.timed_out or result.returncode is None:
            _report_build_timeout(timeout_seconds)
        return result.returncode
    except DockerCapacityError:
        raise
    except subprocess.TimeoutExpired:
        _report_build_timeout(timeout_seconds)
    except (FileNotFoundError, OSError) as e:
        err(f"docker build failed: {e}")
        raise ImageLifecycleError(str(e)) from e


def _report_build_timeout(timeout_seconds: int) -> NoReturn:
    err(
        f"docker build timed out after {format_duration(timeout_seconds)} "
        "(override with BOOLEY_IMAGE_BUILD_TIMEOUT)"
    )
    raise ImageLifecycleError("build timed out")


class _LegacyBuildAdapter:
    def __init__(
        self,
        project_root: Path,
        docker: DockerPort,
        *,
        verbose: bool,
        refresh_runtime_base: bool = False,
        capacity_plan: DockerBuildPlan | None = None,
    ) -> None:
        self.project_root = project_root
        self.docker = docker
        self.verbose = verbose
        self.refresh_runtime_base = refresh_runtime_base
        self.capacity_plan = capacity_plan

    def build(self, node: ImageNode, *, force: bool, source: ArtifactSource) -> str | None:
        del force  # BuildPort contract; the local build never read it
        if node.reference != BASE_IMAGE:
            raise ImageLifecycleError("legacy builder is restricted to Host Bootstrap")
        if source is ArtifactSource.VERIFIED_RELEASE_PULL:
            return self._pull_release(node)
        self._build_base(node)
        return None

    def _pull_release(self, node: ImageNode) -> str:
        if not _try_pull_image(node.payload.version, node.reference):
            raise ImageLifecycleError(
                f"could not pull current packaged Sandbox Image {node.reference}"
            )
        return remote_tag(node.reference, node.payload.version)

    def _build_base(self, node: ImageNode) -> None:
        import booley

        exists = self.docker.image_id(BASE_IMAGE) is not None
        if booley.version_attribution.origin is VersionOrigin.SOURCE:
            docker_dir = docker_data_dir()
            _docker_local_build(
                docker_dir,
                exists,
                _image_build_fingerprint(docker_dir.parent.parent.parent.parent),
                verbose=self.verbose,
                rebuild_runtime_base=self.refresh_runtime_base,
                capacity_plan=self.capacity_plan,
            )
            return
        try:
            with extracted_development_context() as root:
                _docker_local_build(
                    root / "src" / "booley" / "data" / "docker",
                    exists,
                    node.payload.fingerprint,
                    verbose=self.verbose,
                    preserve_build_stamp=True,
                    rebuild_runtime_base=self.refresh_runtime_base,
                    capacity_plan=self.capacity_plan,
                )
        except (OSError, ValueError) as error:
            raise ImageLifecycleError(
                f"cannot verify the development Sandbox Image build context: {error}"
            ) from error


def _built_role(node: ImageNode) -> ImageRole:
    """A built image node always has a role; only legacy-built host nodes lack one."""
    assert node.role is not None, "a built image node has a role"
    return node.role


def _capacity_request(node: ImageNode, *, output_tag: str | None = None) -> DockerBuildRequest:
    """Project one BUILD node into validated Docker capacity facts."""
    estimate = (
        BuildEstimateClass.THIN_OVERLAY
        if node.role in {ImageRole.WHEEL_OVERLAY, ImageRole.PROJECT_DATA_LAYOUT}
        else BuildEstimateClass.HEAVYWEIGHT
    )
    labels = [
        (runtime_lifecycle.LABEL_ARTIFACT_ROLE, _built_role(node).value),
        (runtime_lifecycle.LABEL_RECIPE_FINGERPRINT, node.build.recipe_fingerprint),
        (runtime_lifecycle.LABEL_EFFECTIVE_INPUTS, node.effective_inputs or ""),
    ]
    if node.runtime_base_contract is not None:
        labels.append((runtime_lifecycle.LABEL_RUNTIME_BASE_CONTRACT, node.runtime_base_contract))
    if node.standard_substrate_contract is not None:
        labels.append(
            (runtime_lifecycle.LABEL_STANDARD_SUBSTRATE_CONTRACT, node.standard_substrate_contract)
        )
    return DockerBuildRequest(
        node.reference,
        output_tag or node.reference,
        estimate,
        DockerCacheEvidence(node.reference, tuple(labels)),
    )


def capacity_plan(lifecycle_plan: LifecyclePlan) -> DockerBuildPlan | None:
    """Return the ordered BUILD-only capacity projection of a lifecycle plan."""
    steps = getattr(lifecycle_plan, "steps", ())
    requests = tuple(
        _capacity_request(node)
        for node, step in zip(lifecycle_plan.nodes, steps, strict=True)
        if step.action is PlanAction.BUILD
    )
    return DockerBuildPlan(requests) if requests else None


class _IncrementalBuildAdapter:
    """Build role-specific candidates without moving managed image tags."""

    def __init__(
        self,
        project_root: Path,
        docker: DockerPort,
        *,
        verbose: bool,
        requests: tuple[DockerBuildRequest, ...] = (),
    ) -> None:
        self.project_root = project_root
        self.docker = docker
        self.verbose = verbose
        self._wheel_sha256: str | None = None
        self.preserve_stamp = False
        self._requests = requests
        self._next_request_index = 0
        import booley

        self.source_root = booley.version_attribution.source_root

    def prepare(
        self, node: ImageNode, *, candidate_reference: str, parent_reference: str | None
    ) -> str:
        if node.role is ImageRole.RUNTIME_BASE:
            raise ImageLifecycleError(
                "Project builders cannot acquire the runtime base; run booley bootstrap"
            )
        if node.acquisition_policy is ArtifactPolicy.VERIFIED_RELEASE_ONLY:
            return self._pull_complete_release(node)
        parent_id = self.docker.image_id(parent_reference) if parent_reference else None
        if parent_reference is not None and parent_id is None:
            raise ImageLifecycleError(
                f"could not resolve prepared parent {parent_reference!r} for {node.reference}"
            )
        if node.role is ImageRole.PROJECT_DATA_LAYOUT:
            self._build_layout(node, candidate_reference, parent_id)
        else:
            self._materialize_managed_project_recipe(node)
            self._build_role(node, candidate_reference, parent_reference, parent_id)
        if self.docker.image_id(candidate_reference) is None:
            raise ImageLifecycleError(f"candidate build produced no image {candidate_reference!r}")
        if node.manual_parent is not None:
            self._verify_manual_ancestry(candidate_reference, parent_id)
        return candidate_reference

    def _verify_manual_ancestry(self, candidate: str, parent_id: str | None) -> None:
        parent = self.docker.inspect(parent_id) if parent_id else None
        if not runtime_lifecycle.descends_from(parent, self.docker.inspect(candidate)):
            raise ImageLifecycleError(
                "manual Project recipe final image does not descend from the verified selected parent"
            )

    def _build_layout(self, node: ImageNode, candidate: str, parent_id: str | None) -> None:
        if parent_id is None:
            raise ImageLifecycleError(
                "Booley Directory layout parent is unavailable; run init or refresh"
            )
        user = self._validated_layout_user(node, parent_id)
        tag = f"127.0.0.1:1/booley-lifecycle-{os.getpid()}-{uuid4().hex}-layout-parent:candidate"
        self.docker.tag(parent_id, tag)
        try:
            with tempfile.TemporaryDirectory(prefix="booley-layout-context-") as directory:
                if self.docker.image_id(tag) != parent_id:
                    raise ImageLifecycleError(
                        "Booley Directory layout parent tag changed before build"
                    )
                spec, matching = self._layout_build_spec(
                    node, candidate, parent_id, user, tag, directory
                )
                try:
                    result = _docker_build_image(spec, verbose=self.verbose)
                except ImageLifecycleError:
                    result = None  # the build step already printed why
                if result != 0 or self.docker.image_id(tag) != parent_id:
                    raise ImageLifecycleError(
                        "local-only Booley Directory layout build failed or parent was substituted"
                    )
                child_id = self.docker.image_id(candidate)
                if child_id is None:
                    raise ImageLifecycleError(
                        "local-only Booley Directory layout build produced no image"
                    )
                project_image.verify_layout_parent_identity(child_id, parent_id, "docker")
                if matching:
                    self._next_request_index += 1
        except RuntimeError as exc:
            raise ImageLifecycleError(str(exc)) from exc
        finally:
            self._remove_layout_parent_tag(tag, parent_id)

    def _remove_layout_parent_tag(self, tag: str, parent_id: str) -> None:
        try:
            if self.docker.image_id(tag) == parent_id:
                self.docker.remove_tag(tag)
        except (ImageLifecycleError, OSError) as exc:
            logger.warning("layout parent tag cleanup failed: %s", exc)

    def _validated_layout_user(self, node: ImageNode, parent_id: str) -> str:
        try:
            parent = project_image.inspect_layout_image(parent_id)
            user = project_image.layout_image_user(parent)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            raise ImageLifecycleError(str(exc)) from exc
        if parent.get("Id") != parent_id:
            raise ImageLifecycleError("Booley Directory layout parent identity changed")
        labels = parent.get("Config", {}).get("Labels", {}) or {}
        wheel_sha = labels.get(runtime_lifecycle.LABEL_WHEEL_SHA256)
        if (
            not wheel_sha
            or labels.get(runtime_lifecycle.LABEL_WHEEL_SOURCE_FINGERPRINT)
            != node.wheel_source_fingerprint
        ):
            raise ImageLifecycleError(
                "Booley Directory layout parent has no matching wheel identity"
            )
        self._wheel_sha256 = wheel_sha
        return user

    def _layout_build_spec(self, node, candidate, parent_id, user, tag, directory):
        current = _capacity_request(node, output_tag=candidate)
        index = self._next_request_index
        matching = (
            index < len(self._requests) and self._requests[index].managed_image == node.reference
        )
        tail = self._requests[index + int(matching) :]
        spec = _DockerBuildSpec(
            dockerfile=node.recipe,
            context=Path(directory),
            exists=False,
            image=candidate,
            build_contexts=(("booley-layout-parent", f"docker-image://{tag}"),),
            build_args=("--build-arg", f"BOOLEY_LAYOUT_USER={user}"),
            parent_artifact=parent_id,
            labels=tuple(self._build_labels(node, parent_id)),
            network="none",
            capacity_request=current,
            capacity_plan=DockerBuildPlan((current, *tail)),
            build_note="preparing Booley Directory layout",
        )
        return spec, matching

    def _pull_complete_release(self, node: ImageNode) -> str:
        published = node.published_reference or node.reference
        if node.role is not ImageRole.WHEEL_OVERLAY or published not in {
            BASE_IMAGE,
            *FLAVOR_RECIPES,
        }:
            raise ImageLifecycleError(
                f"no complete published Sandbox Image exists for {node.reference}"
            )
        if not _try_pull_image(node.payload.version, published):
            raise ImageLifecycleError(
                f"could not pull current packaged Sandbox Image {node.reference}"
            )
        return remote_tag(published, node.payload.version)

    def _materialize_managed_project_recipe(self, node: ImageNode) -> None:
        if node.role not in {ImageRole.PROJECT_SUBSTRATE, ImageRole.PROJECT_OVERLAY}:
            return
        if node.manual_parent is not None:
            return
        root = resolve_checkout_booley_dir(self.project_root)
        docker_dir = root / "docker"
        docker_dir.mkdir(parents=True, exist_ok=True)
        for name, body in node.generated_files:
            target = docker_dir / name
            if project_image.is_managed_generated_file(target):
                try:
                    replace_regular_file(target, body.encode("utf-8"))
                except SymlinkTargetError as exc:
                    raise ImageLifecycleError(str(exc)) from exc

    def _build_role(
        self, node: ImageNode, candidate: str, parent_reference: str | None, parent_id: str | None
    ) -> None:
        root = self.source_root
        build_context, contexts, build_args = self._role_build_inputs(node, root, parent_reference)
        planned_index = self._next_request_index if self._requests else None
        if (
            planned_index is not None
            and self._requests[planned_index].managed_image != node.reference
        ):
            raise ImageLifecycleError(
                f"capacity plan expected {self._requests[planned_index].managed_image!r}, "
                f"not {node.reference!r}"
            )
        current = _capacity_request(node, output_tag=candidate)
        remaining = () if planned_index is None else self._requests[planned_index + 1 :]
        tail = DockerBuildPlan((current, *remaining))
        with self._role_context(node, build_context) as (recipe, prepared_context):
            spec = _DockerBuildSpec(
                dockerfile=recipe,
                context=prepared_context,
                exists=False,
                image=candidate,
                build_contexts=contexts,
                build_args=build_args,
                parent_artifact=parent_id,
                labels=tuple(self._build_labels(node, parent_id)),
                build_note=f"preparing {_built_role(node).value}",
                capacity_request=current,
                capacity_plan=tail,
            )
            result = _docker_build_image(spec, verbose=self.verbose)
        if result != 0:
            raise ImageLifecycleError(f"{_built_role(node).value} build failed")
        if planned_index is not None:
            self._next_request_index += 1

    @staticmethod
    @contextmanager
    def _role_context(node: ImageNode, build_context: Path):
        if not node.generated_files:
            yield node.recipe, build_context
            return
        with tempfile.TemporaryDirectory(prefix="booley-project-build-") as directory:
            context = Path(directory) / "context"
            if build_context.is_dir():
                shutil.copytree(build_context, context, symlinks=True)
            else:
                context.mkdir()
            for name, body in node.generated_files:
                target = context / name
                target.unlink(missing_ok=True)
                target.write_text(body, encoding="utf-8")
            recipe = (
                context / "Dockerfile" if node.role is ImageRole.PROJECT_SUBSTRATE else node.recipe
            )
            yield recipe, context

    def _inherited_wheel_sha(self, node, parent_id) -> str:
        if node.role is ImageRole.PROJECT_OVERLAY and parent_id is not None:
            parent = self.docker.inspect(parent_id)
            sha = parent.label(runtime_lifecycle.LABEL_WHEEL_SHA256) if parent else None
            fingerprint = (
                parent.label(runtime_lifecycle.LABEL_WHEEL_SOURCE_FINGERPRINT) if parent else None
            )
            if not sha or fingerprint != node.wheel_source_fingerprint:
                raise ImageLifecycleError("Project overlay parent has no matching wheel identity")
            return sha
        return self._wheel_sha256 or ""

    def _build_labels(
        self, node: ImageNode, parent_id: str | None = None
    ) -> list[tuple[str, str]]:
        labels = [
            (runtime_lifecycle.LABEL_SCHEMA, runtime_lifecycle.PROVENANCE_SCHEMA),
            (runtime_lifecycle.LABEL_ARTIFACT_ROLE, _built_role(node).value),
            (runtime_lifecycle.LABEL_EFFECTIVE_INPUTS, node.effective_inputs or ""),
            (runtime_lifecycle.LABEL_RECIPE_FINGERPRINT, node.build.recipe_fingerprint),
            (runtime_lifecycle.LABEL_BUILD_ORIGIN, "local"),
            (runtime_lifecycle.LABEL_VERSION, node.payload.version),
        ]
        if node.role is ImageRole.PROJECT_DATA_LAYOUT:
            labels.append((project_image.LABEL_LAYOUT_REFERENCE, node.reference))
        if node.wheel_source_fingerprint is not None:
            labels.append(
                (runtime_lifecycle.LABEL_WHEEL_SOURCE_FINGERPRINT, node.wheel_source_fingerprint)
            )
            labels.append(
                (runtime_lifecycle.LABEL_WHEEL_SHA256, self._inherited_wheel_sha(node, parent_id))
            )
        if node.runtime_base_contract is not None:
            labels.append(
                (runtime_lifecycle.LABEL_RUNTIME_BASE_CONTRACT, node.runtime_base_contract)
            )
        if node.standard_substrate_contract is not None:
            labels.append(
                (
                    runtime_lifecycle.LABEL_STANDARD_SUBSTRATE_CONTRACT,
                    node.standard_substrate_contract,
                )
            )
        if node.logical_selection_fingerprint is not None:
            labels.append(
                (
                    runtime_lifecycle.LABEL_LOGICAL_SELECTION_FINGERPRINT,
                    node.logical_selection_fingerprint,
                )
            )
        return labels

    def _role_build_inputs(
        self, node: ImageNode, root: Path | None, parent_reference: str | None
    ) -> tuple[Path, tuple[tuple[str, str], ...], tuple[str, ...]]:
        parent = f"docker-image://{parent_reference}"
        source_inputs = self._source_role_build_inputs(node, root, parent)
        if source_inputs is not None:
            return source_inputs
        if node.role is ImageRole.RISCV_SUBSTRATE:
            return docker_data_dir(), (("booley-standard-substrate", parent),), ()
        if node.role in {ImageRole.PROJECT_SUBSTRATE, ImageRole.PROJECT_OVERLAY}:
            return (
                resolve_checkout_booley_dir(self.project_root) / "docker",
                ((node.manual_parent or project_image.MANAGED_PROJECT_PARENT, parent),),
                (),
            )
        if node.role is not ImageRole.WHEEL_OVERLAY:
            raise ImageLifecycleError(f"unsupported image role {node.role!r}")
        if root is None:
            raise ImageLifecycleError("wheel build has no verified source context")
        _docker_build_wheel(root, verbose=self.verbose, preserve_stamp=self.preserve_stamp)
        wheels = sorted((root / "dist").glob(_WHEEL_GLOB))
        if len(wheels) != 1:
            raise ImageLifecycleError("wheel preparation did not produce exactly one wheel")
        if wheel_embedded_source_fingerprint(wheels[0]) != node.wheel_source_fingerprint:
            raise ImageLifecycleError(
                "built wheel source fingerprint differs from the planned inputs"
            )
        self._wheel_sha256 = hashlib.sha256(wheels[0].read_bytes()).hexdigest()
        return (
            root,
            (("booley-substrate", parent),),
            (
                *_image_build_metadata_args(root),
                "--build-arg",
                f"BOOLEY_WHEEL_SHA256={self._wheel_sha256}",
            ),
        )

    @staticmethod
    def _source_role_build_inputs(
        node: ImageNode, root: Path | None, parent: str
    ) -> tuple[Path, tuple[tuple[str, str], ...], tuple[str, ...]] | None:

        if node.role is ImageRole.RUNTIME_BASE:
            raise ImageLifecycleError("runtime-base acquisition belongs to Host Bootstrap")
        if node.role is ImageRole.STANDARD_SUBSTRATE:
            if root is None:
                raise ImageLifecycleError(
                    "standard-substrate build has no verified source context"
                )
            if source_image_build_contracts(root).standard_substrate != node.effective_inputs:
                raise ImageLifecycleError(
                    "standard-substrate build context differs from the planned "
                    "compatibility inputs"
                )
            return root, (("booley-runtime-base", parent),), ()
        return None


def _docker_adapter() -> DockerPort:
    return runtime_lifecycle._docker_adapter()


def _build_adapter(
    project_root: Path,
    docker: DockerPort,
    *,
    verbose: bool,
    refresh_runtime_base: bool = False,
    capacity_plan: DockerBuildPlan | None = None,
) -> BuildPort:
    return _LegacyBuildAdapter(
        project_root,
        docker,
        verbose=verbose,
        refresh_runtime_base=refresh_runtime_base,
        capacity_plan=capacity_plan,
    )


def _transaction_build_adapter(
    project_root: Path,
    docker: DockerPort,
    *,
    verbose: bool,
    requests: tuple[DockerBuildRequest, ...] = (),
) -> _IncrementalBuildAdapter:
    return _IncrementalBuildAdapter(project_root, docker, verbose=verbose, requests=requests)


def _artifact_policy(project_root: Path | None = None) -> ArtifactPolicy:
    """Select artifact acquisition from the authoritative installation identity."""
    import booley

    if booley.version_attribution.origin is VersionOrigin.SOURCE:
        return ArtifactPolicy.LOCAL_ONLY
    if booley.version_attribution.origin is VersionOrigin.DISTRIBUTION:
        if not embedded_official_release():
            return ArtifactPolicy.LOCAL_ONLY
        if project_root is not None and _uses_managed_project_overlay(project_root):
            return ArtifactPolicy.VERIFIED_RELEASE_THEN_LOCAL
        return ArtifactPolicy.VERIFIED_RELEASE_ONLY
    raise ImageLifecycleError(
        "cannot select managed Sandbox Images because the running Booley code is "
        "neither an attributed source checkout nor an installed distribution"
    )


def _uses_managed_project_overlay(project_root: Path) -> bool:
    selected = runtime_lifecycle._selected_reference(project_root)
    if selected != project_image.project_image_name(project_root):
        return False
    dockerfile = resolve_checkout_booley_dir(project_root) / "docker" / "Dockerfile"
    if runtime_lifecycle._manual_parent(project_root) is not None:
        return True
    return runtime_lifecycle._project_requirements_body(project_root) is not None and (
        not dockerfile.is_file() or project_image.is_managed_generated_file(dockerfile)
    )


def reconcile(
    intent: Intent, *, verbose: bool = False, capacity_plan: DockerBuildPlan | None = None
) -> LifecycleResult:
    """Reconcile the host base image with Project Initialization build adapters.

    Project images converge through ``reconcile_planned``.
    """
    docker = _docker_adapter()
    import booley

    if booley.version_attribution.origin is VersionOrigin.DISTRIBUTION:
        runtime_lifecycle._expected_image_build_contracts()
    root = booley.version_attribution.source_root or Path.cwd().resolve()
    builder = (
        None
        if intent is Intent.CHECK
        else _build_adapter(
            root,
            docker,
            verbose=verbose,
            refresh_runtime_base=intent is Intent.REFRESH,
            capacity_plan=capacity_plan,
        )
    )
    return runtime_lifecycle.reconcile(
        intent, verbose=verbose, docker=docker, builder=builder, artifact_policy=_artifact_policy()
    )


def plan(scope: ProjectImageScope, *, intent: Intent = Intent.ENSURE) -> LifecyclePlan:
    """Plan source/release convergence using the installed artifact policy."""
    docker = _docker_adapter()
    return runtime_lifecycle.plan(
        scope, docker=docker, artifact_policy=_artifact_policy(scope.project_root), intent=intent
    )


def host_capacity_requests(intent: Intent) -> tuple[DockerBuildRequest, ...]:
    """Return the exact local Host Bootstrap build sequence without mutation."""
    docker = _docker_adapter()
    policy = _artifact_policy()
    if policy is ArtifactPolicy.VERIFIED_RELEASE_ONLY:
        return ()
    checked = runtime_lifecycle.reconcile(Intent.CHECK, docker=docker, artifact_policy=policy)
    if intent is not Intent.REFRESH and checked.status is Status.CURRENT:
        return ()
    import booley

    root = booley.version_attribution.source_root
    if root is None:
        return (
            DockerBuildRequest("runtime base", LOCAL_RUNTIME_BASE_IMAGE),
            DockerBuildRequest("Sandbox Image", DOCKER_IMAGE),
        )
    docker_dir = docker_data_dir()
    fingerprint = _image_build_fingerprint(root)
    return _local_build_capacity_requests(
        docker_dir / "Dockerfile.base",
        docker_dir / "Dockerfile",
        root,
        fingerprint,
        rebuild_runtime_base=intent is Intent.REFRESH,
    )


@contextmanager
def _verified_source_context(needs_source: bool) -> Iterator[Path | None]:
    import booley

    if not needs_source or booley.version_attribution.origin is not VersionOrigin.DISTRIBUTION:
        yield booley.version_attribution.source_root
        return
    with ExitStack() as stack:
        try:
            root = stack.enter_context(extracted_development_context())
        except (OSError, ValueError) as error:
            raise ImageLifecycleError(
                f"cannot verify the development Sandbox Image build context: {error}"
            ) from error
        yield root


def _refuse_unbuildable_wheel(lifecycle_plan: LifecyclePlan) -> None:
    """Stop before any image build when the planned wheel build cannot start."""
    if any(
        step.role is ImageRole.WHEEL_OVERLAY and step.action is PlanAction.BUILD
        for step in lifecycle_plan.steps
    ) and (error := wheel_build_environment_error()):
        raise ImageLifecycleError(error)


def prepare(
    lifecycle_plan: LifecyclePlan,
    *,
    verbose: bool = False,
    future_requests: tuple[DockerBuildRequest, ...] = (),
) -> PreparedConvergence:
    """Build and verify candidates while leaving managed tags unchanged."""
    _refuse_unbuildable_wheel(lifecycle_plan)
    docker = _docker_adapter()
    lifecycle_build_plan = capacity_plan(lifecycle_plan)
    planned_requests = (
        lifecycle_build_plan.requests if lifecycle_build_plan is not None else ()
    ) + future_requests
    build_plan = DockerBuildPlan(planned_requests) if planned_requests else None
    if build_plan is not None:
        ensure_docker_build_capacity(
            ("docker", "build"),
            image=build_plan.current.output_tag,
            current_request=build_plan.current,
            remaining_plan=build_plan,
        )

    import booley

    needs_source = any(
        node.role
        in {ImageRole.RUNTIME_BASE, ImageRole.STANDARD_SUBSTRATE, ImageRole.WHEEL_OVERLAY}
        and node.acquisition_policy is not ArtifactPolicy.VERIFIED_RELEASE_ONLY
        for node in lifecycle_plan.nodes
    )
    with _verified_source_context(needs_source) as source_root:
        builder = _transaction_build_adapter(
            lifecycle_plan.project_root,
            docker,
            verbose=verbose,
            requests=build_plan.requests if build_plan is not None else (),
        )
        builder.source_root = source_root
        builder.preserve_stamp = (
            needs_source and booley.version_attribution.origin is VersionOrigin.DISTRIBUTION
        )
        return runtime_lifecycle.prepare(
            lifecycle_plan, docker=docker, builder=builder, verbose=verbose
        )


def commit(prepared: PreparedConvergence) -> LifecycleResult:
    """Adopt one previously prepared convergence."""
    return runtime_lifecycle.commit(prepared, docker=_docker_adapter())


def abort(prepared: PreparedConvergence) -> None:
    """Discard one previously prepared convergence."""
    runtime_lifecycle.abort(prepared, docker=_docker_adapter())


def reconcile_planned(
    scope: ProjectImageScope, intent: Intent, *, verbose: bool = False
) -> LifecycleResult:
    """Plan, preflight, prepare, and atomically adopt one Project image graph."""
    observed = plan(scope, intent=intent)
    if intent is Intent.CHECK or (
        observed.nodes[0].role is ImageRole.EXTERNAL and len(observed.nodes) == 1
    ):
        return runtime_lifecycle.planned_result(observed, _docker_adapter())
    prepared = prepare(observed, verbose=verbose)
    identity = str(scope.project_root.resolve())
    docker = _docker_adapter()
    try:
        before = own_tag_snapshot(identity, docker.image_references())
        result = commit(prepared)
    except BaseException:
        abort(prepared)
        raise
    try:
        after = own_tag_snapshot(identity, docker.image_references())
        superseded = record_superseded_images(identity, before, after)
    except (RuntimeError, OSError) as exc:  # adoption succeeded; only cleanup is lost
        logger.warning("superseded Sandbox Images will stay: %s", exc)
        return result
    return replace(result, superseded=superseded)
