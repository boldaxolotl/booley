"""Build execution and convergence orchestration behind the Sandbox Image lifecycle."""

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
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

from booley.core.booley_dir import resolve_checkout_booley_dir
from booley.core.timefmt import format_duration
from booley.runtime.build_metadata import embedded_payload_fingerprint
from booley.runtime.guarded_write import SymlinkTargetError, replace_regular_file
from booley.runtime.images import image_lifecycle as runtime_lifecycle
from booley.runtime.images import project_image
from booley.runtime.images._capacity import (
    BuildEstimateClass,
    DockerBuildPlan,
    DockerBuildRequest,
    DockerCacheEvidence,
    DockerCapacityError,
    ensure_docker_build_capacity,
)
from booley.runtime.images._stamp_primitives import stamp_constants
from booley.runtime.images.build_stamp import (
    embedded_official_release,
    extracted_development_context,
    resolve_build_commit,
    resolve_payload_fingerprint,
    resolve_source_updated_at,
    runtime_image_build_stamp,
    stamp_path,
    verified_source_checkout_context,
    wheel_embedded_commit,
    wheel_embedded_source_fingerprint,
)
from booley.runtime.images.docker_build import (
    SANDBOX_IMAGE_BUILD,
    DockerBuildResult,
    run_docker_build,
)
from booley.runtime.images.image_build_contracts import source_image_build_contracts
from booley.runtime.images.image_lifecycle import (
    BASE_IMAGE,
    FLAVOR_RECIPES,
    PUBLISHED_REGISTRY,
    ArtifactPolicy,
    DockerPort,
    HostImageScope,
    ImageLifecycleError,
    ImageNode,
    ImageReference,
    ImageRole,
    Intent,
    LifecyclePlan,
    LifecycleResult,
    PlanAction,
    PreparedConvergence,
    ProjectImageScope,
    Status,
)
from booley.runtime.images.image_provenance import (
    LABEL_PARENT_ARTIFACT,
    LABEL_PARENT_ARTIFACT_KIND,
    PARENT_ARTIFACT_LOCAL_IMAGE_ID,
)
from booley.runtime.paths import docker_data_dir
from booley.runtime.platform_paths import run_captured_bounded
from booley.runtime.version_attribution import VersionOrigin

if TYPE_CHECKING:
    from booley.runtime.images.host_base_acquisition import RuntimeBaseBuildError

logger = logging.getLogger(__name__)

DEFAULT_IMAGE_PULL_TIMEOUT_S = 7200
SOURCE_CHECKOUT_ENV = "BOOLEY_SOURCE_CHECKOUT"
_WHEEL_GLOB = "booley_rtl-*.whl"


def _noop(_message: str) -> None:
    return None


@dataclass(frozen=True)
class ImageBuildReporter:
    """Presentation callbacks injected by CLI callers during image builds."""

    info: Callable[[str], None] = _noop
    warning: Callable[[str], None] = _noop
    err: Callable[[str], None] = _noop
    hint: Callable[[str], None] = _noop


_QUIET_REPORTER = ImageBuildReporter()


def _active_reporter(reporter: ImageBuildReporter | None) -> ImageBuildReporter:
    return reporter if reporter is not None else _QUIET_REPORTER


def _report_warn(reporter: ImageBuildReporter | None, message: str) -> None:
    _active_reporter(reporter).warning(message)


def remote_tag(image: str, version: str) -> str:
    """The GHCR tag *image* is published under. Public: init prints it as a hint."""
    return f"{PUBLISHED_REGISTRY}/{image}:{version}"


def wheel_build_environment_error() -> str | None:
    """Name the fix when this Python cannot create the wheel build's environment."""
    # pypa build makes its isolated environment with virtualenv when importable,
    # otherwise with venv, which needs ensurepip (pythonX.Y-venv on Debian/Ubuntu).
    if find_spec("virtualenv") is not None or find_spec("ensurepip") is not None:
        return None
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    return (
        f"Python {version} ({sys.executable}) cannot build the Booley wheel: neither "
        f"ensurepip nor virtualenv is importable; run `sudo apt install "
        f"python{version}-venv`, or reinstall Booley on a uv-managed Python, then retry"
    )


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


def _snapshot_stamp_values(booley_root: Path) -> dict[str, object]:
    """Read COMMIT and COMMIT_TIME from a snapshot's baked stamp, or ``{}``."""
    try:
        source = stamp_path(booley_root).read_text(encoding="utf-8")
        return stamp_constants(source, {"COMMIT", "COMMIT_TIME"})
    except (OSError, UnicodeDecodeError, ValueError):
        return {}


def _image_build_metadata_args(booley_root: Path) -> list[str]:
    """Docker build args that make image provenance visible in-container."""
    is_checkout = (booley_root / ".git").exists()
    stamp = {} if is_checkout else _snapshot_stamp_values(booley_root)
    stamp_commit = stamp.get("COMMIT") if isinstance(stamp.get("COMMIT"), str) else ""
    stamp_time = stamp.get("COMMIT_TIME") if isinstance(stamp.get("COMMIT_TIME"), str) else ""
    values = {
        "BOOLEY_PAYLOAD_FINGERPRINT": (
            resolve_payload_fingerprint(booley_root) or embedded_payload_fingerprint() or "unknown"
        ),
        "BOOLEY_SOURCE_REVISION": (
            resolve_build_commit(booley_root) if is_checkout else (stamp_commit or "unknown")
        ),
        "BOOLEY_SOURCE_UPDATED_AT": (
            resolve_source_updated_at(booley_root) if is_checkout else (stamp_time or "unknown")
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
    image: str = BASE_IMAGE
    build_note: str = "this can take 20-30 minutes on first build"
    build_contexts: tuple[tuple[str, str], ...] = ()
    build_args: tuple[str, ...] = ()
    parent_artifact: str | None = None
    labels: tuple[tuple[str, str], ...] = ()
    capacity_request: DockerBuildRequest | None = None
    capacity_plan: DockerBuildPlan | None = None
    network: str | None = None


def _image_pull_timeout_seconds(reporter: ImageBuildReporter | None = None) -> int:
    """Return the bounded registry-pull deadline, accepting a host override."""
    raw = os.environ.get("BOOLEY_IMAGE_PULL_TIMEOUT", str(DEFAULT_IMAGE_PULL_TIMEOUT_S))
    try:
        timeout = int(raw)
    except ValueError:
        _report_warn(
            reporter,
            f"invalid BOOLEY_IMAGE_PULL_TIMEOUT={raw!r}; "
            f"using {DEFAULT_IMAGE_PULL_TIMEOUT_S} seconds",
        )
        return DEFAULT_IMAGE_PULL_TIMEOUT_S
    if timeout <= 0:
        _report_warn(
            reporter,
            f"invalid BOOLEY_IMAGE_PULL_TIMEOUT={raw!r}; "
            f"using {DEFAULT_IMAGE_PULL_TIMEOUT_S} seconds",
        )
        return DEFAULT_IMAGE_PULL_TIMEOUT_S
    return timeout


def _try_pull_image(
    version: str, image: str = BASE_IMAGE, *, reporter: ImageBuildReporter | None = None
) -> bool:
    """Pull the published *image* at *version*; the lifecycle adopts it after verification."""
    active = _active_reporter(reporter)
    tag = remote_tag(image, version)
    active.info(f"trying to pull pre-built image: {tag}")
    timeout = _image_pull_timeout_seconds(active)
    try:
        result = subprocess.run(["docker", "pull", tag], text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        _report_warn(
            active,
            f"pre-built image pull timed out after {timeout} seconds; "
            "override with BOOLEY_IMAGE_PULL_TIMEOUT (seconds)",
        )
        return False
    except (subprocess.SubprocessError, FileNotFoundError) as exc:
        _report_warn(active, f"pre-built image pull failed for {tag}: {exc}")
        return False
    if result.returncode != 0:
        _report_warn(
            active, f"pre-built image pull failed for {tag} (docker exited {result.returncode})"
        )
        return False
    return True


def _report_runtime_base_build_failure(
    failure: RuntimeBaseBuildError, *, reporter: ImageBuildReporter | None = None
) -> NoReturn:
    """Report a failed runtime-base build the way every Docker image build reports it."""
    from booley.runtime.images import host_base_acquisition

    active = _active_reporter(reporter)
    result = failure.result
    if result is None:
        cause = failure.__cause__
        active.err(f"docker build failed: {cause}")
        raise ImageLifecycleError(str(cause)) from failure
    _render_build_diagnostics(result, reporter=active)
    if result.timed_out:
        active.err(
            f"docker build timed out after {format_duration(host_base_acquisition.build_timeout())} "
            "(override with BOOLEY_IMAGE_BUILD_TIMEOUT)"
        )
        raise ImageLifecycleError("build timed out") from failure
    active.err("stable runtime-base build failed — re-run with -v for full output")
    raise ImageLifecycleError("runtime-base build failed") from failure


def _size_to_gb(size: str) -> float:
    """Parse a docker size string ("29.3GB", "512MB", "1.2kB") into GB (base-10)."""
    m = re.match(r"\s*([0-9.]+)\s*([kKmMgGtT]?)i?B", size)
    if not m:
        return 0.0
    to_gb = {"": 1e-9, "k": 1e-6, "m": 1e-3, "g": 1.0, "t": 1e3}
    return float(m.group(1)) * to_gb.get(m.group(2).lower(), 0.0)


def _report_build_cache(
    prune_hint_gb: float = 10.0, *, reporter: ImageBuildReporter | None = None
) -> None:
    """Report the docker build-cache size after a build so it can't balloon silently.

    A first sandbox build leaves a large builder cache — Ibex onboarding saw
    ~29 GB, which filled the disk and killed a running synth (SETUP-24). init
    does not prune automatically (the cache may be shared with other projects/
    images), but it surfaces the size and hints at ``docker builder prune`` once
    it grows past a threshold so the growth is visible rather than a surprise.
    """
    active = _active_reporter(reporter)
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
            active.info(f"docker build cache: {parts[1]}{reclaimable}")
            if _size_to_gb(parts[1]) >= prune_hint_gb:
                active.info(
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


def _clean_wheel_staging(build_dir: Path, dist_dir: Path) -> None:
    """Remove stale build and wheel staging outputs before building a wheel."""
    # setuptools incrementally reuses build/lib. Package moves otherwise
    # leave deleted modules in the next wheel after a package move.
    shutil.rmtree(build_dir, ignore_errors=True)
    # Docker COPY and pip both expand this glob. A wheel from an older
    # Booley version would therefore make pip resolve two explicit
    # versions of the same package and fail with ResolutionImpossible.
    for wheel in dist_dir.glob(_WHEEL_GLOB):
        wheel.unlink()


def _docker_build_wheel(
    booley_root: Path,
    *,
    verbose: bool,
    preserve_stamp: bool,
    reporter: ImageBuildReporter | None = None,
) -> None:
    """Build the provenance-stamped Booley wheel into ``dist/``."""
    active = _active_reporter(reporter)
    dist_dir = booley_root / "dist"
    build_dir = booley_root / "build"
    active.info("building booley wheel...")
    try:
        with _wheel_build_stamp(booley_root, preserve_stamp=preserve_stamp) as commit:
            active.info(f"  build commit: {commit or '<unknown — not a git checkout>'}")
            _clean_wheel_staging(build_dir, dist_dir)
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
                ),
                reporter=active,
            )
        if commit and wheel_embedded_commit(wheels[0]) != commit:
            _report_wheel_failure(
                RuntimeError("built wheel commit differs from the expected nonempty build stamp"),
                reporter=active,
            )
    except (subprocess.SubprocessError, OSError, ValueError) as e:
        _report_wheel_failure(e, reporter=active)


def _report_wheel_failure(
    exc: Exception, *, reporter: ImageBuildReporter | None = None
) -> NoReturn:
    """Explain a failed wheel build, then raise the lifecycle's error."""
    active = _active_reporter(reporter)
    active.err(f"wheel build failed: {exc}")
    # A bare exit status is undebuggable (F-4) — surface the EDA tool's own
    # words. BOTH streams: pypa ``build`` writes its progress log *and* the
    # actual diagnosis to STDOUT and leaves stderr empty, so a stderr-only
    # report showed one useless "Creating isolated environment" line and hid
    # the real cause (fpu F-1). The common failures get their exact fix named.
    stdout = (getattr(exc, "stdout", "") or "").strip()
    stderr = (getattr(exc, "stderr", "") or "").strip()
    combined = "\n".join(part for part in (stdout, stderr) if part)
    for line in combined.splitlines()[-12:]:
        active.info(f"  {line}")
    if "No module named build" in combined or isinstance(exc, FileNotFoundError):
        active.hint("pip install build   (or: pip install -e '.[dev]')")
    elif "ensurepip is not available" in combined:
        # Debian/Ubuntu split venv out of the interpreter package; ``build``
        # needs it to make its isolated environment. The version must match the
        # interpreter running init, not the distro default.
        pyver = f"{sys.version_info.major}.{sys.version_info.minor}"
        active.hint(f"sudo apt install python{pyver}-venv   (matches this interpreter)")
        active.hint("or: pip install build && python -m build --wheel --no-isolation")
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
    build_cmd = [*SANDBOX_IMAGE_BUILD]
    if spec.network is not None:
        if spec.network != "none":
            raise ValueError("unsupported layout build network")
        build_cmd += ["--network", "none", "--pull=false"]
    # A refresh must not discard Docker's layer cache.  The current wheel COPY
    # invalidates Booley's own layers, while changed Dockerfile inputs invalidate
    # their normal descendants.  Keeping earlier EDA-tool layers is what makes an
    # explicit refresh practical instead of another cold 20-60 minute build.
    if spec.parent_artifact:
        build_cmd += _local_parent_label_args(spec.parent_artifact)
    for name, value in spec.labels:
        build_cmd += ["--label", f"{name}={value}"]
    build_cmd += spec.build_args
    for name, source in sorted(spec.build_contexts):
        build_cmd += ["--build-context", f"{name}={source}"]
    build_cmd += ["-t", spec.image, "-f", str(spec.dockerfile), str(spec.context)]
    return build_cmd


def _render_build_diagnostics(
    result: DockerBuildResult, *, reporter: ImageBuildReporter | None = None
) -> None:
    if not result.diagnostics:
        return
    active = _active_reporter(reporter)
    active.info("recent Docker output:")
    for line in result.diagnostics:
        active.info(f"  {line}")


def _docker_build_image(
    spec: _DockerBuildSpec, *, verbose: bool, reporter: ImageBuildReporter | None = None
) -> int:
    """Run one specified image build and return Docker's exit status."""
    from booley.runtime.images import host_base_acquisition

    active = _active_reporter(reporter)
    action = "Rebuilding" if spec.exists else "Building"
    active.info(f"{action} {spec.image} image — {spec.build_note}.")
    timeout_seconds = host_base_acquisition.build_timeout()
    try:
        result = run_docker_build(
            _docker_build_command(spec),
            image=spec.image,
            verbose=verbose,
            timeout=timeout_seconds,
            current_request=spec.capacity_request,
            remaining_plan=spec.capacity_plan,
        )
        _render_build_diagnostics(result, reporter=active)
        if result.timed_out or result.returncode is None:
            _report_build_timeout(timeout_seconds, reporter=active)
        return result.returncode
    except DockerCapacityError:
        raise
    except subprocess.TimeoutExpired:
        _report_build_timeout(timeout_seconds, reporter=active)
    except (FileNotFoundError, OSError) as e:
        active.err(f"docker build failed: {e}")
        raise ImageLifecycleError(str(e)) from e


def _report_build_timeout(
    timeout_seconds: int, *, reporter: ImageBuildReporter | None = None
) -> NoReturn:
    active = _active_reporter(reporter)
    active.err(
        f"docker build timed out after {format_duration(timeout_seconds)} "
        "(override with BOOLEY_IMAGE_BUILD_TIMEOUT)"
    )
    raise ImageLifecycleError("build timed out")


def _built_role(node: ImageNode) -> ImageRole:
    """A built image node always has a role."""
    assert node.role is not None, "a built image node has a role"
    return node.role


def _capacity_request(node: ImageNode, *, output_tag: str | None = None) -> DockerBuildRequest:
    """Project one BUILD node into validated Docker capacity facts."""
    estimate = (
        BuildEstimateClass.THIN_OVERLAY
        if node.role is ImageRole.WHEEL_OVERLAY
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
        project_root: Path | None,
        docker: DockerPort,
        *,
        verbose: bool,
        requests: tuple[DockerBuildRequest, ...] = (),
        reporter: ImageBuildReporter | None = None,
    ) -> None:
        self.project_root = project_root
        self.docker = docker
        self.verbose = verbose
        self.reporter = _active_reporter(reporter)
        self._wheel_sha256: str | None = None
        self.preserve_stamp = False
        self.rebuild_runtime_base = False
        self._requests = requests
        self._next_request_index = 0
        import booley

        self.source_root = booley.version_attribution.source_root

    def prepare(
        self, node: ImageNode, *, candidate_reference: str, parent_reference: str | None
    ) -> str:
        if node.role is ImageRole.RUNTIME_BASE:
            return self._acquire_runtime_base(node)
        if node.acquisition_policy is ArtifactPolicy.VERIFIED_RELEASE_ONLY:
            return self._pull_complete_release(node)
        parent_id = self.docker.image_id(parent_reference) if parent_reference else None
        if parent_reference is not None and parent_id is None:
            raise ImageLifecycleError(
                f"could not resolve prepared parent {parent_reference!r} for {node.reference}"
            )
        self._materialize_managed_project_recipe(node)
        self._build_role(node, candidate_reference, parent_reference, parent_id)
        if self.docker.image_id(candidate_reference) is None:
            raise ImageLifecycleError(f"candidate build produced no image {candidate_reference!r}")
        if node.manual_parent is not None:
            self._verify_manual_ancestry(candidate_reference, parent_id)
        return candidate_reference

    def _acquire_runtime_base(self, node: ImageNode) -> str:
        """Host Bootstrap builds, or relabels a contract-compatible, runtime base."""
        from booley.runtime.images import host_base_acquisition

        if self.project_root is not None:
            raise ImageLifecycleError(
                "Project builders cannot acquire the runtime base; run booley bootstrap"
            )
        if self.source_root is None:
            raise ImageLifecycleError("runtime-base acquisition has no verified source context")
        remaining = self._requests[self._next_request_index + 1 :]
        try:
            host_base_acquisition.acquire(
                self.source_root,
                rebuild=self.rebuild_runtime_base,
                capacity_plan=DockerBuildPlan((_capacity_request(node), *remaining)),
                verbose=self.verbose,
            )
        except DockerCapacityError:
            raise
        except host_base_acquisition.RuntimeBaseBuildError as exc:
            _report_runtime_base_build_failure(exc, reporter=self.reporter)
        except (OSError, ValueError, RuntimeError) as exc:
            self.reporter.err(f"runtime-base acquisition failed: {exc}")
            raise ImageLifecycleError(str(exc)) from exc
        self._next_request_index += 1
        return node.reference

    def _verify_manual_ancestry(self, candidate: str, parent_id: str | None) -> None:
        parent = self.docker.inspect(parent_id) if parent_id else None
        if not runtime_lifecycle.descends_from(parent, self.docker.inspect(candidate)):
            raise ImageLifecycleError(
                "manual Project recipe final image does not descend from the verified selected parent"
            )

    def _pull_complete_release(self, node: ImageNode) -> str:
        published = node.published_reference or node.reference
        if node.role is not ImageRole.WHEEL_OVERLAY or published not in {
            BASE_IMAGE,
            *FLAVOR_RECIPES,
        }:
            raise ImageLifecycleError(
                f"no complete published Sandbox Image exists for {node.reference}"
            )
        if not _try_pull_image(node.payload.version, published, reporter=self.reporter):
            raise ImageLifecycleError(
                f"could not pull current packaged Sandbox Image {node.reference}"
            )
        return remote_tag(published, node.payload.version)

    def _project_docker_dir(self) -> Path:
        assert self.project_root is not None, "only a Project build reads its Docker directory"
        return resolve_checkout_booley_dir(self.project_root) / "docker"

    def _materialize_managed_project_recipe(self, node: ImageNode) -> None:
        if node.role not in {ImageRole.PROJECT_SUBSTRATE, ImageRole.PROJECT_OVERLAY}:
            return
        if node.manual_parent is not None:
            return
        docker_dir = self._project_docker_dir()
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
            result = _docker_build_image(spec, verbose=self.verbose, reporter=self.reporter)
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

    def _inherited_wheel_sha(self, node: ImageNode, parent_id: str | None) -> str:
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
                self._project_docker_dir(),
                ((node.manual_parent or project_image.MANAGED_PROJECT_PARENT, parent),),
                (),
            )
        if node.role is not ImageRole.WHEEL_OVERLAY:
            raise ImageLifecycleError(f"unsupported image role {node.role!r}")
        if root is None:
            raise ImageLifecycleError("wheel build has no verified source context")
        _docker_build_wheel(
            root, verbose=self.verbose, preserve_stamp=self.preserve_stamp, reporter=self.reporter
        )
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
    return runtime_lifecycle.docker_adapter()


def _transaction_build_adapter(
    project_root: Path | None,
    docker: DockerPort,
    *,
    verbose: bool,
    requests: tuple[DockerBuildRequest, ...] = (),
    reporter: ImageBuildReporter | None = None,
) -> _IncrementalBuildAdapter:
    return _IncrementalBuildAdapter(
        project_root, docker, verbose=verbose, requests=requests, reporter=reporter
    )


def _artifact_policy(project_root: Path | None = None) -> ArtifactPolicy:
    """Select artifact acquisition from the authoritative installation identity."""
    import booley

    if booley.version_attribution.origin is VersionOrigin.SOURCE:
        return ArtifactPolicy.LOCAL_ONLY
    if booley.version_attribution.origin is VersionOrigin.DISTRIBUTION:
        if not embedded_official_release():
            return ArtifactPolicy.LOCAL_ONLY
        if project_root is not None and runtime_lifecycle.uses_managed_project_overlay(
            project_root
        ):
            return ArtifactPolicy.VERIFIED_RELEASE_THEN_LOCAL
        return ArtifactPolicy.VERIFIED_RELEASE_ONLY
    raise ImageLifecycleError(
        "cannot select managed Sandbox Images because the running Booley code is "
        "neither an attributed source checkout nor an installed distribution"
    )


def reconcile_host(
    intent: Intent,
    *,
    verbose: bool = False,
    capacity_plan: DockerBuildPlan | None = None,
    reporter: ImageBuildReporter | None = None,
    source_checkout: Path | None = None,
) -> LifecycleResult:
    """Plan, prepare, and commit the host chain under the installation's artifact policy."""
    docker = _docker_adapter()
    observed = runtime_lifecycle.plan(
        HostImageScope(), docker=docker, artifact_policy=_artifact_policy(), intent=intent
    )
    if intent is Intent.CHECK:
        return runtime_lifecycle.planned_result(observed, docker)
    host_nodes = {node.reference for node in observed.nodes}
    future = tuple(
        request
        for request in (capacity_plan.requests if capacity_plan is not None else ())
        if request.output_tag not in host_nodes
    )
    builds = any(step.action is PlanAction.BUILD for step in observed.steps)
    if not builds:
        future = ()
    prepared = prepare_convergence(
        observed,
        verbose=verbose,
        future_requests=future,
        reporter=reporter,
        source_checkout=source_checkout,
    )
    try:
        result = commit_convergence(prepared)
    except BaseException:
        abort_convergence(prepared)
        raise
    if result.status is Status.CHANGED and builds:
        _report_build_cache(reporter=reporter)
    return result


def plan_project(scope: ProjectImageScope, *, intent: Intent = Intent.ENSURE) -> LifecyclePlan:
    """Plan source/release convergence using the installed artifact policy."""
    docker = _docker_adapter()
    return runtime_lifecycle.plan(
        scope, docker=docker, artifact_policy=_artifact_policy(scope.project_root), intent=intent
    )


def host_capacity_requests(intent: Intent) -> tuple[DockerBuildRequest, ...]:
    """Return the local Host Bootstrap build sequence the host plan makes, without mutation."""
    observed = runtime_lifecycle.plan(
        HostImageScope(),
        docker=_docker_adapter(),
        artifact_policy=_artifact_policy(),
        intent=intent,
    )
    planned = capacity_plan(observed)
    return planned.requests if planned is not None else ()


def _resolve_source_checkout_pointer(source_checkout: Path | None) -> Path | None:
    """Resolve an explicit source-checkout pointer or its environment fallback."""
    if source_checkout is not None:
        if not str(source_checkout).strip():
            raise ImageLifecycleError("source-checkout pointer must not be empty")
        return source_checkout
    raw = os.environ.get(SOURCE_CHECKOUT_ENV, "").strip()
    return Path(raw) if raw else None


@contextmanager
def _verified_source_context(
    needs_source: bool, *, source_checkout: Path | None = None
) -> Iterator[Path | None]:
    import booley

    if not needs_source or booley.version_attribution.origin is not VersionOrigin.DISTRIBUTION:
        yield booley.version_attribution.source_root
        return
    pointer = _resolve_source_checkout_pointer(source_checkout)
    with ExitStack() as stack:
        if pointer is not None:
            try:
                root = stack.enter_context(verified_source_checkout_context(pointer))
            except (OSError, ValueError) as error:
                raise ImageLifecycleError(
                    f"cannot verify the candidate Sandbox Image source checkout: {error}"
                ) from error
        else:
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


def prepare_convergence(
    lifecycle_plan: LifecyclePlan,
    *,
    verbose: bool = False,
    future_requests: tuple[DockerBuildRequest, ...] = (),
    reporter: ImageBuildReporter | None = None,
    source_checkout: Path | None = None,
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
        step.action is PlanAction.BUILD
        and node.role
        in {ImageRole.RUNTIME_BASE, ImageRole.STANDARD_SUBSTRATE, ImageRole.WHEEL_OVERLAY}
        and node.acquisition_policy is not ArtifactPolicy.VERIFIED_RELEASE_ONLY
        for node, step in zip(lifecycle_plan.nodes, lifecycle_plan.steps, strict=True)
    )
    with _verified_source_context(needs_source, source_checkout=source_checkout) as source_root:
        builder = _transaction_build_adapter(
            lifecycle_plan.project_root,
            docker,
            verbose=verbose,
            requests=build_plan.requests if build_plan is not None else (),
            reporter=reporter,
        )
        builder.source_root = source_root
        builder.rebuild_runtime_base = any(
            step.role is ImageRole.RUNTIME_BASE and step.reason.code == "refresh"
            for step in lifecycle_plan.steps
        )
        builder.preserve_stamp = (
            needs_source and booley.version_attribution.origin is VersionOrigin.DISTRIBUTION
        )
        return runtime_lifecycle.prepare(
            lifecycle_plan, docker=docker, builder=builder, verbose=verbose
        )


def commit_convergence(prepared: PreparedConvergence) -> LifecycleResult:
    """Adopt one previously prepared convergence."""
    return runtime_lifecycle.commit(prepared, docker=_docker_adapter())


def abort_convergence(prepared: PreparedConvergence) -> None:
    """Discard one previously prepared convergence."""
    runtime_lifecycle.abort(prepared, docker=_docker_adapter())


def reconcile_project(
    scope: ProjectImageScope,
    intent: Intent,
    *,
    verbose: bool = False,
    reporter: ImageBuildReporter | None = None,
    snapshot_tags: Callable[[str, Iterable[ImageReference]], dict[str, str]] | None = None,
    record_superseded: Callable[[str, dict[str, str], dict[str, str]], tuple[str, ...]]
    | None = None,
) -> LifecycleResult:
    """Plan, preflight, prepare, and atomically adopt one Project image graph."""
    observed = plan_project(scope, intent=intent)
    if intent is Intent.CHECK or (
        observed.nodes[0].role is ImageRole.EXTERNAL and len(observed.nodes) == 1
    ):
        return runtime_lifecycle.planned_result(observed, _docker_adapter())
    prepared = prepare_convergence(observed, verbose=verbose, reporter=reporter)
    identity = str(scope.project_root.resolve())
    docker = _docker_adapter()
    before: dict[str, str] | None = None
    try:
        if snapshot_tags is not None:
            before = snapshot_tags(identity, docker.image_references())
        result = commit_convergence(prepared)
    except BaseException:
        abort_convergence(prepared)
        raise
    if snapshot_tags is None or record_superseded is None or before is None:
        return result
    try:
        after = snapshot_tags(identity, docker.image_references())
        superseded = record_superseded(identity, before, after)
    except (RuntimeError, OSError) as exc:  # adoption succeeded; only cleanup is lost
        logger.warning("superseded Sandbox Images will stay: %s", exc)
        return result
    return replace(result, superseded=superseded)
