"""Host-side Doctor diagnostic producers.

Returns frozen ``DiagnosticReport`` and typed result dataclasses without
presentation coupling so ``booley doctor`` (and future host-only entry points)
can share host diagnostic logic cleanly.
"""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from booley.audit import resource_policy
from booley.audit.diagnostic_results import DiagnosticReport, Findings
from booley.config.agent import env_auth_handoff, gateway_handoff_active
from booley.config.gateway import GATEWAY_AUTH
from booley.config.sandbox import project_image_name
from booley.core import docker_cli, sandbox_detection, sandbox_layout
from booley.core.boundary import require_list, require_str_value
from booley.harness import host_diagnostics, image_lifecycle
from booley.harness.setup import readiness
from booley.harness.setup.docker_image import DOCKER_IMAGE, FLAVOR_IMAGES
from booley.harness.setup.readiness import ProjectAudit
from booley.runtime import auth_token, runtime_context, session
from booley.runtime import host_docker as idk
from booley.runtime.images import (
    DockerImageError,
    IdentityStatus,
    ImageLifecycleError,
    ImageProvenanceError,
    ProjectImageScope,
    compare_issued_build,
    probe_docker_host_memory,
)
from booley.runtime.images import Intent as ImageLifecycleIntent
from booley.runtime.images import Status as ImageLifecycleStatus
from booley.runtime.sandbox_apply import UNKNOWN_SANDBOX_STEPS

_CONTAINER_CLI = "doc" + "ker"
_AGENT_APP_LABELS = {auth_token.APP_CLAUDE: "Claude Code", auth_token.APP_CODEX: "Codex"}

# Both runtime-marker failures share one fix: the marker is baked by
# the sandbox image build, and the derived-image drift gotcha means the base
# rebuild alone silently leaves per-project images stale.
RUNTIME_MARKER_FIX = (
    f"the image predates the Sandbox runtime marker; recreate the Sandbox: {UNKNOWN_SANDBOX_STEPS}"
)


@dataclass(frozen=True, slots=True)
class SandboxRecoveryResult:
    """Host-side Sandbox recovery check outcome."""

    report: DiagnosticReport
    startup_error: session.SessionError | None = None


@dataclass(frozen=True, slots=True)
class SandboxImageFreshnessResult:
    """Host-side Sandbox Image existence and freshness check outcome."""

    report: DiagnosticReport
    image_present: bool


@dataclass(frozen=True, slots=True)
class HostSandboxIssuanceRequest:
    """Inputs for host-side Sandbox Issuance, Project Grants, and interactive Git checks."""

    project: ProjectAudit
    sandbox: ProjectAudit
    docker_exe: str | None
    image: str
    declared_provider: str | None
    declared_clis: tuple[str, ...] | None
    fpga_enabled: bool


def _merge_reports(*reports: DiagnosticReport) -> DiagnosticReport:
    """Combine ordered diagnostic reports while preserving detail finding offsets."""
    findings = tuple(finding for report in reports for finding in report.findings)
    offsets: list[tuple[int, DiagnosticReport]] = []
    offset = 0
    for report in reports:
        offsets.append((offset, report))
        offset += len(report.findings)
    details = tuple(
        replace(
            detail, after_finding=detail.after_finding + base if detail.after_finding > 0 else 0
        )
        for base, report in offsets
        for detail in report.details
    )
    return DiagnosticReport(findings, details)


def inspect_host_prerequisites(project_root: Path) -> host_diagnostics.HostDiagnosticResult:
    """Run host prerequisites and Docker daemon checks for *project_root*."""
    sandbox_root = runtime_context.linked_worktree_owner(project_root) or project_root
    return host_diagnostics.inspect_host(project_root, sandbox_root=sandbox_root)


def inspect_sandbox_recovery() -> SandboxRecoveryResult:
    """Warn, before any Sandbox entry, when a lifecycle command must complete recovery."""
    if runtime_context.inside_session_runtime():
        return SandboxRecoveryResult(DiagnosticReport())
    try:
        pending = session.recovery_pending()
    except session.SessionError as exc:
        return SandboxRecoveryResult(DiagnosticReport(), startup_error=exc)
    if not pending:
        return SandboxRecoveryResult(DiagnosticReport())
    error = session.RecoveryPendingError()
    findings = Findings()
    findings.warn(
        f"{error}; Doctor skips the checks that need the Sandbox",
        "run `booley session up`, which completes the recovery, then rerun `booley doctor`",
        check_id="host.sandbox-recovery-pending",
    )
    return SandboxRecoveryResult(findings.report(), startup_error=error)


def inspect_host_worktree_portability(
    project: ProjectAudit, docker_exe: str | None, sandbox_image: str
) -> DiagnosticReport:
    """Inspect host-side worktree portability readiness."""
    request = readiness.WorktreePortabilityRequest(
        project=project, docker_exe=docker_exe, sandbox_image=sandbox_image, inside_runtime=False
    )
    return readiness.inspect_worktree_portability(request)


def expected_sandbox_spec(project_root: Path) -> Callable[[str | None], dict[str, Any]] | None:
    """How inspection rebuilds the spec ``booley init`` would write; ``None`` in the Sandbox.

    Inside the Sandbox the host inputs init reads are invisible, so inspection
    compares only the host-independent parts of the spec instead.
    """
    if runtime_context.inside_session_runtime():
        return None
    from booley.harness import init_cmd

    return functools.partial(init_cmd.current_interactive_spec, project_root)


def image_env(docker_exe: str, image: str) -> list[Any]:
    """Return the env entries baked into *image*; Docker CLI failures pass through."""
    return docker_cli.inspect_value(
        idk.runner(docker_exe),
        "image",
        image,
        timeout=10,
        template="{{json .Config.Env}}",
        require=require_list,
    )


def image_env_value(docker_exe: str, image: str, key: str) -> str | None:
    """Return the baked value of env var *key* in *image*, or None if unset."""
    try:
        env_list = image_env(docker_exe, image)
    except (docker_cli.InspectError, subprocess.SubprocessError, FileNotFoundError):
        return None
    prefix = f"{key}="
    for entry in env_list:
        if isinstance(entry, str) and entry.startswith(prefix):
            return entry[len(prefix) :]
    return None


def inspect_image_runtime_marker(docker_exe: str | None, sandbox_image: str) -> DiagnosticReport:
    """Host-side runtime check: the Sandbox Image must bake ``BOOLEY_CONTAINER=1``."""
    findings = Findings()
    if not docker_exe:
        findings.skip("sandbox image runtime marker check skipped - container runtime unavailable")
        return findings.report()
    try:
        env_list = image_env(docker_exe, sandbox_image)
    except (subprocess.SubprocessError, FileNotFoundError):
        findings.skip("sandbox image runtime marker check skipped - image inspect failed")
        return findings.report()
    except docker_cli.InspectError as exc:
        if exc.result is not None:
            findings.skip(
                f"sandbox image runtime marker check skipped - image {sandbox_image} not present"
            )
            return findings.report()
        env_list = []
    if "BOOLEY_CONTAINER=1" in env_list:
        findings.pass_(f"{sandbox_image} bakes BOOLEY_CONTAINER=1 (runtime marker)")
    else:
        findings.warn(
            f"{sandbox_image} does not bake BOOLEY_CONTAINER=1 — {RUNTIME_MARKER_FIX}",
            check_id="sandbox.runtime-marker",
        )
    return findings.report()


def _check_host_agent_session(findings: Findings) -> None:
    """Host agents are expected for Project Setup; explain the Sandbox boundary."""
    app = runtime_context.agent_session_app()
    if app is None:
        message = "host shell — Booley Flows live in the Sandbox"
    else:
        message = (
            f"{app} is running on the HOST, as expected for host-side Project Setup. "
            "The Booley MCP server, booley_status, and Booley Flows (sim, lint, synth) "
            "exist only inside the Sandbox. For Interactive work, run `booley session up`, "
            "open the pairing link it prints and work in a T3 Code thread"
        )
    findings.pass_(message, check_id="session.agent-on-host")


def inspect_host_runtime_location(docker_exe: str | None, sandbox_image: str) -> DiagnosticReport:
    """Run host-side runtime location, host shell/agent, and baked runtime marker checks."""
    findings = Findings()
    if os.environ.get("BOOLEY_CONTAINER") == "0" and sandbox_detection.container_marker_file():
        findings.pass_(
            "BOOLEY_CONTAINER=0 set: this container counts as a Booley host (explicit override)",
            check_id="sandbox.runtime-marker",
        )
    _check_host_agent_session(findings)
    return _merge_reports(
        findings.report(), inspect_image_runtime_marker(docker_exe, sandbox_image)
    )


def read_docker_host_memory(
    docker_exe: str | None, sandbox_image: str
) -> tuple[resource_policy.HostMemory | None, str]:
    """Probe the Docker host's memory and swap, or return ``None`` with the error detail."""
    if docker_exe is None:
        return None, "Docker is not available"
    try:
        return probe_docker_host_memory(sandbox_image), ""
    except DockerImageError as exc:
        return None, str(exc)


def docker_image_exists(image: str, *, docker_exe: str | None = None) -> bool:
    """Return whether *image* is available locally."""
    if image == DOCKER_IMAGE and docker_exe is None:
        return idk.image_exists(image)
    exe = docker_exe or shutil.which(_CONTAINER_CLI)
    if not exe:
        return False
    return idk.image_exists(image, executable=exe, timeout=10)


def _parse_docker_created(value: str) -> float | None:
    """Parse a docker ``.Created`` RFC3339 timestamp into a UTC epoch."""
    match = re.match(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?", value.strip())
    if not match:
        return None
    base = match.group(1)
    frac = (match.group(2) or "")[:7]
    fmt = "%Y-%m-%dT%H:%M:%S.%f" if frac else "%Y-%m-%dT%H:%M:%S"
    try:
        dt = datetime.strptime(base + frac, fmt)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC).timestamp()


def image_created_epoch(docker_exe: str, image: str) -> float | None:
    """Return an image's build time as a UTC epoch, or None if unavailable."""
    try:
        created = docker_cli.inspect_value(
            idk.runner(docker_exe),
            "image",
            image,
            timeout=10,
            template="{{json .Created}}",
            require=require_str_value,
        )
    except (docker_cli.InspectError, subprocess.SubprocessError, FileNotFoundError):
        return None
    return _parse_docker_created(created)


def image_stale_remedy(project: ProjectAudit | None, checkout: Path | None) -> str:
    """Name the documented steps that recreate the Sandbox on a fresh image."""
    if project is None:
        return UNKNOWN_SANDBOX_STEPS
    return session.sandbox_remedy(project.project_root, checkout=checkout)


def _check_sandbox_image_provenance(
    project: ProjectAudit | None, image: str, findings: Findings, *, checkout: Path | None
) -> None:
    """Judge the Sandbox Image with the lifecycle CHECK that ``booley init --check-only`` runs."""
    if project is None:
        return
    try:
        result = image_lifecycle.reconcile_planned(
            ProjectImageScope(project.project_root), ImageLifecycleIntent.CHECK
        )
        unadopted = result.status is ImageLifecycleStatus.CURRENT and (
            idk.image_id(result.selected_reference) != result.selected_id
        )
    except (
        ImageLifecycleError,
        ImageProvenanceError,
        idk.ImageInspectError,
        OSError,
        ValueError,
    ) as exc:
        findings.skip(f"Sandbox Image provenance check could not run: {exc}")
        return
    if result.status is ImageLifecycleStatus.STALE or unadopted:
        reasons = ", ".join(dict.fromkeys(item.message for item in result.diagnostics))
        findings.warn(
            f"Sandbox Image '{image}' provenance is stale: "
            f"{reasons or 'the selected image is built but this Project has not adopted it'}. "
            f"Recreate the Sandbox: {image_stale_remedy(project, checkout)}.",
            check_id="sandbox.image-stale",
            subject=image,
            dedupe=image,
        )
    elif result.status is ImageLifecycleStatus.CURRENT:
        findings.pass_(f"Sandbox Image '{image}' provenance matches the current settings")


def _check_custom_image_freshness(
    project: ProjectAudit | None,
    docker_exe: str | None,
    image: str,
    findings: Findings,
    *,
    checkout: Path | None,
) -> None:
    """Warn when a hand-named ``[sandbox].image`` predates its project Dockerfile."""
    if not docker_exe or project is None:
        return
    if image == DOCKER_IMAGE or image == project_image_name(project.project_root):
        return
    dockerfile = project.common_booley_dir / "docker" / "Dockerfile"
    if not dockerfile.is_file():
        return
    created = image_created_epoch(docker_exe, image)
    if created is None:
        return
    try:
        dockerfile_mtime = dockerfile.stat().st_mtime
    except OSError:
        return
    if dockerfile_mtime > created:
        findings.warn(
            f"custom sandbox image '{image}' predates {dockerfile}; the container "
            "runs the old toolchain (edited Dockerfile, no rebuild); "
            f"{image_stale_remedy(project, checkout)}",
            check_id="sandbox.image-stale",
            subject=image,
            dedupe=image,
        )
    else:
        findings.pass_(f"custom sandbox image '{image}' is newer than its Dockerfile")


def _check_image_bakes_current_booley(
    project: ProjectAudit | None,
    docker_exe: str | None,
    image: str,
    findings: Findings,
    *,
    checkout: Path | None,
) -> None:
    """Report managed Sandbox Image freshness from authoritative provenance."""
    if not docker_exe:
        return
    generated = project_image_name(project.project_root) if project else None
    if image not in (DOCKER_IMAGE, generated, *FLAVOR_IMAGES) or project is None:
        return
    try:
        spec: Any = json.loads(
            sandbox_layout.devcontainer_path(project.project_root).read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        return
    issued_image = spec.get("image") if isinstance(spec, dict) else None
    if not isinstance(issued_image, str) or not issued_image:
        return
    result = compare_issued_build(issued_image, executable=docker_exe)
    if result.status is IdentityStatus.MISMATCH:
        findings.warn(
            f"issued Sandbox Image '{issued_image}' bakes Booley sources that no longer "
            f"match the canonical host installation ({result.detail}); the sandbox runs "
            "stale code (egress is locked, so it can't pip-install the "
            f"fix). Recreate the Sandbox: {image_stale_remedy(project, checkout)}.",
            check_id="sandbox.image-stale",
            subject=image,
            dedupe=image,
        )
    elif result.status is IdentityStatus.MATCH:
        findings.pass_(f"issued Sandbox Image '{issued_image}' bakes current Booley sources")


def inspect_sandbox_image_freshness(
    project: ProjectAudit | None, docker_exe: str | None, image: str, *, checkout: Path | None
) -> SandboxImageFreshnessResult:
    """Check Sandbox Image presence, read-only lifecycle provenance, and freshness."""
    findings = Findings()
    if not docker_exe:
        findings.skip("container checks skipped - no Docker/Podman runtime found on this host")
        return SandboxImageFreshnessResult(findings.report(), image_present=False)
    if not docker_image_exists(image, docker_exe=docker_exe):
        init = runtime_context.booley_init_command(checkout)
        findings.fail(f"{image} image missing", f"{init} or build the configured sandbox image")
        return SandboxImageFreshnessResult(findings.report(), image_present=False)
    findings.pass_(f"{image} image present")
    _check_sandbox_image_provenance(project, image, findings, checkout=checkout)
    _check_custom_image_freshness(project, docker_exe, image, findings, checkout=checkout)
    _check_image_bakes_current_booley(project, docker_exe, image, findings, checkout=checkout)
    return SandboxImageFreshnessResult(findings.report(), image_present=True)


def inspect_host_sandbox_issuance(request: HostSandboxIssuanceRequest) -> DiagnosticReport:
    """Inspect host-side Sandbox Issuance, Project Grants, live containers, and interactive Git."""
    runtime_request = session.RuntimeInspectionRequest(
        request.sandbox.project_root,
        request.image,
        request.docker_exe,
        declared_provider=request.declared_provider,
        declared_clis=request.declared_clis,
        eda=request.sandbox.eda,
        fpga_enabled=request.fpga_enabled,
        booley_dir=request.sandbox.booley_dir,
        expected_spec=expected_sandbox_spec(request.sandbox.project_root),
        checkout=request.project.project_root,
    )
    git_request = session.InteractiveGitRequest(
        request.project.project_root, request.project.booley_dir
    )
    return _merge_reports(
        session.inspect_runtime(runtime_request).report,
        session.inspect_interactive_git(git_request),
    )


def inspect_host_retained_resources(
    sandbox_root: Path, docker_exe: str | None
) -> DiagnosticReport:
    """Inspect retained Docker/Sandbox resources on the host."""
    return session.inspect_retained_resources(sandbox_root, docker_exe)


def inspect_host_t3_relay(project_root: Path) -> DiagnosticReport:
    """Inspect the host-side T3 Code UI relay."""
    return session.inspect_ui(project_root)


def inspect_host_gateway_handoff() -> DiagnosticReport:
    """Warn that a host-exported ``BOOLEY_PRIMARY_AUTH=gateway`` changes nothing."""
    findings = Findings()
    if env_auth_handoff() == GATEWAY_AUTH and not gateway_handoff_active():
        findings.warn(
            "BOOLEY_PRIMARY_AUTH=gateway is honored only inside a Sandbox that sets it "
            "(for example a Codespace); a Booley-issued Sandbox forwards the gateway "
            'for [agent.auth] codex = "gateway" instead',
            check_id="agent.credential-policy",
        )
    return findings.report()


def inspect_host_subscription_note(cli: str) -> DiagnosticReport:
    """Note on the host that *cli*'s subscription sign-in is graded inside the Sandbox."""
    findings = Findings()
    label = _AGENT_APP_LABELS[cli]
    findings.note(
        f"{label}: subscription sign-in is checked inside the Sandbox; "
        "run `booley doctor` in a T3 Code thread's terminal to check it "
        "(from a host shell: `booley session enter -- booley doctor`)"
    )
    return findings.report()
