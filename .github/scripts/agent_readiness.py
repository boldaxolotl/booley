#!/usr/bin/env python3
"""Read-only, phase-aware readiness checks for Booley source development.

This module intentionally depends only on the Python standard library.  The
launcher can therefore run before Booley or any contributor environment is
installed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, TypeGuard

sys.dont_write_bytecode = True
_SCRIPTS_DIR = Path(__file__).resolve().parent
_CHECKOUT = _SCRIPTS_DIR.parents[1]
for _entry in (str(_SCRIPTS_DIR), str(_CHECKOUT / "src")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from test_profiles import BWAVE_BUILD, native_test_problem

from booley.core.host_probes import ProbeState, probe_docker
from booley.runtime.platform_paths import run_captured_bounded

SCHEMA_VERSION = 1
# The runners whose exact versions the shared tools environment must hold. Only
# names live here; pyproject.toml is the single source of each version, so a
# bump there needs no second edit (see runner_pins).
RUNNER_EXTRAS = {
    "test": (
        "pytest",
        "pytest-asyncio",
        "pytest-xdist",
        "pytest-timeout",
        "pytest-repeat",
        "pytest-cov",
        "coverage",
    ),
    "quality": ("ruff", "pyright"),
}
_EXACT_PIN_RE = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*==\s*([0-9][^\s;,*=]*)\s*")
# A requirement that names extras, e.g. ``booley-rtl[test,quality]``: (name, extras, rest).
_EXTRAS_REQUIREMENT_RE = re.compile(
    r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*\[([^\]]*)\](.*)", re.DOTALL
)
# Names the cache root, so checkouts speaking another receipt schema build under
# another directory and lock and never overwrite or race this one.
RECEIPT_SCHEMA_VERSION = 2
_BRANCH_RE = re.compile(r"^codex/[A-Za-z0-9][A-Za-z0-9._/-]*$")
_STATUS_ORDER = {"ready": 0, "degraded": 1, "escalation-required": 2, "blocked": 3}


class Status(StrEnum):
    """Stable readiness statuses."""

    READY = "ready"
    ESCALATION = "escalation-required"
    DEGRADED = "degraded"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class Command:
    """An exact command, separated from human prose."""

    id: str
    argv: tuple[str, ...]
    cwd: str
    purpose: str
    required_at: str

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "argv": list(self.argv)}


@dataclass(frozen=True)
class Check:
    """One bounded observation and its phase relevance."""

    id: str
    status: Status
    required: bool
    summary: str
    commands: tuple[Command, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status.value,
            "required": self.required,
            "summary": self.summary[:240],
            "commands": [command.as_dict() for command in self.commands],
        }


@dataclass(frozen=True)
class Repository:
    """Safe repository identity exposed in readiness output."""

    root: str
    branch: str | None
    worktree_kind: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Result:
    """Versioned readiness result shared by human and JSON renderers."""

    phase: str
    status: Status
    repository: Repository
    checks: tuple[Check, ...]
    commands: tuple[Command, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "phase": self.phase,
            "status": self.status.value,
            "repository": self.repository.as_dict(),
            "checks": [check.as_dict() for check in self.checks],
            "commands": [command.as_dict() for command in self.commands],
        }


@dataclass(frozen=True)
class TopologyFacts:
    """Pure inputs for the ordered develop topology classifier."""

    linked: bool
    branch: str | None
    head: str | None
    main: str | None
    merge_base: str | None
    unique_commits: int | None
    dirty: bool


def classify_topology(facts: TopologyFacts) -> tuple[Status, str]:
    """Classify a checkout using the plan's total, ordered rules."""
    if not facts.linked or facts.branch in {None, "main"}:
        return Status.BLOCKED, "develop requires a linked worktree on a named branch"
    if facts.head is None or facts.main is None or facts.merge_base is None:
        return Status.BLOCKED, "Git topology is incomplete: main or its merge base is missing"
    if facts.head == facts.main:
        if facts.dirty:
            return Status.DEGRADED, "linked branch equals main but has dirty files"
        return Status.READY, "fresh linked branch candidate"
    if facts.unique_commits is not None and facts.unique_commits > 0:
        return Status.READY, "branch contains commits unique from the merge base"
    return Status.DEGRADED, "branch has no unique commits while local main is ahead"


def aggregate_status(checks: Sequence[Check]) -> Status:
    """Return the worst status among required checks and explicit warnings."""
    if not checks:
        return Status.READY
    return max((check.status for check in checks), key=lambda status: _STATUS_ORDER[status.value])


def exit_code(status: Status) -> int:
    """Map an aggregate status to the stable process contract."""
    return 1 if status is Status.BLOCKED else 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run one phase and render exactly one result."""
    args = _parse_args(argv)
    try:
        result = run_phase(args)
    except ReadinessUsageError as error:
        check = Check("repository.source-marker", Status.BLOCKED, True, str(error)[:240])
        result = Result(
            args.phase,
            Status.BLOCKED,
            Repository(str(Path.cwd().resolve()), None, "unknown"),
            (check,),
            (),
        )
    if args.json:
        print(json.dumps(result.as_dict(), sort_keys=True, separators=(",", ":")))
    else:
        print(render_human(result))
    return exit_code(result.status)


class ReadinessUsageError(ValueError):
    """A valid CLI invocation that cannot be evaluated safely."""


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", choices=("prepare", "develop"), default="develop")
    parser.add_argument("--branch")
    parser.add_argument("--worktree-path", type=Path)
    parser.add_argument("--require", choices=("docker",))
    parser.add_argument("--test-profile", choices=("python", "full"))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.phase == "prepare" and not args.branch:
        parser.error("--branch is required for --phase prepare")
    if args.phase != "prepare" and (args.branch or args.worktree_path):
        parser.error("--branch and --worktree-path are only valid for --phase prepare")
    if args.test_profile and args.phase != "develop":
        parser.error("--test-profile is only valid for --phase develop")
    if args.require and args.phase != "develop":
        parser.error("--require docker is only valid for --phase develop")
    if args.branch and not _valid_branch(args.branch):
        parser.error("--branch must be a new local codex/<task-slug> branch")
    return args


def run_phase(args: argparse.Namespace) -> Result:
    """Dispatch after CLI combinations have been validated."""
    root = find_source_checkout(Path.cwd())
    if args.phase == "prepare":
        return _prepare(root, args.branch, args.worktree_path)
    return _develop(
        root, require_docker=args.require == "docker", test_profile=args.test_profile or "python"
    )


def find_source_checkout(start: Path) -> Path:
    """Find the nearest checkout whose marker explicitly identifies Booley."""
    for candidate in (start.resolve(), *start.resolve().parents):
        config = candidate / "pyproject.toml"
        if not config.is_file():
            continue
        try:
            data = tomllib.loads(config.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as error:
            raise ReadinessUsageError(f"cannot read pyproject.toml: {error}") from error
        if data.get("tool", {}).get("booley", {}).get("source_checkout") is True:
            return candidate
    raise ReadinessUsageError("current directory is not inside a Booley source checkout")


def _prepare(root: Path, branch: str, requested_path: Path | None) -> Result:
    checks: list[Check] = []
    git = shutil.which("git")
    checks.append(_presence_check("git.executable", git is not None, "Git executable found"))
    identity = _git(root, ("rev-parse", "--show-toplevel")) if git else None
    checks.append(_git_identity_check(root, identity))
    checks.append(
        Check("repository.source-marker", Status.READY, True, "source checkout marker is enabled")
    )
    main_ref = _git(root, ("show-ref", "--verify", "refs/heads/main")) if git else None
    checks.append(_presence_check("git.main", _successful(main_ref), "local main branch exists"))
    branch_ref = _git(root, ("show-ref", "--verify", f"refs/heads/{branch}")) if git else None
    checks.append(
        _presence_check(
            "git.branch-absent", not _successful(branch_ref), "requested branch is absent"
        )
    )
    checks.append(_tracking_advisory(root))
    worktree = _worktree_path(root, branch, requested_path)
    path_ok = worktree is not None and not worktree.exists()
    checks.append(_presence_check("worktree.path", path_ok, "worktree path is safe and absent"))
    command = _worktree_command(
        root,
        branch,
        worktree if _successful(main_ref) and not _successful(branch_ref) and path_ok else None,
    )
    policy = os.environ.get("BOOLEY_AGENT_GIT_WRITE_POLICY", "unknown")
    if policy not in {"unknown", "allowed", "escalation-required"}:
        raise ReadinessUsageError("BOOLEY_AGENT_GIT_WRITE_POLICY has an invalid value")
    policy_status = Status.ESCALATION if policy == "escalation-required" else Status.READY
    policy_summary = (
        "Git write approval is required before running the worktree command"
        if policy == "escalation-required"
        else "Git write not probed; approval may be required"
    )
    checks.append(
        Check(
            "git.write-policy",
            policy_status,
            False,
            policy_summary,
            commands=(command,) if command else (),
        )
    )
    checks.append(_current_checkout_advisory(root))
    commands = (command,) if command else ()
    return _result("prepare", root, checks, commands)


def _develop(root: Path, *, require_docker: bool, test_profile: str = "python") -> Result:
    checks: list[Check] = []
    linked = _is_linked_worktree(root)
    branch = _git_text(root, ("symbolic-ref", "--short", "-q", "HEAD"))
    head = _git_text(root, ("rev-parse", "HEAD"))
    main = _git_text(root, ("rev-parse", "refs/heads/main"))
    merge_base = _git_text(root, ("merge-base", "HEAD", "refs/heads/main"))
    unique_commits = _git_count(root, ("rev-list", "--count", "refs/heads/main..HEAD"))
    dirty = _git_text(root, ("status", "--porcelain")) is not None
    topology_status, topology_summary = classify_topology(
        TopologyFacts(linked, branch, head, main, merge_base, unique_commits, dirty)
    )
    checks.append(Check("git.topology", topology_status, True, topology_summary))
    checks.append(
        _presence_check("repository.source-marker", True, "source checkout marker is enabled")
    )
    environment, env_commands, shared_python = _environment_check(root)
    checks.append(environment)
    docker_check = _docker_check(require_docker)
    checks.append(docker_check)
    commands = list(env_commands)
    native_ready = True
    if test_profile == "full":
        native_check = _native_test_check(root)
        checks.append(native_check)
        native_ready = native_check.status is Status.READY
        commands.extend(native_check.commands)
    commands.extend(_verification_commands(shared_python, root, test_profile, native_ready))
    return _result("develop", root, checks, tuple(commands), branch=branch)


def _result(
    phase: str,
    root: Path,
    checks: Sequence[Check],
    commands: Sequence[Command],
    *,
    branch: str | None = None,
) -> Result:
    kind = "linked" if _is_linked_worktree(root) else "primary"
    actual_branch = (
        branch
        if branch is not None
        else _git_text(root, ("symbolic-ref", "--short", "-q", "HEAD"))
    )
    return Result(
        phase,
        aggregate_status(checks),
        Repository(str(root), actual_branch, kind),
        tuple(checks),
        tuple(commands),
    )


def render_human(result: Result) -> str:
    """Render the same result model without leaking subprocess diagnostics."""
    lines = [
        f"Agent Readiness: {result.status.value} ({result.phase})",
        f"Repository: {result.repository.root}",
    ]
    if result.repository.branch:
        lines.append(f"Branch: {result.repository.branch} ({result.repository.worktree_kind})")
    for check in result.checks:
        marker = "OK" if check.status is Status.READY else check.status.value.upper()
        lines.append(f"{marker}: {check.id} — {check.summary}")
    for command in result.commands:
        lines.append(
            f"Run [{command.required_at}] {command.id}: {_argv(command.argv)} (cwd {command.cwd})"
        )
    if result.status is Status.ESCALATION:
        lines.append(
            "Resolve the reported approval requirement before acting; exit zero is not permission to proceed."
        )
    return "\n".join(lines)


def _argv(argv: Sequence[str]) -> str:
    import shlex

    return shlex.join(list(argv))


def _presence_check(identifier: str, present: bool, success: str) -> Check:
    return Check(
        identifier,
        Status.READY if present else Status.BLOCKED,
        True,
        success if present else f"{identifier} is unavailable",
    )


def _valid_branch(branch: str) -> bool:
    """Gate on the codex/ prefix pattern; Git itself owns every other ref rule."""
    if not _BRANCH_RE.fullmatch(branch):
        return False
    return _successful(_run_process(("git", "check-ref-format", "--branch", branch), Path.cwd()))


def _git_identity_check(root: Path, result: subprocess.CompletedProcess[str] | None) -> Check:
    good = _successful(result) and Path((result.stdout or "").strip()).resolve() == root.resolve()
    return Check(
        "git.repository-identity",
        Status.READY if good else Status.BLOCKED,
        True,
        "repository identity is readable" if good else "Git repository identity is unavailable",
    )


def _current_checkout_advisory(root: Path) -> Check:
    branch = _git_text(root, ("symbolic-ref", "--short", "-q", "HEAD"))
    dirty = _git_text(root, ("status", "--porcelain")) is not None
    detail = (
        "current checkout is clean"
        if not dirty
        else "current checkout has dirty files; this does not block prepare"
    )
    if branch is None:
        detail = "current checkout is detached; this does not block prepare"
    return Check(
        "git.current-checkout",
        Status.DEGRADED if dirty or branch is None else Status.READY,
        False,
        detail,
    )


def _tracking_advisory(root: Path) -> Check:
    """Report existing local-main tracking drift without fetching."""
    upstream = _git_text(root, ("rev-parse", "--abbrev-ref", "refs/heads/main@{upstream}"))
    if upstream is None:
        return Check(
            "git.main-tracking", Status.READY, False, "no local main tracking ref observed"
        )
    local = _git_text(root, ("rev-parse", "refs/heads/main"))
    tracked = _git_text(root, ("rev-parse", upstream))
    if local is not None and local == tracked:
        return Check(
            "git.main-tracking",
            Status.READY,
            False,
            "local main matches its existing tracking ref",
        )
    return Check(
        "git.main-tracking",
        Status.DEGRADED,
        False,
        "local main differs from its existing tracking ref; no fetch was performed",
    )


def _worktree_path(root: Path, branch: str, requested: Path | None) -> Path | None:
    slug = branch.removeprefix("codex/").replace("/", "-")
    candidate = (requested or root / ".worktrees" / slug).expanduser().resolve()
    worktrees = (root / ".worktrees").resolve()
    if requested is None and not _within(candidate, worktrees):
        return None
    if requested is not None and _within(candidate, root) and not _within(candidate, worktrees):
        return None
    return candidate


def _worktree_command(root: Path, branch: str, path: Path | None) -> Command | None:
    if path is None:
        return None
    return Command(
        "git.worktree-create",
        ("git", "worktree", "add", "-b", branch, str(path), "main"),
        str(root),
        "create-worktree",
        "before-edit",
    )


def _is_linked_worktree(root: Path) -> bool:
    entry = root / ".git"
    if not entry.is_file():
        return False
    try:
        return entry.read_text(encoding="utf-8", errors="replace").startswith("gitdir:")
    except OSError:
        return False


def _environment_check(root: Path) -> tuple[Check, tuple[Command, ...], Path]:
    fingerprint = dependency_fingerprint(root)
    env_root = agent_tools_root() / fingerprint
    shared_python = venv_python(env_root)
    try:
        pins = runner_pins(root)
    except ReadinessUsageError as error:
        return (
            Check("python.shared-environment", Status.BLOCKED, True, str(error)[:240]),
            (),
            shared_python,
        )
    valid, reason = validate_environment(env_root, fingerprint, shared_python, pins)
    if valid:
        return Check("python.shared-environment", Status.READY, True, reason), (), shared_python
    bootstrap = Command(
        "python.bootstrap-agent-tools",
        (
            sys.executable,
            "-B",
            str(root / ".github/scripts/bootstrap_agent_tools.py"),
            "--environment",
            str(env_root),
            "--fingerprint",
            fingerprint,
        ),
        str(root),
        "bootstrap-tools",
        "remediation",
    )
    rerun = Command(
        "readiness.rerun-develop",
        (
            sys.executable,
            "-B",
            str(root / ".github/scripts/agent_readiness.py"),
            "--phase",
            "develop",
        ),
        str(root),
        "readiness",
        "after-remediation",
    )
    return (
        Check(
            "python.shared-environment", Status.BLOCKED, True, reason, commands=(bootstrap, rerun)
        ),
        (bootstrap, rerun),
        shared_python,
    )


def dependency_fingerprint(root: Path) -> str:
    """Hash repository identity, interpreter/platform facts, and declarations."""
    data = _project_dependencies(root)
    identity = _git_text(root, ("rev-parse", "--git-common-dir")) or str(root)
    identity_path = Path(identity)
    if not identity_path.is_absolute():
        identity_path = root / identity_path
    payload = {
        "identity": str(identity_path.resolve()),
        "python": [platform.python_implementation(), *map(str, sys.version_info[:2])],
        "platform": [sys.platform, platform.machine()],
        "dependencies": data,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()[:32]


def _project_dependencies(root: Path) -> dict[str, tuple[str, ...]]:
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    selected = {
        "dependencies": tuple(project.get("dependencies", ())),
        "test": _extra_requirements(project, "test"),
        "quality": _extra_requirements(project, "quality"),
    }
    return selected


def _normalized_name(name: str) -> str:
    """PEP 503 name normalization (stdlib only; this module cannot import packaging)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _extra_requirements(
    project: dict[str, Any], extra: str, seen: frozenset[str] = frozenset()
) -> tuple[str, ...]:
    """Return an extra's requirements with self-references replaced by what they name.

    ``test`` may list ``<project>[hdl-parser]`` so each pin is written once. Handed to
    pip as written, that would install the published package, so the referenced
    extras' requirements take its place, in declaration order and without repeats.
    A cycle contributes nothing the second time round; an unknown extra is a usage error.
    """
    own_name = _normalized_name(project["name"])
    extras: dict[str, list[str]] = project.get("optional-dependencies", {})
    expanded: list[str] = []
    chain = seen | {extra}
    for requirement in extras.get(extra, ()):
        parsed = _EXTRAS_REQUIREMENT_RE.fullmatch(requirement)
        if parsed is None or _normalized_name(parsed[1]) != own_name:
            expanded.append(requirement)
            continue
        if parsed[3].strip():
            raise ReadinessUsageError(
                f"the {extra} extra of pyproject.toml has a self-reference {requirement!r} "
                "with a version or marker; use the bare `<project>[extras]` form"
            )
        for name in (_normalized_name(item.strip()) for item in parsed[2].split(",")):
            if name not in extras:
                raise ReadinessUsageError(
                    f"the {extra} extra of pyproject.toml references unknown extra {name!r}"
                )
            if name not in chain:
                expanded.extend(_extra_requirements(project, name, chain))
    return tuple(dict.fromkeys(expanded))


def runner_pins(root: Path) -> dict[str, str]:
    """Return the exact runner versions pyproject.toml declares, keyed by lowercase name.

    Raises ReadinessUsageError naming the extra and package when a runner has
    no ``==`` pin, because a floor cannot identify the installed version.
    """
    declared = _project_dependencies(root)
    pins: dict[str, str] = {}
    for extra, names in RUNNER_EXTRAS.items():
        exact: dict[str, str] = {}
        for requirement in declared[extra]:
            match = _EXACT_PIN_RE.fullmatch(requirement)
            if match:
                exact[match[1].lower().replace("_", "-")] = match[2]
        for name in names:
            if name not in exact:
                raise ReadinessUsageError(
                    f"{name} in the {extra} extra of pyproject.toml needs an exact == pin"
                )
            pins[name] = exact[name]
    return pins


def dependency_argv(root: Path) -> tuple[str, ...]:
    """Return a bounded, platform-neutral pip install argument list."""
    values = _project_dependencies(root)
    flat = tuple(item for group in values.values() for item in group)
    argv = ("install", "--disable-pip-version-check", "--no-input", *flat)
    return argv


def agent_tools_root() -> Path:
    directory = f"agent-tools-v{RECEIPT_SCHEMA_VERSION}"
    if sys.platform == "win32":
        return (
            Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
            / "Booley"
            / directory
        )
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "booley" / directory


def venv_python(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def __getattr__(name: str) -> dict[str, str]:
    """Serve ``PINNED_RUNNERS`` derived from pyproject.toml for external gate probes.

    The issue-pipeline gate executor reads ``module.PINNED_RUNNERS`` and calls
    ``validate_environment`` without pins; deriving both keeps it working with
    no hand-copied versions.
    """
    if name == "PINNED_RUNNERS":
        return runner_pins(Path(__file__).resolve().parents[2])
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def validate_environment(
    root: Path, fingerprint: str, python: Path, pins: dict[str, str] | None = None
) -> tuple[bool, str]:
    """Trust a published receipt; shared by readiness and the bootstrap, it runs no subprocess.

    The bootstrap writes the receipt last, after pip check and the runner-pin
    check, so its schema, fingerprint, interpreter, and pins are the proof.
    """
    try:
        receipt = json.loads((root / "receipt.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False, "shared tools environment is missing or has no valid receipt"
    if (
        not isinstance(receipt, dict)
        or receipt.get("schema_version") != RECEIPT_SCHEMA_VERSION
        or receipt.get("fingerprint") != fingerprint
        or not python.is_file()
    ):
        return False, "shared tools environment receipt or interpreter is stale"
    installed = receipt.get("installed")
    if pins is None:
        pins = runner_pins(Path(__file__).resolve().parents[2])
    if not isinstance(installed, dict) or any(
        installed.get(name) != version for name, version in pins.items()
    ):
        return False, "shared tools environment has mismatched Ruff/Pyright/Pytest runner pins"
    return True, "shared tools environment matches the repository fingerprint"


def _docker_check(required: bool) -> Check:
    observation = probe_docker(
        which=shutil.which, run=run_captured_bounded, probe_daemon=required, cwd=Path.cwd()
    )
    if observation.state is ProbeState.MISSING:
        return Check(
            "docker.executable",
            Status.BLOCKED if required else Status.DEGRADED,
            required,
            "Docker is unavailable"
            if required
            else "Docker not found; optional for ordinary development",
        )
    if not required:
        return Check(
            "docker.executable",
            Status.READY,
            False,
            "Docker executable discovered; daemon not contacted",
        )
    if observation.state is ProbeState.HEALTHY:
        return Check(
            "docker.daemon", Status.READY, True, "Docker daemon responds to the bounded probe"
        )
    status = Status.ESCALATION if observation.state is ProbeState.PERMISSION else Status.BLOCKED
    summary = (
        "Docker daemon access requires approval"
        if status is Status.ESCALATION
        else "Docker daemon did not respond successfully"
    )
    return Check("docker.daemon", status, True, summary)


def _native_test_check(root: Path) -> Check:
    problem = native_test_problem(root)
    if problem and shutil.which("cargo") is None:
        return Check(
            "native.bwave",
            Status.BLOCKED,
            True,
            f"{problem}; install Rust/Cargo before building native tests",
        )
    build = Command(
        "native.bwave-build", BWAVE_BUILD, str(root), "build-native-tests", "before-full-test"
    )
    return Check(
        "native.bwave",
        Status.BLOCKED if problem else Status.READY,
        True,
        problem or "native B-Wave debug binary responds to the version probe",
        commands=(build,) if problem else (),
    )


def _source_check_commands(python: Path, root: Path) -> tuple[Command, ...]:
    return (
        # The same launcher is CI's required "Check Markdown line length" step in docs-check.
        Command(
            "markdown.line-length",
            (str(python), "-B", str(root / ".github/scripts/markdown_line_length.py")),
            str(root),
            "lint",
            "before-commit",
        ),
        # CI's lint-job function length step, against the newest merge base.
        Command(
            "function-length.check",
            (str(python), "-B", str(root / ".github/scripts/check_function_length.py")),
            str(root),
            "lint",
            "before-commit",
        ),
        # CI's test-ratio patch-count gate (coding principle 14), on committed HEAD.
        Command(
            "patch-count.check",
            (
                str(python),
                "-B",
                str(root / ".github/scripts/ci_patch_count.py"),
                "--repo",
                str(root),
            ),
            str(root),
            "lint",
            "handoff",
        ),
    )


def _test_verification_commands(
    common: tuple[str, ...], python: Path, root: Path, test_profile: str
) -> tuple[Command, ...]:
    return (
        Command(
            "architecture.dependency-contract",
            (*common, "pytest", "tests/architecture/test_source_dependency_contract.py", "-q"),
            str(root),
            "test",
            "handoff",
        ),
        Command(
            "pytest.broad",
            (
                *common,
                "pytest",
                "tests/",
                "--test-profile",
                test_profile,
                *_broad_pytest_options(root),
                # Same measurement as CI's coverage shards; the global ratchet
                # stays in CI, so the run itself never fails on a percentage.
                "--cov=booley",
                f"--cov-report=xml:{coverage_xml_path(root)}",
                "--cov-fail-under=0",
            ),
            str(root),
            "test",
            "optional-broad-verification",
        ),
        # CI's "Enforce 90% changed-line coverage" step, run on the report the
        # broad command above wrote for this same tree.
        Command(
            "coverage.changed-lines",
            (
                str(python),
                "-B",
                str(root / ".github/scripts/changed_line_coverage.py"),
                "--coverage-xml",
                str(coverage_xml_path(root)),
            ),
            str(root),
            "coverage",
            "handoff",
        ),
    )


def _verification_commands(
    python: Path, root: Path, test_profile: str = "python", native_ready: bool = True
) -> tuple[Command, ...]:
    common = (str(python), "-m")
    lint = (
        Command(
            "ruff.ci-check", (*common, "ruff", "check", "."), str(root), "lint", "before-commit"
        ),
        Command(
            "ruff.ci-format",
            (*common, "ruff", "format", "--check", "."),
            str(root),
            "format",
            "handoff",
        ),
        # CI's "Pyright strict boundary checks" step runs bare `pyright`, which
        # reads [tool.pyright] from this checkout's pyproject.toml. --pythonpath
        # pins third-party import resolution to the shared environment instead
        # of whatever `python` is first on PATH.
        Command(
            "pyright.ci-check",
            (*common, "pyright", "--pythonpath", str(python)),
            str(root),
            "typecheck",
            "handoff",
        ),
        *_source_check_commands(python, root),
    )
    if not native_ready:
        return lint
    return (*lint, *_test_verification_commands(common, python, root, test_profile))


# Local full-suite trials on a 24-CPU host: serial 18m25s, four workers 5m55s,
# eight workers 4m15s. CI keeps its own four-worker setting for its smaller
# runners; this cap only bounds local hosts with more CPUs.
_BROAD_PYTEST_MAX_WORKERS = 8


def _broad_pytest_options(root: Path) -> tuple[str, ...]:
    """Return the xdist and temp-root options for the local full suite.

    ``-n auto`` sizes the pool to the CPUs this process may use, capped at
    ``_BROAD_PYTEST_MAX_WORKERS``; ``PYTEST_XDIST_AUTO_NUM_WORKERS`` lowers it
    on a constrained host and omitting the xdist options runs serially. POSIX
    runs pin ``--basetemp`` to a disk-backed per-checkout cache directory
    because ``/tmp`` is often a small tmpfs that parallel ``tmp_path`` trees
    can fill. Windows keeps pytest's default, which ``tests/conftest.py``
    already keeps on the checkout's drive for FuseSoC.
    """
    options = ("-n", "auto", f"--maxprocesses={_BROAD_PYTEST_MAX_WORKERS}", "--dist=loadscope")
    if sys.platform == "win32":
        return options
    return (*options, f"--basetemp={pytest_basetemp(root)}")


def pytest_basetemp(root: Path) -> Path:
    """Return the per-checkout pytest temp root inside the shared tools cache.

    Keying by the resolved checkout path keeps concurrent worktrees apart:
    pytest deletes ``--basetemp`` at the start of every run. It sits directly
    in the tools root because pytest does not create missing parents and this
    read-only check must not create them; the shared environment's install
    already did. The test session records the owning checkout beside it and
    prunes folders of removed checkouts (``.github/scripts/pytest_basetemp.py``).
    """
    checkout_key = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16]
    return agent_tools_root() / f"pytest-basetemp-{checkout_key}"


def coverage_xml_path(root: Path) -> Path:
    """Return the per-checkout Cobertura report path inside the shared tools cache.

    The checkout's absolute path is mirrored below the cache rather than
    hashed: the issue pipeline compares commands across worktrees after
    replacing each worktree's path, which a mirrored path takes part in.
    """
    resolved = root.resolve()
    relative = resolved.relative_to(resolved.anchor)
    return agent_tools_root() / "changed-line-coverage" / relative / "coverage.xml"


def _within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _git(root: Path, args: Sequence[str]) -> subprocess.CompletedProcess[str] | None:
    return _run_process(("git", *args), root, timeout=5, git=True)


def _git_text(root: Path, args: Sequence[str]) -> str | None:
    result = _git(root, args)
    if not _successful(result):
        return None
    value = (result.stdout or "").strip()
    return value or None


def _git_count(root: Path, args: Sequence[str]) -> int | None:
    value = _git_text(root, args)
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def _run_process(
    args: Sequence[str], cwd: Path, *, timeout: float = 5, git: bool = False
) -> subprocess.CompletedProcess[str] | None:
    env = os.environ.copy()
    if git:
        env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        return subprocess.run(
            tuple(args),
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _successful(
    result: subprocess.CompletedProcess[str] | None,
) -> TypeGuard[subprocess.CompletedProcess[str]]:
    return result is not None and result.returncode == 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    raise SystemExit(main())
