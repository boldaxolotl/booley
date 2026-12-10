"""``booley host doctor`` - read-only host readiness checks for the Sandbox.

Composes the host diagnostic producers with the report policy ``booley doctor``
uses. It starts no Sandbox, builds, pulls or removes no image, and records no
Doctor stamp or deep result (ADR 0107).
"""

from __future__ import annotations

import argparse
from pathlib import Path

import booley
from booley.config.agent import BackendConfigError, project_credential_policies
from booley.config.flow_enablement import flow_enabled_from_config
from booley.harness import doctor_shared, host_doctor
from booley.harness.doctor_shared import DoctorProfile, Reporter
from booley.harness.setup import readiness
from booley.harness.setup.common import info
from booley.harness.setup.readiness import ProjectAudit


def run_host_doctor(args: argparse.Namespace, project_root: Path) -> int:
    """Run the host checks and return Doctor's exit code."""
    refused = doctor_shared.layout_refusal(project_root)
    if refused is not None:
        return refused
    doctor_shared.section("Booley Host Doctor")
    info(f"version: {booley.__version__}")
    verbose = getattr(args, "verbose", False)
    concise = getattr(args, "concise", False)
    profile = DoctorProfile(report_unused_waivers=False)
    link_failure = doctor_shared.booley_dir_link_failure(
        project_root, profile, verbose=verbose, concise=concise
    )
    if link_failure is not None:
        return link_failure.exit_code
    reporter = doctor_shared.create_reporter(
        project_root, profile=profile, verbose=verbose, concise=concise
    )
    doctor_shared.note_linked_worktree(project_root, reporter)
    _run_checks(project_root, reporter)
    return reporter.finish()


def _run_checks(project_root: Path, reporter: Reporter) -> None:
    """Report the host, then the Sandbox the main checkout would run."""
    doctor_shared.section("Host checks")
    host = host_doctor.inspect_host_prerequisites(project_root)
    reporter.diagnostics(host.report)
    loaded = readiness.load_project(project_root)
    reporter.diagnostics(loaded.report)
    project = loaded.project
    if project is None:
        reporter.skip_("Sandbox checks skipped - no valid project config")
        return
    _check_recovery(reporter)
    sandbox = doctor_shared.sandbox_project(project, reporter)
    _check_sandbox_image(project, sandbox, host.docker_exe, reporter)
    if sandbox is not None:
        _check_sandbox_setup(project, sandbox, host.docker_exe, reporter)


def _check_recovery(reporter: Reporter) -> None:
    """Report pending Sandbox recovery, or that it cannot be read."""
    recovery = host_doctor.inspect_sandbox_recovery()
    reporter.diagnostics(recovery.report)
    if recovery.startup_error is not None and not recovery.report.findings:
        reporter.fail_(f"cannot check for pending Sandbox recovery: {recovery.startup_error}")


def _check_sandbox_image(
    project: ProjectAudit, sandbox: ProjectAudit | None, docker_exe: str | None, reporter: Reporter
) -> None:
    """Worktree portability, runtime location and the Sandbox Image itself."""
    doctor_shared.section("Sandbox Image checks")
    image = doctor_shared.sandbox_image(sandbox)
    reporter.diagnostics(host_doctor.inspect_host_worktree_portability(project, docker_exe, image))
    reporter.diagnostics(host_doctor.inspect_host_runtime_location(docker_exe, image))
    freshness = host_doctor.inspect_sandbox_image_freshness(
        sandbox, docker_exe, image, checkout=project.project_root
    )
    reporter.diagnostics(freshness.report)


def _check_sandbox_setup(
    project: ProjectAudit, sandbox: ProjectAudit, docker_exe: str | None, reporter: Reporter
) -> None:
    """Sandbox Issuance and Project Grants, agent notes, retained resources and T3 Code."""
    doctor_shared.section("Sandbox setup checks")
    request = host_doctor.HostSandboxIssuanceRequest(
        project,
        sandbox,
        docker_exe,
        doctor_shared.sandbox_image(sandbox),
        doctor_shared.declared_provider(sandbox),
        doctor_shared.declared_clis(sandbox),
        flow_enabled_from_config("fpga", sandbox.booley_toml),
    )
    reporter.diagnostics(host_doctor.inspect_host_sandbox_issuance(request))
    reporter.diagnostics(host_doctor.inspect_host_gateway_handoff())
    for cli in _subscription_clis(sandbox):
        reporter.diagnostics(host_doctor.inspect_host_subscription_note(cli))
    reporter.diagnostics(
        host_doctor.inspect_host_retained_resources(sandbox.project_root, docker_exe)
    )
    doctor_shared.section("T3 Code checks")
    reporter.diagnostics(host_doctor.inspect_host_t3_relay(sandbox.project_root))


def _subscription_clis(sandbox: ProjectAudit) -> tuple[str, ...]:
    """The Agent CLIs whose declared policy signs in inside the Sandbox."""
    try:
        declared = project_credential_policies(sandbox.project_root, booley_dir=sandbox.booley_dir)
    except BackendConfigError:
        return ()  # `load_project` already reported the invalid [agent] table
    return tuple(cli for cli in declared.clis if declared.policies.get(cli) == "subscription")
