"""Project readiness: read-only checks of configuration and guidance.

These fixed operations run at separate composition points so Doctor can retain
its config, upgrade, guidance, Git, line-ending, orphan ordering.
Every check only inspects; a finding's fix hint names the command that repairs
it. No command rendering, Sandbox issuance, or full Init here.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import booley
from booley.audit import (
    agent_schema,
    config_common,
    core_tree_inspection,
    flow_schema,
    host_environment,
    project_schema,
)
from booley.audit.diagnostic_results import DiagnosticReport, Findings
from booley.config.eda import EdaConfig, parse_eda_config
from booley.core import booley_dir_parts
from booley.core.booley_dir import (
    BOOLEY_DIR_NAME,
    BooleyPaths,
    linked_worktree_main,
    resolve_main_checkout_root,
)
from booley.core.booley_dir_parts import in_linked_worktree
from booley.core.config_paths import resolve_toml
from booley.core.host_shell import quote_arg
from booley.harness.bootstrap import RELATIVE_WORKTREE_MIN_GIT_VERSION, parse_git_version
from booley.harness.setup import stealth_retirement
from booley.harness.setup.git_repo_policy import (
    WORKTREE_RELATIVE_KEY,
    read_local_config,
    worktree_policy_repositories,
)
from booley.harness.setup.guidance_links import guidance_links_current
from booley.harness.setup.line_endings import (
    LineEndingMode,
    LineEndingObservation,
    LineEndingObservationCode,
    LineEndingStatus,
    RepositoryLineEndingReport,
    line_ending_repository_display,
    reconcile_project_line_endings,
)
from booley.runtime import runtime_context
from booley.runtime.images import ImageLifecycleError, is_externally_managed
from booley.runtime.platform_paths import run_captured_bounded
from booley.runtime.worktrees import list_worktrees
from booley.targets.catalog import TargetCatalog

_REQUIRED_FLOW_TABLES = ("sim", "lint", "synth")
_GUIDANCE_BTOOL_MARKER = "booley_status"
_GUIDANCE_SANDBOX_MARKERS = ("inside the sandbox", "session runtime")
_STATE_TRANSIENT_DIR_NAMES = frozenset({"build", "_build", ".runtime", ".git", "tmp"})
MIN_PY = (3, 11)


@dataclass(frozen=True)
class ProjectAudit:
    """Validated setup inputs; later findings do not invalidate this snapshot."""

    project_root: Path
    booley_dir: Path
    booley_toml: dict[str, Any]
    first_target: str
    eda: dict[str, EdaConfig] = field(default_factory=dict)

    @property
    def common_booley_dir(self) -> Path:
        """The Main Booley Directory holding Common Booley State, e.g. the worktree registry."""
        return BooleyPaths.from_ambient(self.project_root).common_dir


@dataclass(frozen=True)
class ProjectLoadResult:
    """Resolved data location survives even a failed configuration audit."""

    report: DiagnosticReport
    booley_dir: Path | None
    project: ProjectAudit | None


@dataclass(frozen=True, slots=True)
class WorktreePortabilityRequest:
    """Inputs needed to inspect host/Sandbox worktree portability."""

    project: ProjectAudit
    docker_exe: str | None
    sandbox_image: str
    inside_runtime: bool


@dataclass(frozen=True, slots=True)
class LineEndingInspectionRequest:
    """Inputs needed to inspect line endings across the Project's repositories."""

    project_root: Path
    booley_dir: Path | None = None


def load_project(project_root: Path) -> ProjectLoadResult:
    """Read and validate checkout-local configuration, without repairs."""
    report = Findings()
    try:
        booley_dir = BooleyPaths.for_checkout(project_root).checkout_dir
    except FileNotFoundError:
        report.fail("Booley Directory not found", runtime_context.booley_init_hint())
        return ProjectLoadResult(report.report(), None, None)
    project = _check_project_setup(project_root, booley_dir, report)
    return ProjectLoadResult(report.report(), booley_dir, project)


def check_guidance(project: ProjectAudit) -> DiagnosticReport:
    """Inspect canonical guidance and the generated root links; never repairs."""
    report = Findings()
    _check_agents_md(project, report)
    return report.report()


def check_booley_dir_cores(project: ProjectAudit) -> DiagnosticReport:
    """Grade authored cores; never repairs."""
    report = Findings()
    _check_booley_dir_cores(project.booley_dir, report)
    return report.report()


def inspect_stealth_leftovers(project_root: Path) -> DiagnosticReport:
    """Report what Stealth Mode left on disk; never repairs."""
    return stealth_retirement.inspect_stealth_leftovers(project_root)


def inspect_installation() -> DiagnosticReport:
    """Check the running Python version and the installed Booley package."""
    report = Findings()
    version = sys.version_info
    add_environment_finding(
        host_environment.audit_python_version((version.major, version.minor), MIN_PY), report
    )
    report.pass_(f"booley package v{booley.__version__}")
    add_environment_finding(host_environment.audit_legacy_distribution(), report)
    return report.report()


def add_environment_finding(
    finding: host_environment.EnvironmentFinding, report: Findings
) -> None:
    """Add one environment audit finding to *report* at its own severity."""
    severity = finding.severity
    if severity is host_environment.EnvironmentSeverity.PASS:
        report.pass_(finding.message)
    elif severity is host_environment.EnvironmentSeverity.SKIP:
        report.skip(finding.message)
    elif severity is host_environment.EnvironmentSeverity.FAIL:
        report.fail(finding.message, finding.fix)
    else:
        assert finding.check_id is not None
        report.warn(finding.message, finding.fix, check_id=finding.check_id)


def inspect_line_endings(request: LineEndingInspectionRequest) -> DiagnosticReport:
    """Map the shared read-only line-ending report into findings; never repairs."""
    report = Findings()
    line_endings = reconcile_project_line_endings(
        request.project_root, request.booley_dir, mode=LineEndingMode.INSPECT
    )
    if line_endings.status is LineEndingStatus.NOT_APPLICABLE:
        report.skip("line endings: Project Root is not a git repo")
        return report.report()
    for repository in line_endings.repositories:
        _report_repository_line_endings(repository, report, request.project_root)
    for failure in line_endings.discovery_failures:
        display = line_ending_repository_display(failure.role, failure.candidate)
        report.warn(
            f"line endings: could not inspect {display}: {failure.detail}",
            check_id="git.line-endings-unreadable",
            subject=failure.role,
        )
    return report.report()


def _line_ending_observation(
    report: RepositoryLineEndingReport, *codes: LineEndingObservationCode
) -> LineEndingObservation | None:
    return next(
        (observation for observation in report.observations if observation.code in codes), None
    )


def _report_unreadable_line_endings(
    repository: RepositoryLineEndingReport, identity: str, report: Findings
) -> bool:
    observation = _line_ending_observation(
        repository,
        LineEndingObservationCode.AUTOCRLF_UNREADABLE,
        LineEndingObservationCode.LOCAL_AUTOCRLF_UNREADABLE,
        LineEndingObservationCode.EOL_SCAN_UNREADABLE,
        LineEndingObservationCode.STATUS_UNREADABLE,
    )
    if observation is None:
        return False
    messages = {
        LineEndingObservationCode.AUTOCRLF_UNREADABLE: "could not read core.autocrlf as a Git Boolean",
        LineEndingObservationCode.LOCAL_AUTOCRLF_UNREADABLE: "could not read repo-local core.autocrlf",
        LineEndingObservationCode.EOL_SCAN_UNREADABLE: "could not read `git ls-files --eol`",
    }
    detail = messages.get(observation.code, observation.detail or "inspection was incomplete")
    report.warn(
        f"line endings: {identity}: {detail}",
        check_id="git.line-endings-unreadable",
        subject=repository.repository.role,
    )
    return True


def _report_autocrlf_risk(
    repository: RepositoryLineEndingReport, identity: str, report: Findings, project_root: Path
) -> bool:
    risk = _line_ending_observation(
        repository,
        LineEndingObservationCode.AUTOCRLF_EFFECTIVE_TRUE,
        LineEndingObservationCode.AUTOCRLF_NOT_PINNED,
    )
    if risk is None:
        return False
    if risk.code is LineEndingObservationCode.AUTOCRLF_EFFECTIVE_TRUE:
        message = "core.autocrlf=true — the tree is LF today, but the next clone or checkout will re-create it with CRLF and break measurements"
    else:
        message = "core.autocrlf is not set locally — the effective value is false today, but a global config change can re-create CRLF checkouts"
    report.warn(
        f"{identity}: {message}",
        f"git -C {quote_arg(str(repository.repository.root))} config --local core.autocrlf false   (or re-run {runtime_context.booley_init_hint(code=True, checkout=project_root)})",
        check_id="git.autocrlf-risk",
        subject=repository.repository.role,
    )
    return True


def _report_repository_line_endings(
    repository: RepositoryLineEndingReport, report: Findings, project_root: Path
) -> None:
    identity = line_ending_repository_display(
        repository.repository.role, repository.repository.root
    )
    init_checkout = runtime_context.booley_dir_init_checkout(
        repository.repository.root, project_root
    )
    init = runtime_context.booley_init_hint(checkout=init_checkout)
    crlf = _line_ending_observation(repository, LineEndingObservationCode.CRLF_MISMATCH)
    if crlf is not None:
        report.fail(
            f"{identity}: {crlf.count} tracked file(s) are checked out with CRLF — the "
            "Sandbox sees every one as modified, which breaks the dirty-tree check, "
            "protected inputs, and worktrees",
            f"{init}   (automatically repairs a clean tree; commit or stash first)",
        )
        return
    if _report_autocrlf_risk(repository, identity, report, project_root):
        return
    if _report_unreadable_line_endings(repository, identity, report):
        return
    stale = _line_ending_observation(repository, LineEndingObservationCode.STALE_INDEX)
    if stale is not None:
        report.fail(
            f"{identity}: tracked files have stale Git index metadata after line-ending repair — status reports modifications although staged and unstaged diffs are empty",
            f"{init}   (refreshes the affected tracked index entries)",
        )
        return
    report.pass_(f"{identity}: working tree is container-safe (no CRLF checkouts, autocrlf off)")


@dataclass(frozen=True, slots=True)
class _WorktreePolicyContext:
    project_root: Path
    inferred_host: bool
    capable: bool
    inside_runtime: bool
    host_version: tuple[int, int, int] | None
    sandbox_version: tuple[int, int, int] | None
    external_image: bool


def is_external_sandbox_image(project_root: Path) -> bool:
    """Return whether *project_root* configures an externally managed Sandbox Image."""
    try:
        return is_externally_managed(resolve_main_checkout_root(project_root))
    except (ImageLifecycleError, OSError):
        return False


def inspect_worktree_portability(request: WorktreePortabilityRequest) -> DiagnosticReport:
    """Inspect repository policy and every live worktree without repair."""
    report = Findings()
    root = request.project.project_root
    repositories = worktree_policy_repositories(root, booley_dir=request.project.booley_dir)
    policies = {repo: read_local_config(repo, WORKTREE_RELATIVE_KEY) for repo in repositories}
    inferred_host = request.inside_runtime and policies[root] == "true"
    external_image = is_external_sandbox_image(root)
    host_ver, sandbox_ver = _inspect_git_versions(
        request, report, inferred_host, external_image=external_image
    )
    minimum = RELATIVE_WORKTREE_MIN_GIT_VERSION
    known_old = any(ver is not None and ver < minimum for ver in (host_ver, sandbox_ver))
    capable = (inferred_host or (host_ver is not None and host_ver >= minimum)) and (
        sandbox_ver is not None and sandbox_ver >= minimum
    )
    ctx = _WorktreePolicyContext(
        root, inferred_host, capable, request.inside_runtime, host_ver, sandbox_ver, external_image
    )
    extensions = _inspect_repository_policies(repositories, report, policies, ctx)
    if any(extensions) and known_old:
        report.fail(
            "relative-worktree repository format is enabled but one Git side is older than 2.48",
            "restore Git 2.48 or newer before using or migrating this Project",
        )
    elif any(extensions) and not capable:
        report.warn(
            "relative-worktree repository format is enabled but one Git side could not be verified",
            "restore access to both Git clients and rerun Doctor before changing worktrees",
            check_id="git.worktree-portability",
            subject=str(root),
        )
    elif not capable:
        report.warn(
            "new worktrees use the container-only absolute-link fallback; "
            "run Git in the Sandbox and do not run host `git worktree prune`",
            check_id="git.worktree-portability",
            subject=str(root),
        )
    _inspect_live_worktrees(request.project, report)
    return report.report()


def _git_version_at(*command: str) -> tuple[int, int, int] | None:
    try:
        result = run_captured_bounded(list(command), timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_git_version(result.stdout) if result.returncode == 0 else None


def _inspect_git_versions(
    request: WorktreePortabilityRequest,
    report: Findings,
    inferred_host: bool = False,
    *,
    external_image: bool = False,
) -> tuple[tuple[int, int, int] | None, tuple[int, int, int] | None]:
    current = _git_version_at("git", "--version")
    if request.inside_runtime:
        _report_git_version("Sandbox Git", current, report, external_image=external_image)
        if inferred_host:
            report.note(
                "host Git capability inferred from checkout worktree.useRelativePaths=true "
                "(host-init policy; host version not rechecked inside the Sandbox)"
            )
        elif runtime_context.in_hand_written_sandbox():
            report.note(
                "host Git capability is unknown in a Sandbox Booley did not create",
                "if a host also opens this checkout, run `booley host doctor` on the host",
            )
        else:
            report.warn(
                "host Git capability is unknown inside the Sandbox",
                "run `booley host doctor` on the host",
                check_id="git.worktree-portability",
                subject="host-git",
            )
        return None, current
    _report_git_version("host Git", current, report)
    sandbox = (
        _git_version_at(
            request.docker_exe,
            "run",
            "--rm",
            # Inspection never pulls: a missing image leaves its Git unverified.
            "--pull=never",
            "--entrypoint=git",
            request.sandbox_image,
            "--version",
        )
        if request.docker_exe
        else None
    )
    _report_git_version("Sandbox Image Git", sandbox, report, external_image=external_image)
    return current, sandbox


def _report_git_version(
    label: str,
    version: tuple[int, int, int] | None,
    report: Findings,
    *,
    external_image: bool = False,
) -> None:
    minimum = RELATIVE_WORKTREE_MIN_GIT_VERSION
    if version is not None and version >= minimum:
        report.pass_(f"{label} {'.'.join(map(str, version))} supports relative worktrees")
        return
    detail = "is older than 2.48" if version is not None else "could not be verified"
    fix = "install or restore Git 2.48 or newer"
    if external_image and label in {"Sandbox Image Git", "Sandbox Git"}:
        fix = (
            "ensure the configured [sandbox].image is present locally and can run "
            "`git --version` (Git 2.48 or newer)"
            if version is None and label == "Sandbox Image Git"
            else "update the configured [sandbox].image to ship Git 2.48 or newer"
        )
    report.warn(
        f"{label} {detail}",
        fix,
        check_id="git.worktree-portability",
        subject=label.lower().replace(" ", "-"),
    )


def _external_image_policy_fix(ctx: _WorktreePolicyContext) -> str:
    if ctx.inside_runtime:
        return (
            "update the configured [sandbox].image to ship Git 2.48 or newer, "
            "then verify with `booley host doctor` on the host"
        )
    if ctx.sandbox_version is not None:
        return (
            "update the configured [sandbox].image to ship Git 2.48 or newer, "
            "then rerun `booley host doctor`"
        )
    return (
        "ensure the configured [sandbox].image is present locally and supports "
        "`git --version` (>= 2.48), then rerun `booley host doctor`"
    )


def _worktree_policy_fix(policy: str | None, ctx: _WorktreePolicyContext) -> str:
    minimum = RELATIVE_WORKTREE_MIN_GIT_VERSION
    init_hint = f"run {runtime_context.booley_init_hint(code=True, checkout=ctx.project_root)}"
    if ctx.capable:
        return init_hint
    sandbox_ok = ctx.sandbox_version is not None and ctx.sandbox_version >= minimum
    if ctx.external_image and not sandbox_ok:
        return _external_image_policy_fix(ctx)
    if policy != "false":
        return init_hint
    if ctx.inside_runtime:
        return (
            "run `booley host doctor` on the host to verify host and Sandbox Image Git (>= 2.48)"
            if sandbox_ok
            else "ensure the Sandbox Image provides Git 2.48 or newer, "
            "then verify with `booley host doctor` on the host"
        )
    if ctx.host_version is None or ctx.host_version < minimum:
        return "install or upgrade host Git to 2.48 or newer, then rerun `booley host doctor`"
    return (
        "update the Sandbox Image to Git 2.48 or newer, then rerun `booley host doctor`"
        if ctx.sandbox_version is not None
        else "ensure Docker and the Sandbox Image can run `git --version` (>= 2.48), "
        "then rerun `booley host doctor`"
    )


def _inspect_repository_policies(
    repositories: tuple[Path, ...],
    report: Findings,
    policies: Mapping[Path, str | None],
    ctx: _WorktreePolicyContext,
) -> tuple[bool, ...]:
    extensions: list[bool] = []
    for repository in repositories:
        policy = policies[repository]
        extension = read_local_config(repository, "extensions.relativeWorktrees") == "true"
        format_version = read_local_config(repository, "core.repositoryFormatVersion")
        extensions.append(extension)
        if policy == "true":
            report.pass_(f"{repository}: {WORKTREE_RELATIVE_KEY}=true")
        else:
            report.warn(
                f"{repository}: {WORKTREE_RELATIVE_KEY} is {policy or 'unset'}"
                + (
                    "; worktrees use the container-only absolute-link fallback; "
                    "run Git in the Sandbox and do not run host `git worktree prune`"
                    if ctx.inferred_host
                    else ""
                ),
                _worktree_policy_fix(policy, ctx),
                check_id="git.worktree-portability",
                subject=str(repository),
            )
        _report_repository_format(repository, format_version, extension, report)
    return tuple(extensions)


def _report_repository_format(
    repository: Path, format_version: str | None, extension: bool, report: Findings
) -> None:
    shown = format_version or "0"
    if extension and (not shown.isdigit() or int(shown) < 1):
        report.fail(
            f"{repository}: extensions.relativeWorktrees requires repository format 1 or newer",
            f"repair the Git repository format at {repository}",
        )
        return
    report.pass_(
        f"{repository}: repository format {shown}; "
        f"extensions.relativeWorktrees={'true' if extension else 'false'}"
    )


def _absolute_git_path(value: str) -> bool:
    return Path(value).is_absolute() or re.match(r"^[A-Za-z]:[\\/]", value) is not None


def _read_worktree_config(administration: Path, key: str) -> str | None:
    path = administration / "config.worktree"
    if not path.is_file():
        return None
    try:
        result = subprocess.run(
            ["git", "config", "--file", str(path), "--get", key],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


def _worktree_metadata_problems(worktree: Path) -> tuple[str, ...]:
    problems: list[str] = []
    try:
        pointer = (worktree / ".git").read_text(encoding="utf-8").strip().removeprefix("gitdir: ")
        if _absolute_git_path(pointer):
            problems.append("absolute .git pointer")
        administration = Path(pointer)
        if not administration.is_absolute():
            administration = worktree / administration
        administration = administration.resolve()
        reverse = (administration / "gitdir").read_text(encoding="utf-8").strip()
        if _absolute_git_path(reverse):
            problems.append("absolute reverse gitdir")
        reverse_path = Path(reverse)
        if not reverse_path.is_absolute():
            reverse_path = administration / reverse_path
        if reverse_path.resolve() != (worktree / ".git").resolve() or not reverse_path.is_file():
            problems.append("unresolvable reverse gitdir")
    except OSError:
        return ("unreadable worktree registration",)
    for key in ("core.worktree", "core.hooksPath"):
        value = _read_worktree_config(administration, key)
        if value and _absolute_git_path(value):
            problems.append(f"absolute {key}")
    return tuple(problems)


def _live_worktree_paths(project: ProjectAudit) -> tuple[Path, ...]:
    # Git's registry is shared by every checkout of the Project repository, so any of
    # them lists its linked worktrees: T3 Code's anywhere on disk and old ones under
    # .booley/worktrees/. A `.git` left inside a Booley Directory is not inspected.
    main = resolve_main_checkout_root(project.project_root)
    try:
        entries = list_worktrees(main)
    except (subprocess.TimeoutExpired, OSError):
        return ()
    return tuple(entry.path for entry in entries[1:] if (entry.path / ".git").is_file())


def _inspect_live_worktrees(project: ProjectAudit, report: Findings) -> None:
    try:
        worktrees = _live_worktree_paths(project)
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip() or f"git exited {exc.returncode}"
        report.warn(
            f"cannot list worktrees: {detail}",
            "fix the Git error and rerun Doctor",
            check_id="git.worktree-portability",
            subject=str(project.project_root),
        )
        return
    for worktree in worktrees:
        problems = _worktree_metadata_problems(worktree)
        if problems:
            report.warn(
                f"{worktree}: non-portable worktree metadata ({', '.join(problems)})",
                "run a supported worktree move/repair with Git 2.48 or newer",
                check_id="git.worktree-portability",
                subject=str(worktree),
            )
        else:
            report.pass_(f"{worktree}: worktree metadata is relative")


def _check_project_setup(
    project_root: Path, booley_dir: Path, report: Findings
) -> ProjectAudit | None:
    """Strictly parse and validate Booley project setup files."""
    report.pass_(f"Booley Directory found: {booley_dir}")

    configs_path = booley_dir_parts.CONFIGS_TOML.under(booley_dir)
    if configs_path.is_file():
        report.warn(
            "configs.toml is ignored: Booley no longer reads it",
            f"delete {configs_path}",
            check_id="config.configs-toml-ignored",
            subject="configs.toml",
        )

    init_checkout = runtime_context.booley_dir_init_checkout(booley_dir, project_root)
    booley_toml = _load_toml(booley_dir_parts.BOOLEY_TOML.under(booley_dir), report, init_checkout)
    if booley_toml is None:
        return None

    valid = _validate_booley_toml(booley_toml, booley_dir, report, init_checkout)
    # Nothing reads the retired keys any more, so they fail without invalidating
    # the rest of the Project (Doctor keeps checking). Audit the Main Booley
    # Directory's file: the one every command's refusal reads, so a linked worktree's
    # Doctor reports what the refusal names.
    main_toml = resolve_toml(BooleyPaths.from_ambient(project_root).common_dir)
    _add_config_audit(project_schema.audit_retired_jobs_keys(main_toml), report)
    _add_config_audit(project_schema.audit_retired_stealth_table(main_toml), report)

    first_target = _first_target(project_root)

    if not valid:
        return None

    if first_target:
        report.pass_(f"first deep-check config: {first_target}")
    return ProjectAudit(
        project_root=project_root,
        booley_dir=booley_dir,
        booley_toml=booley_toml,
        first_target=first_target,
        eda=parse_eda_config(booley_toml.get("eda")),
    )


def _first_target(project_root: Path) -> str:
    try:
        targets = TargetCatalog.build(project_root).list()
        return core_tree_inspection.first_resolvable_target(project_root, targets)
    except Exception:  # noqa: BLE001 — registry may be unavailable; Doctor then has no first target
        return ""


def _load_toml(path: Path, report: Findings, init_checkout: Path | None) -> dict[str, Any] | None:
    if not path.is_file():
        hint = runtime_context.booley_init_hint(checkout=init_checkout)
        report.fail(f"{path.name} missing", hint)
        return None
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        report.fail(f"{path.name} does not parse: {exc}", f"fix {path}")
        return None
    except OSError as exc:
        report.fail(f"{path.name} unreadable: {exc}", f"check permissions on {path}")
        return None
    report.pass_(f"{path.name} parses")
    return data


def _validate_booley_toml(
    data: dict[str, Any], booley_dir: Path, report: Findings, init_checkout: Path | None = None
) -> bool:
    """Validate the project-level booley.toml schema used by doctor."""
    if not _add_config_audit(project_schema.audit_eda_config(data), report):
        return False
    valid = _add_config_audit(project_schema.audit_project_table(data), report)
    init = runtime_context.booley_init_command(init_checkout)
    valid &= _add_config_audit(agent_schema.audit_agent_table(data, init=init), report)
    valid &= _add_config_audit(agent_schema.audit_models_table(data), report)
    valid &= _add_config_audit(project_schema.audit_feedback_table(data), report)
    valid &= _add_config_audit(flow_schema.audit_flow_tables(data, _REQUIRED_FLOW_TABLES), report)
    valid &= _add_config_audit(project_schema.audit_sandbox_table(data), report)
    valid &= _add_config_audit(project_schema.audit_jobs_table(data), report)
    valid &= _add_config_audit(project_schema.audit_retention_table(data), report)
    valid &= _add_config_audit(project_schema.audit_interactive_table(data), report)
    valid &= _add_config_audit(project_schema.audit_ignored_settings(data), report)
    valid &= _add_config_audit(project_schema.audit_known_tables(data), report)
    valid &= _add_config_audit(project_schema.audit_features_table(data), report)
    valid &= _add_config_audit(project_schema.audit_synth_waivers_table(data), report)
    from booley.mcp.registry import discover_mcp_tools

    specialists = {
        endpoint.name
        for endpoint in discover_mcp_tools(
            project_mcp_tools_dir=booley_dir_parts.MCP_TOOLS.under(booley_dir)
        )
        if endpoint.kind == "specialist"
    }
    valid &= _add_config_audit(project_schema.audit_specialist_table(data, specialists), report)
    # Source RTL/TB layout is validated from the .core tags:[tb] partition (see
    # _run_core_checks → sim_target_has_untagged_tb), not a booley.toml
    # [sources.*] table — those fields were retired (ADR 0026 follow-through).

    if not booley_dir.exists():
        report.fail(f"Booley Directory missing: {booley_dir}", runtime_context.booley_init_hint())
        valid = False
    return valid


def _add_config_audit(audit: config_common.ConfigTableAudit, report: Findings) -> bool:
    for finding in audit.findings:
        if finding.severity is config_common.ConfigFindingSeverity.PASS:
            report.pass_(finding.message)
        elif finding.severity is config_common.ConfigFindingSeverity.FAIL:
            report.fail(finding.message, finding.fix)
        else:
            assert finding.check_id is not None
            report.warn(
                finding.message, finding.fix, check_id=finding.check_id, subject=finding.subject
            )
    return audit.is_valid


def _check_agents_md(project: ProjectAudit, report: Findings) -> None:
    """Check the canonical guidance file and that root links point to it.

    The canonical AGENTS.md lives in the Booley Directory; the Project Root
    only carries generated AGENTS.md/CLAUDE.md links to it.
    """
    canon = booley_dir_parts.AGENTS_MD.under(project.booley_dir)
    if not canon.is_file():
        report.note("project guidance file missing; run setup guidance when ready")
        return
    if guidance_links_current(project.project_root, canon):
        report.pass_("project guidance file present; root links current")
    else:
        report.warn(
            "project guidance root links are missing or stale",
            f"run {_guidance_link_command(project.project_root)} to recreate the root AGENTS.md and CLAUDE.md links",
            check_id="guidance.links-unhealthy",
        )
    _check_guidance_runtime_note(canon, report)


def _guidance_link_command(project_root: Path) -> str:
    """The command that creates the root guidance links in this checkout."""
    if linked_worktree_main(project_root) is not None:
        return "`booley worktree prepare`"
    return runtime_context.booley_init_hint()


def _check_guidance_runtime_note(canon: Path, report: Findings) -> None:
    """The guidance must scope its Booley Flow instructions to the Sandbox."""
    try:
        text = canon.read_text(encoding="utf-8", errors="replace").lower()
    except OSError as exc:
        _scope_warning(canon, report, f"could not read {canon}: {exc}")
        return
    if _GUIDANCE_BTOOL_MARKER not in text:
        return  # no Booley Flow instructions to scope
    if any(marker in text for marker in _GUIDANCE_SANDBOX_MARKERS):
        report.pass_("project guidance scopes Booley Flows to the Sandbox")
        return
    _scope_warning(
        canon,
        report,
        "project guidance tells agents to call booley_status and the Booley Flows but never says "
        "they exist only inside the Sandbox — a host-side agent session sees no such "
        "Booley Flows and falls back to raw EDA commands",
        f"add the Sandbox scoping bullet from AGENTS_TEMPLATE.md to {canon}",
    )


def _scope_warning(canon: Path, report: Findings, message: str, fix: str = "") -> None:
    report.warn(message, fix, check_id="guidance.session-runtime-scope", subject=str(canon))


def _in_nested_git_checkout(relative: Path, booley_dir: Path) -> bool:
    """Whether *relative* sits inside a strict descendant of *booley_dir* with a ``.git`` entry."""
    return any(
        (booley_dir / ancestor / ".git").exists()
        for ancestor in (relative.parent, *relative.parent.parents)
        if ancestor != Path()
    )


def _check_booley_dir_cores(booley_dir: Path, report: Findings) -> None:
    """Diagnose leftover and stranded authored cores."""
    cores_root = booley_dir_parts.CORES.under(booley_dir)
    # Unfiltered: Booley reads no core here, so report every one, ``cores/tmp`` included.
    leftover = sorted(cores_root.rglob("*.core"))
    if leftover:
        cores_display = f"{BOOLEY_DIR_NAME}/{booley_dir_parts.CORES.pattern.rstrip('/')}"
        names = ", ".join(p.relative_to(cores_root).as_posix() for p in leftover)
        report.warn(
            f"{len(leftover)} authored core(s) left in {cores_display} by an older "
            f"Stealth setup: {names}",
            "move each core, with the files only it uses, into the RTL repository "
            "(at the repository root its fileset paths, written relative to the Project "
            "Root, stay valid), commit them, then run booley targets to check that "
            "every Target still resolves",
            check_id="stealth.booley-dir-cores",
            subject=cores_display,
        )

    stranded = [
        p
        for p in booley_dir.rglob("*.core")
        if not p.is_relative_to(cores_root)
        and (rel := p.relative_to(booley_dir))
        and not _STATE_TRANSIENT_DIR_NAMES.intersection(rel.parts)
        and not in_linked_worktree(rel)
        and not _in_nested_git_checkout(rel, booley_dir)
    ]
    if stranded:
        names = ", ".join(str(p.relative_to(booley_dir)) for p in sorted(stranded))
        report.fail(
            f"authored .core stranded in the Booley Directory, invisible to Booley and FuseSoC: {names}",
            "move it into the RTL repository, outside .booley/",
        )
    else:
        report.pass_("no authored .core stranded in the Booley Directory")
