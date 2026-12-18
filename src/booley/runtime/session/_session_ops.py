"""Shared low-level Sandbox Docker, inspection, and remedy operations.

Internal layer beneath :mod:`sandbox_up`, :mod:`runtime_attachment`, and
:mod:`session_runtime` so session startup modules form a strict downward DAG.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from booley.core import docker_cli
from booley.core.boundary import require_str_value
from booley.core.differences import format_differences
from booley.core.sandbox_layout import WORK_DIR
from booley.runtime import host_docker as idk
from booley.runtime import runtime_context, sandbox_apply, sandbox_spec
from booley.runtime.platform_paths import run_captured_bounded
from booley.runtime.session import session_admission, session_argv
from booley.runtime.session import session_issuance as runtime_spec
from booley.runtime.session_errors import SessionError

if TYPE_CHECKING:
    from booley.eda.provisioning.authority import LicenseProfile
    from booley.runtime.session.session_admission import Sandbox
    from booley.runtime.session.session_issuance import Issuance

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

# The in-Sandbox entry of the UI controls, followed by a verb.
T3_ENTRY = "python -m booley.harness.incontainer_t3 "
T3_START_HOOK = f"{T3_ENTRY}start"
T3_UNREGISTERED_TOKEN = "t3:unregistered"
T3_UNREGISTERED_WARNING = (
    "warning: Booley UI is running, but automatic Project registration did not complete; "
    f"rerun `booley session up` to retry, or add `{WORK_DIR}` manually in Booley UI."
)
_T3_STATUS_TOKEN = re.compile(r"t3:[a-z-]+")


def requested_issued_license(workspace: Path, issuance: Issuance) -> LicenseProfile | None:
    """Resolve exactly the licence named by a validated Sandbox issuance."""
    return runtime_spec.requested_license(workspace, expected_name=issuance.license_profile)


def docker_stdout(argv: list[str]) -> str | None:
    """Stripped stdout of *argv*, or None if docker is missing, the call failed, or it timed out.

    Every probe below is advisory — it decides whether to *warn*, never whether
    to proceed — so a host without Docker, or an object that vanished mid-probe,
    must read as "nothing to say" rather than blow up the caller.
    """
    try:
        result = run_argv(argv, timeout=session_admission.DOCKER_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def probe_container(name: str, read: Callable[..., _T], **options: Any) -> _T | None:
    """Return ``read(<runner>, "container", name, ...)``, or None when Docker cannot answer.

    Same timeout and "nothing to say" rule as :func:`docker_stdout`.
    """
    try:
        return read(
            docker_runner, "container", name, timeout=session_admission.DOCKER_TIMEOUT_S, **options
        )
    except (docker_cli.InspectError, OSError, subprocess.SubprocessError):
        return None


def _container_image_id(name: str) -> str | None:
    return probe_container(
        name, docker_cli.inspect_value, template="{{json .Image}}", require=require_str_value
    )


def _running_sandbox_containers() -> list[str]:
    """Names of every running container carrying the Sandbox role label."""
    names = docker_stdout(
        [
            "docker",
            "ps",
            "--filter",
            f"label={sandbox_spec.INTERACTIVE_ROLE_LABEL}",
            "--format",
            "{{.Names}}",
        ]
    )
    if names is None:
        return []
    return [name for line in names.splitlines() if (name := line.strip())]


def sessions_on_stale_image(workspace: Path, image: str) -> list[str]:
    """Running Sandbox containers for *workspace* not on *image*'s current ID.

    A rebuild moves the tag; it does not touch a container already created from
    the old image, which keeps serving the layers it was born with. The tag being
    unchanged is precisely what makes this invisible — so compare resolved image
    *IDs*, never names. Callers use this to tell the user their fresh build is not
    what the live session is running.

    Empty on any doubt: this only ever gates a warning, and a false alarm is worse
    than a missed one. A missing image is silent; a Docker failure while resolving
    *image* logs a warning naming it, so a blind probe is not mistaken for "none".
    """
    try:
        image_id = idk.image_id(image)
    except idk.ImageInspectError as exc:
        logger.warning("cannot check running Sandboxes against image %r: %s", image, exc)
        return []
    if not image_id:
        return []
    canonical = sandbox_spec.session_container_name(workspace)
    stale: list[str] = []
    for name in _running_sandbox_containers():
        if name != canonical:
            continue
        container_image = _container_image_id(name)
        if container_image and container_image != image_id:
            stale.append(name)
    return stale


def stale_image_advice(workspace: Path) -> str:
    """Steps that restart the live Sandbox on the image just built."""
    return sandbox_apply.apply_steps(managed=session_admission.image_is_managed(workspace))


def run_argv(
    argv: list[str], *, capture: bool = True, timeout: int | None = None
) -> subprocess.CompletedProcess[str]:
    """Run *argv*, by default capturing its text output.

    A captured call with a *timeout* is bounded: on timeout the whole process
    tree is killed and ``subprocess.TimeoutExpired`` is raised within a bounded
    margin even if a descendant still holds the output pipes. A call without a
    *timeout* waits for the command; an uncaptured call with a *timeout* uses
    ``subprocess.run``'s timeout, which kills only the direct child.
    """
    logger.debug("running: %s", " ".join(argv))
    env = argv.environment if isinstance(argv, session_argv.DockerRunArgv) else None
    if capture and timeout is not None:
        # subprocess.run kills only the direct child on timeout and, on Windows,
        # then waits on the output pipes with no limit.
        return run_captured_bounded(argv, timeout=timeout, env=env)
    return subprocess.run(
        argv,
        env=env,
        capture_output=capture,
        timeout=timeout,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def docker_runner(args: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    """The core Docker ``Runner`` over :func:`run_argv`, so admission calls reach its debug log."""
    return run_argv(["docker", *args], timeout=timeout)


def spec_refusal_remedy(workspace: Path, exc: Exception) -> str:
    """Name the host workflow that cures one Sandbox spec refusal."""
    if isinstance(exc, runtime_spec.HostPolicyError):
        return f"fix {exc.path} on the host, then start the Sandbox again"
    if isinstance(exc, runtime_spec.ProjectConfigError):
        return f"fix {exc.location}, then start the Sandbox again"
    if isinstance(exc, runtime_spec.DockerUnavailableError):
        return "check that Docker is running and responsive, then try again"
    return sandbox_remedy(workspace)


def _inspected_running(state: dict[str, Any]) -> bool | None:
    status = state.get("State")
    if not isinstance(status, dict) or not isinstance(status.get("Running"), bool):
        return None
    return status["Running"]


def _docker_swap_limit_supported() -> bool:
    """False only when Docker explicitly reports swap-limit accounting is disabled."""
    return docker_stdout(["docker", "info", "--format", "{{.SwapLimit}}"]) != "false"


def container_matches_issuance(
    name: str,
    issuance: Issuance,
    *,
    spec: sandbox_spec.SandboxSpec,
    expected_id: str | None = None,
    require_gateway: bool = True,
) -> bool:
    """True when an existing container exactly matches its trusted issuance."""
    labels = probe_container(name, docker_cli.inspect_labels, allow_empty=True)
    if labels is None or not runtime_spec.labels_cover(issuance, labels):
        return False
    state = probe_container(name, docker_cli.inspect)
    if state is None:
        return False
    image_id = getattr(issuance, "image_id", None)
    if not isinstance(image_id, str) or not image_id:
        return False
    return session_argv.container_matches_sandbox_spec(
        state,
        spec,
        image_id=image_id,
        expected_id=expected_id,
        swap_limit_supported=_docker_swap_limit_supported,
        require_gateway=require_gateway,
    )


def flag_values(raw: object, flag: str) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [raw[index + 1] for index, value in enumerate(raw[:-1]) if value == flag]


def run_hook(
    name: str, hook: str, label: str, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a lifecycle hook, warning (not failing) when it errors.

    The hooks are best-effort by construction — the seed steps already end in
    ``|| true`` because a missing host credential is a legitimate state — so a
    non-zero exit here means the *registrar* failed. That leaves a usable
    container with no MCP endpoint, which is worth a loud warning but not a
    teardown: the user can re-run `booley session up` once the cause is fixed.
    """
    result = run_argv(session_argv.hook_argv(name, hook, env))
    if result.returncode != 0:
        logger.warning(
            "%s failed (exit %d): %s", label, result.returncode, docker_cli.failure_detail(result)
        )
    return result


def _t3_hook_status(result: subprocess.CompletedProcess[str]) -> str | None:
    """Return the last ``t3:<status>`` token emitted by a UI start hook, or ``None``."""
    status: str | None = None
    for stream in (result.stderr, result.stdout):
        for token in (stream or "").split():
            if _T3_STATUS_TOKEN.fullmatch(token):
                status = token
    return status


def warn_if_t3_unregistered(*results: subprocess.CompletedProcess[str]) -> None:
    """Warn on stderr once if the final T3 status across *results* is ``t3:unregistered``."""
    final_status: str | None = None
    for result in results:
        status = _t3_hook_status(result)
        if status is not None:
            final_status = status
    if final_status == T3_UNREGISTERED_TOKEN:
        print(T3_UNREGISTERED_WARNING, file=sys.stderr)


def start_t3_ui_hook(name: str) -> None:
    """Start or reconcile the in-Sandbox T3 Code UI and warn if Project registration failed."""
    warn_if_t3_unregistered(run_hook(name, T3_START_HOOK, "T3 Code start"))


def resolve_running_sandbox(workspace: Path) -> Sandbox | None:
    """Select structurally, independently of the current host issuance."""
    try:
        candidates = session_admission.running_project_sandboxes(workspace, run=docker_runner)
    except session_admission.AdmissionError as exc:
        raise SessionError(str(exc)) from exc
    if len(candidates) > 1:
        names = ", ".join(repr(item.name) for item in candidates)
        raise SessionError(
            f"multiple running Sandboxes serve this Project: {names}; "
            "stop all but the current issued Sandbox"
        )
    return candidates[0] if candidates else None


def verify_refreshed_session(
    workspace: Path,
    expected_image_id: str,
    *,
    expected_wheel_source_fingerprint: str | None = None,
    expected_wheel_sha256: str | None = None,
) -> None:
    """Verify image and installed-wheel identity after recreation."""
    name = sandbox_spec.session_container_name(workspace)
    actual_image_id = _container_image_id(name)
    if actual_image_id != expected_image_id:
        raise SessionError(
            f"refreshed Sandbox uses {actual_image_id or '<unknown>'}, "
            f"expected {expected_image_id}"
        )
    if expected_wheel_source_fingerprint is None and expected_wheel_sha256 is None:
        return
    _verify_wheel_identity(name, expected_wheel_source_fingerprint, expected_wheel_sha256)


def _verify_wheel_identity(
    name: str, expected_source: str | None, expected_sha256: str | None
) -> None:
    probe = (
        "import importlib.metadata, json, os; "
        "import booley; "
        "from booley.runtime.images import embedded_wheel_source_fingerprint; "
        "print(json.dumps({"
        "'source': embedded_wheel_source_fingerprint() or '', "
        "'sha256': os.environ.get('BOOLEY_WHEEL_SHA256', ''), "
        "'package_version': importlib.metadata.version('booley-rtl'), "
        "'module_version': booley.__version__}))"
    )
    result = run_argv(["docker", "exec", name, "python3", "-I", "-c", probe], capture=True)
    try:
        identity = json.loads(result.stdout)
    except json.JSONDecodeError:
        detail = docker_cli.failure_detail(result, "probe produced no output")
        raise SessionError("refreshed Sandbox wheel identity probe failed: " + detail) from None
    if result.returncode != 0 or not isinstance(identity, dict):
        detail = docker_cli.failure_detail(result, "probe produced no output")
        raise SessionError("refreshed Sandbox wheel identity probe failed: " + detail)
    source = identity.get("source")
    wheel_sha256 = identity.get("sha256")
    package_version = identity.get("package_version")
    module_version = identity.get("module_version")
    expected = {
        "source_fingerprint": expected_source,
        "wheel_sha256": expected_sha256,
        "package_version": module_version,
    }
    actual = {
        "source_fingerprint": source,
        "wheel_sha256": wheel_sha256,
        "package_version": package_version,
    }
    if (
        (expected_source is not None and source != expected_source)
        or (expected_sha256 is not None and wheel_sha256 != expected_sha256)
        or (not package_version or package_version != module_version)
    ):
        raise SessionError(
            "refreshed Sandbox wheel identity does not match: "
            + format_differences(expected, actual)
        )


def _misnamed_stamp_prefix(workspace: Path) -> str:
    """Name the file to remove first when the issuance stamp is named by the old rule."""
    store = runtime_spec.stamp_store()
    root = str(workspace.resolve())
    try:
        store.locate(root)
    except runtime_spec.RuntimeSpecError:
        return f"remove {store.paths(root)[-1]}, then "
    return ""


def sandbox_remedy(workspace: Path, *, checkout: Path | None = None) -> str:
    """Choose the documented host workflow that recreates the Project's Sandbox.

    *checkout* is where the user reads the remedy, when that may be a linked worktree.
    """
    if runtime_context.inside_session_runtime():
        return sandbox_apply.in_sandbox_steps()
    refreshable = True
    try:
        runtime_spec.load_issued_snapshot(workspace)
    except runtime_spec.RuntimeSpecError:
        # An absent stamp or supported prior-version stamp is what refresh repairs;
        # a corrupt, foreign, or misnamed stamp still needs the reseed workflow.
        refreshable = runtime_spec.stamp_is_refreshable(workspace)
    managed = session_admission.image_is_managed(workspace)
    prefix = "" if managed else "rebuild/pull the selected external image, then "
    if not refreshable:
        prefix = _misnamed_stamp_prefix(workspace) + prefix
    return prefix + sandbox_apply.apply_steps(
        managed=managed, refreshable=refreshable, checkout=checkout
    )
