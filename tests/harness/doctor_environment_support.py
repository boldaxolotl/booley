"""A healthy issued Sandbox for a whole Doctor run on a Project that has no Git repository.

Git is answered by ``GitCommandFake`` rules; every command no rule matches is answered here.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest

from booley import __version__
from booley.audit import resource_policy
from booley.audit.diagnostic_results import DiagnosticReport, Findings
from booley.config.agent import SANDBOX_IMAGE
from booley.core import doctor_selftest
from booley.core.resources import package_data_dir
from booley.harness import developer_probe, doctor, egress_probes, web_isolation
from booley.harness import image_lifecycle as harness_lifecycle
from booley.runtime import incontainer_git_identity, runtime_context, sandbox_spec
from booley.runtime.images import image_identity, image_inspection
from booley.runtime.images import image_lifecycle as lifecycle
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.session import incontainer_setup, inspection, session_issuance
from tests.diagnostic_helpers import _issued_runtime_state
from tests.docker_cli_guard import (
    route_bounded_captures_through_subprocess_run,
    route_docker_helper_through_subprocess_run,
)
from tests.docker_host_support import fake_docker_host
from tests.git_command_fake import GitCommandFake
from tests.harness.network_fake import NetworkFake
from tests.sandbox_venue_fake import place


def t3_pin() -> str:
    """Return the T3 Code version the packaged agent CLI manifest pins."""
    manifest = package_data_dir() / "docker" / "agent-clis-package.json"
    return json.loads(manifest.read_text(encoding="utf-8"))["t3code"]["version"]


# T3 Code's preview browser version record, then the Sandbox Image browser's.
BROWSER_RECORDS = [
    "cat",
    "/opt/t3code/preview-browser-version",
    "/opt/chrome-headless-shell/VERSION",
]


def patch_doctor_environment(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    booley_dir: Path,
    *,
    runtime_booley_version: str = __version__,
    image_exists: bool = True,
    bakes_mismatch_detail: str | None = None,
    bakes_unknown: bool = False,
    rebuilt_memory: str = "",
    in_sandbox: bool = True,
    real_worktrees: bool = False,
) -> list[list[str]]:
    """Answer a whole Doctor run's host and Sandbox as healthy; return every command it ran.

    With ``in_sandbox=False`` the caller places the run (``place_on_host``) and the Sandbox's
    own answers are left out; with ``real_worktrees`` `git worktree list` runs for real in a
    Git repository at *root*.
    """
    route_bounded_captures_through_subprocess_run(monkeypatch)
    # Modules that import this helper lack test_doctor's autouse routing; without
    # it Doctor's container checks start real `docker run`s that can each wait 30 s.
    route_docker_helper_through_subprocess_run(monkeypatch)
    fake_docker_host(monkeypatch)
    # Never probe this machine's own T3 Code port.
    monkeypatch.setattr(incontainer_setup, "t3_state", lambda: "off")
    monkeypatch.setenv("BOOLEY_DIR", str(booley_dir))
    # Doctor runs only in the Sandbox; place every run in a healthy issued one,
    # whatever machine the suite itself runs on.
    if in_sandbox:
        _place_in_issued_sandbox(monkeypatch, root, booley_dir)
    monkeypatch.setattr(doctor.idk, "image_exists", lambda *_a, **_kw: image_exists)
    monkeypatch.setattr(doctor.idk, "image_id", lambda image: image)
    # A whole run cannot supply a host Sandbox Image graph; the provenance tests override the CHECK.
    answer_image_check(monkeypatch, lifecycle.Status.CURRENT)
    # The rebuild of the spec `booley init` would issue has its own tests; here the
    # seeded issued spec stands in for it, with *rebuilt_memory* to make it drift.
    from booley.harness import host_doctor

    def rebuild(project_root: Path) -> sandbox_spec.SandboxSpec:
        issued_spec = session_issuance.load_issued_record(project_root).spec
        spec = sandbox_spec.comparable(issued_spec)
        return replace(spec, memory=rebuilt_memory) if rebuilt_memory else spec

    monkeypatch.setattr(
        host_doctor,
        "expected_sandbox_spec",
        lambda project_root: lambda _image: rebuild(project_root),
    )

    # Orchestration tests substitute the public issuance interface. Runtime
    # owner tests separately exercise real authority and live-state policy.
    issuance, _spec, _labels, _state = _issued_runtime_state(root)
    issuance = replace(issuance, image=SANDBOX_IMAGE)
    issued = session_issuance.IssuedSandboxSpec(
        sandbox_spec.SandboxSpec(image=issuance.image), issuance
    )
    monkeypatch.setattr(session_issuance, "validate_issued", lambda _root, **_kw: issued)
    monkeypatch.setattr(session_issuance, "requested_license", lambda _root: None)
    comparison = (
        image_identity.Comparison(image_identity.Status.MATCH)
        if bakes_mismatch_detail is None
        else image_identity.Comparison(image_identity.Status.MISMATCH, bakes_mismatch_detail)
    )
    if bakes_unknown:
        comparison = image_identity.Comparison(image_identity.Status.UNKNOWN)
    monkeypatch.setattr(
        image_inspection, "compare_issued_build", lambda *_args, **_kwargs: comparison
    )
    fake = GitCommandFake.install(monkeypatch)
    fake.others = lambda cmd, **kw: _other_command(
        cmd, runtime_booley_version, kw.get("env") or {}
    )
    _answer_git(fake, root, _issued_git_identity(booley_dir), real_worktrees)
    return fake.commands


def _answer_git(
    fake: GitCommandFake,
    root: Path,
    identity: incontainer_git_identity.GitIdentity | None,
    real_worktrees: bool,
) -> None:
    """Answer Git as a repository at *root* that tracks nothing; rules match in order.

    Git's identity is *identity*, set in command scope as an issued Sandbox sets it.
    """
    answer = partial(fake.answer, returncode=0, stderr=b"")
    top, git_dir = f"{root}\n".encode(), os.fsencode(root / ".git")
    for key, value in ({} if identity is None else _identity_config(identity)).items():
        answer("-C", "--get", key, stdout=f"command\0command line:\0{value}\0".encode())
    answer("-C", "--show-toplevel", stdout=top)
    answer("-C", "config", "core.autocrlf", stdout=b"false\n")
    answer("-C", "ls-files", "--eol")
    answer("-C", "status")
    # Healthy default: the worktree prune guard is set.
    answer("config", "gc.worktreePruneExpire", stdout=b"never\n")
    answer("config", "worktree.useRelativePaths", stdout=b"true\n")
    answer("config", "extensions.relativeWorktrees", returncode=1)
    if real_worktrees:
        fake.rewrite("-C", "worktree", "list", edit=lambda result, _kw: result)
        fake.rewrite("ls-files", "--cached", edit=lambda result, _kw: result)
    answer("-C", stdout=b"ok\n")  # every other `git -C` command, as the default answers
    answer("rev-parse", "--is-inside-work-tree", stdout=b"true\n")
    answer("rev-parse", "--show-toplevel", stdout=top)
    answer("rev-parse", "--git-dir", stdout=git_dir)
    answer("rev-parse", "--git-common-dir", stdout=git_dir)
    answer("status", "--porcelain")
    answer("--version", stdout=b"git version 2.53.0\n")
    answer("ls-files")
    answer("check-ignore", returncode=1)


def _other_command(cmd, runtime_booley_version: str, env):  # noqa: PLR0911 - command table
    """Answer what no Git rule did: Docker, the Sandbox's probes, or "ok"."""
    kind = env.get(doctor_selftest.INTERNAL_KIND_ENV)
    if kind is not None and kind == doctor_selftest.LINT_FIXTURE_KIND:
        # A healthy linter rejects Doctor's known-bad fixture.
        return subprocess.CompletedProcess(cmd, 1, stdout="RESULT: FAIL\n", stderr="")
    if cmd[:3] == [sys.executable, "-c", "import booley.runtime"]:
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
    if cmd[1] == "ps":
        # Live Sandbox inventory must see an empty container list.
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
    if cmd[1:3] == ["run", "--rm"] and "--entrypoint=git" in cmd and cmd[-1:] == ["--version"]:
        return subprocess.CompletedProcess(cmd, 0, stdout="git version 2.53.0\n", stderr="")
    if cmd[-2:] == ["t3", "--version"]:
        # The Sandbox Image the fake stands for is built from the packaged manifest.
        return subprocess.CompletedProcess(cmd, 0, stdout=f"t3 v{t3_pin()}\n", stderr="")
    if cmd[-3:] == BROWSER_RECORDS:
        return subprocess.CompletedProcess(cmd, 0, stdout="1.2.3.4\n1.2.3.4\n", stderr="")
    if cmd[1:3] == ["image", "ls"]:
        # Strict image listings reject stray output.
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
    if cmd[1:3] == ["image", "inspect"] and "{{json .Config.Env}}" in cmd:
        # Healthy default: the sandbox image bakes the runtime marker.
        return subprocess.CompletedProcess(cmd, 0, stdout='["BOOLEY_CONTAINER=1"]\n', stderr="")
    if cmd[1:3] == ["image", "inspect"] and "--format" in cmd:
        return subprocess.CompletedProcess(cmd, 0, stdout='"2099-01-01T00:00:00Z"\n', stderr="")
    if "import booley; print(booley.__version__)" in cmd:
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{runtime_booley_version}\n", stderr="")
    if "CORE_RESOLVE_JSON" in " ".join(str(part) for part in cmd):
        # The deep .core-resolvability snippet (Sandbox command): report the
        # selected Targets as resolvable via the marker line it scrapes.
        selected = json.loads(cmd[-1])
        verdicts = json.dumps([{"selector": item["selector"], "ok": True} for item in selected])
        return subprocess.CompletedProcess(
            cmd, 0, stdout=f"[[CORE_RESOLVE_JSON]]{verdicts}\n", stderr=""
        )
    return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")


def answer_image_check(
    monkeypatch: pytest.MonkeyPatch,
    status: lifecycle.Status | None = None,
    *,
    raises: Exception | None = None,
    diagnostics: tuple[str, ...] = (),
    selected_id: str = SANDBOX_IMAGE,
) -> list[lifecycle.Intent]:
    """Stand in for the lifecycle CHECK `booley init --check-only` runs."""
    intents: list[lifecycle.Intent] = []

    def reconcile(_scope, intent):
        intents.append(intent)
        if raises:
            raise raises
        assert status is not None
        found = tuple(lifecycle.Diagnostic("stale", m) for m in diagnostics)
        return lifecycle.LifecycleResult(SANDBOX_IMAGE, selected_id, status, diagnostics=found)

    monkeypatch.setattr(harness_lifecycle, "reconcile_planned", reconcile)
    return intents


def _place_in_issued_sandbox(monkeypatch, root: Path, booley_dir: Path) -> None:
    """Place the run in an issued Sandbox and answer what a healthy one gives Doctor."""
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    # The next line stands in for a file the Sandbox Image installs, which a test host lacks.
    monkeypatch.setattr(web_isolation, "policy_error", lambda: None)
    # The suite itself may run under an agent CLI (CLAUDECODE, CODEX_HOME, ...);
    # a plain Sandbox shell is the baseline these fixtures model.
    monkeypatch.setattr(runtime_context, "agent_session_app", lambda: None)
    # An issued spec offers both Agent CLIs and records each one's policy.
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")
    monkeypatch.setenv("BOOLEY_AGENT_CLIS", "claude=subscription,codex=subscription")
    # The fixture Project pins `auth = "subscription"`, which needs a credential to pass.
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-fixture")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    # Codex signed in inside the Sandbox too, as in a healthy one.
    codex_login = _write_skills_home(root) / ".codex" / "auth.json"
    codex_login.parent.mkdir(exist_ok=True)
    codex_login.write_bytes(b'{"tokens": {"access_token": "a", "refresh_token": "r"}}')
    monkeypatch.setattr(Path, "home", lambda: _write_skills_home(root))
    # Every Sandbox Image tool is on PATH; a test hides the ones it is about.
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/local/bin/{name}")
    config = _project_config(booley_dir)
    _answer_sandbox_limits(monkeypatch, root, config)
    _issue_git_identity(monkeypatch, booley_dir)
    # Booley's own probes, answered whole: they start the Project's Agent CLI and read child
    # RSS, which a test host cannot. A test about a probe calls use_real_developer_probes and
    # answers the agent call itself (install_agent, raise_child_peak_rss).
    answer_developer_probes(monkeypatch)
    # The MCP server the start hook serves for the offered CLIs, answered whole; a test
    # about that check calls use_real_mcp_server_check.
    answer_mcp_server_check(monkeypatch, _mcp_server_serving)
    # Job slots live outside the Project, as in an issued Sandbox.
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(root.parent / f"{root.name}-slots"))
    # Proxied egress: the proxy accepts and direct egress is blocked; nothing else touches the network.
    for var in ("BOOLEY_EGRESS", "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(var, raising=False)
    network = NetworkFake().install(monkeypatch)
    network.resolve = {"booley-proxy": ["127.0.0.1"]}
    network.answers = {
        ("127.0.0.1", 8080): "accept",
        **dict.fromkeys(egress_probes.DIRECT_TARGETS, TimeoutError()),
    }
    # The test host's own Docker socket is not this Sandbox's host authority.
    monkeypatch.setattr(
        inspection, "_runtime_path_exposed", lambda _path: False
    )  # boundary: host paths


def _project_config(booley_dir: Path) -> dict[str, object]:
    """The Project's ``booley.toml`` as the Sandbox was issued for it; empty when unreadable."""
    try:
        return tomllib.loads((booley_dir / "config" / "booley.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _answer_sandbox_limits(monkeypatch, root: Path, config: dict[str, object]) -> None:
    """The Sandbox's cgroup holds the Project's ``[sandbox].memory``; meminfo is readable."""
    configured = resource_policy.configured_sandbox_memory(config)
    limit = resource_policy.parse_memory_limit(configured) if configured else None
    cgroup = root.parent / f"{root.name}-cgroup" / "memory.max"
    cgroup.parent.mkdir(parents=True, exist_ok=True)
    cgroup.write_bytes(f"{limit or 'max'}\n".encode())
    monkeypatch.setattr(resource_policy, "CGROUP_MEMORY_LIMIT_PATHS", (cgroup,))
    events = cgroup.parent / "memory.events"
    events.write_bytes(b"oom 0\noom_kill 0\n")
    monkeypatch.setattr(
        resource_policy, "CGROUP_MEMORY_EVENTS_PATH", events
    )  # boundary: host cgroup memory.events file
    meminfo = cgroup.parent / "meminfo"
    meminfo.write_bytes(b"MemTotal:       67108864 kB\nSwapTotal:      16777216 kB\n")
    monkeypatch.setattr(doctor, "_PROC_MEMINFO", meminfo)


def _issued_git_identity(booley_dir: Path) -> incontainer_git_identity.GitIdentity | None:
    """The ``[agent.git]`` identity an issued Sandbox sets, or None when the table is invalid."""
    try:
        return incontainer_git_identity.load_git_identity(booley_dir)
    except incontainer_git_identity.GitIdentityError:
        return None  # Doctor reports the invalid table; there is no identity to issue


def _identity_config(identity: incontainer_git_identity.GitIdentity) -> dict[str, str]:
    return {"user.name": identity.name, "user.email": identity.email}


def _issue_git_identity(monkeypatch, booley_dir: Path) -> None:
    """Set the command-scope Git identity an issued Sandbox sets, for real Git."""
    identity = _issued_git_identity(booley_dir)
    if identity is None:
        return
    pairs = _identity_config(identity).items()
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(pairs)))
    for index, (key, value) in enumerate(pairs):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{index}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{index}", value)


_REAL_DEVELOPER_PROBES = (
    developer_probe.measure_developer_rss,
    developer_probe.probe_model_access,
)


_REAL_MCP_SERVER_CHECK = incontainer_setup.inspect_http_server


def _mcp_server_serving(
    _request: incontainer_setup.HttpServerInspectionRequest,
) -> DiagnosticReport:
    findings = Findings()
    findings.pass_("Sandbox MCP server answers")
    return findings.report()


def answer_mcp_server_check(
    monkeypatch: pytest.MonkeyPatch,
    inspect: Callable[[incontainer_setup.HttpServerInspectionRequest], DiagnosticReport],
) -> None:
    """Answer Doctor's Sandbox MCP server check with *inspect*.

    McpServerLaunchFake serves a real port only while its context is open, which a
    whole-Doctor fixture cannot hold for a test's life; the check itself is covered in
    tests/runtime/test_incontainer_http_server_inspection.py.
    """
    monkeypatch.setattr(incontainer_setup, "inspect_http_server", inspect)


def use_real_mcp_server_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo the answered MCP server check for a test about that check."""
    answer_mcp_server_check(monkeypatch, _REAL_MCP_SERVER_CHECK)


def use_real_developer_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo ``answer_developer_probes`` for a test that answers the agent calls themselves."""
    measure, probe = _REAL_DEVELOPER_PROBES
    monkeypatch.setattr(developer_probe, "measure_developer_rss", measure)
    monkeypatch.setattr(developer_probe, "probe_model_access", probe)


def answer_developer_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Healthy provider-backed probes; a test installs its own after this."""
    healthy = developer_probe.ProbeMeasurement(
        resource_policy.GIB_BYTES, True, developer_probe.ProbeUsage(1, 0, 1, 0.0)
    )
    monkeypatch.setattr(developer_probe, "measure_developer_rss", lambda *_a, **_kw: healthy)
    monkeypatch.setattr(
        developer_probe,
        "probe_model_access",
        lambda *_args, **_kw: developer_probe.ProbeUsage(100, 0, 5, 0.001),
        raising=False,
    )


def place_in_hand_written_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """Move a run from the issued Sandbox to a hand-written one, which records no CLI set."""
    place(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)
    monkeypatch.delenv("BOOLEY_AGENT_CLIS", raising=False)


def _write_skills_home(root: Path) -> Path:
    # Outside the Project, as a Sandbox's home is: files there never show in its Git tree.
    home = root.parent / f"{root.name}-home"
    (home / ("." + "ag" + "ents") / "skills" / "one").mkdir(parents=True, exist_ok=True)
    return home
