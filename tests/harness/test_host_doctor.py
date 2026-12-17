"""Host-side Doctor diagnostic producers and module-boundary tests."""

from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
from collections import deque
from pathlib import Path

import pytest

from booley.audit.diagnostic_results import DiagnosticFinding, DiagnosticReport, Findings, Severity
from booley.config.sandbox import project_image_name
from booley.core.user_paths import config_dir
from booley.harness import doctor, host_diagnostics
from booley.harness.setup import readiness
from booley.harness.setup.docker_image import DOCKER_IMAGE
from booley.presentation import colors
from booley.runtime import auth_token, images, session
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.sandbox_apply import UNKNOWN_SANDBOX_STEPS
from booley.runtime.sandbox_spec import SandboxSpec
from tests.architecture.import_graph import analyze_imports
from tests.booley_checkouts_support import isolate_git
from tests.docker_cli_guard import docker_cli_answers
from tests.harness.booley_cli_support import run_booley
from tests.harness.doctor_environment_support import answer_image_check
from tests.harness.doctor_host_support import answer_doctor_commands
from tests.harness.doctor_run_support import (
    finding_messages,
    patch_host_doctor_environment,
    run_host_doctor,
    runtime_setup,
    write_project,
)
from tests.harness.test_doctor import _answer_command, doctor_project, prepared_worktree
from tests.runtime.test_sandbox_remedy_workflows import HEADLESS_REFRESH
from tests.sandbox_venue_fake import place
from tests.session_issuance_support import SANDBOX_IMAGE_ID, store_issued_spec

_EXTRACTED_DOCTOR_NAMES = (
    "_check_sandbox_recovery",
    "_check_host_agent_session",
    "_check_image_bakes_runtime_marker",
    "_image_env",
    "_image_env_value",
    "_docker_image_exists_by_name",
    "_parse_docker_created",
    "_image_created_epoch",
    "_image_stale_remedy",
    "_check_sandbox_image_provenance",
    "_check_custom_image_freshness",
    "_check_image_bakes_current_booley",
    "_expected_sandbox_spec",
    "_warn_ignored_gateway_handoff",
    "_sandbox_subscription_host_note",
)


def _patch_host_environment(
    monkeypatch: pytest.MonkeyPatch, root: Path, booley_dir: Path, **kwargs
) -> list[list[str]]:
    """The healthy whole-run fixture, placed on the host where `booley host doctor` runs."""
    return patch_host_doctor_environment(monkeypatch, root, booley_dir, **kwargs)


def _freshness_case_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> tuple[readiness.ProjectAudit, str | None, str, list[images.Intent]]:
    image = (
        "custom-img"
        if case in {"custom-dockerfile-stale", "missing-external-image"}
        else "booley-sandbox"
    )
    booley_dir = write_project(tmp_path, sandbox_image=image if image == "custom-img" else None)
    _patch_host_environment(
        monkeypatch,
        tmp_path,
        booley_dir,
        image_exists=case not in {"missing-image", "missing-external-image"},
        bakes_mismatch_detail="revision old -> new" if case == "baked-booley-mismatch" else None,
    )
    intents = answer_image_check(monkeypatch, images.Status.CURRENT)
    if case == "stale":
        intents = answer_image_check(
            monkeypatch, images.Status.STALE, diagnostics=("base changed",)
        )
    elif case == "unadopted":
        intents = answer_image_check(
            monkeypatch, images.Status.CURRENT, selected_id="sha256:other"
        )
    elif case == "lifecycle-error":
        intents = answer_image_check(monkeypatch, raises=images.ImageLifecycleError("boom"))
    elif case == "unreadable-input":
        intents = answer_image_check(monkeypatch, raises=OSError("unreadable input"))
    elif case == "custom-dockerfile-stale":
        dockerfile = booley_dir / "common" / "docker" / "Dockerfile"
        dockerfile.parent.mkdir(parents=True, exist_ok=True)
        dockerfile.write_bytes(b"FROM booley-sandbox\n")
        os.utime(dockerfile, (2000.0, 2000.0))
        docker_cli_answers(monkeypatch, '"1970-01-01T00:16:40Z"\n')
        intents = answer_image_check(
            monkeypatch, images.Status.CURRENT, selected_id="booley-sandbox"
        )
    project = readiness.load_project(tmp_path).project
    assert project is not None
    return project, (None if case == "no-docker" else "docker"), image, intents


@pytest.mark.parametrize(
    "case",
    [
        "current",
        "stale",
        "unadopted",
        "lifecycle-error",
        "unreadable-input",
        "missing-image",
        "missing-external-image",
        "no-docker",
        "custom-dockerfile-stale",
        "baked-booley-mismatch",
    ],
)
def test_host_doctor_image_freshness_uses_readonly_lifecycle_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Host freshness checks use read-only Intent.CHECK and preserve check_id/subject/dedupe."""
    from booley.harness import host_doctor

    project, docker_exe, image, intents = _freshness_case_setup(tmp_path, monkeypatch, case)
    result = host_doctor.inspect_sandbox_image_freshness(
        project, docker_exe, image, checkout=tmp_path
    )
    findings = result.report.findings
    if case == "no-docker":
        assert not result.image_present
        assert any(
            f.severity is Severity.SKIP and "no Docker/Podman" in f.message for f in findings
        )
        return
    if case in {"missing-image", "missing-external-image"}:
        assert not result.image_present
        missing = [
            f
            for f in findings
            if f.severity is Severity.FAIL and f"{image} image missing" in f.message
        ]
        assert missing
        if case == "missing-external-image":
            assert "booley init" not in missing[0].fix
            assert "build or pull" in missing[0].fix
        return
    assert result.image_present
    assert intents == [images.Intent.CHECK]
    warns = [f for f in findings if f.severity is Severity.WARN]
    if case == "current":
        assert warns == []
    elif case in {"lifecycle-error", "unreadable-input"}:
        reason = "boom" if case == "lifecycle-error" else "unreadable input"
        assert any(f.severity is Severity.SKIP and reason in f.message for f in findings)
    else:
        assert len(warns) == 1
        assert warns[0].check_id == "sandbox.image-stale"
        assert warns[0].subject == image
        assert warns[0].dedupe == image
    if case == "baked-booley-mismatch":
        # The issued record's image, not the one devcontainer.json names.
        assert f"issued Sandbox Image '{SANDBOX_IMAGE_ID}'" in warns[0].message


_OLD = "2000-01-01T00:00:00Z"
_NEW = "2099-01-01T00:00:00Z"
_CUSTOM_IMAGE = "openc910-booley-sandbox"
# row: (image build times, run options, pass | silent, text the check's rows have or lack)
_STALENESS_ROWS = {
    "custom-fresh": (
        {_CUSTOM_IMAGE: _NEW},
        {"image": _CUSTOM_IMAGE, "dockerfile_mtime": 1000.0},
        "pass",
        "newer than its Dockerfile",
    ),
    "custom-no-dockerfile": (
        {_CUSTOM_IMAGE: _OLD},
        {"image": _CUSTOM_IMAGE},
        "silent",
        "custom sandbox image",
    ),
    "user-managed": (
        {"base": _NEW, "derived": _OLD, "custom/user-image:latest": _OLD},
        {"image": "custom/user-image:latest"},
        "silent",
        "bakes current Booley|custom sandbox image|project image",
    ),
    # A generated image is never judged against the project Dockerfile, even when that file is newer.
    "derived-skips-dockerfile": (
        {"base": _NEW, "derived": _NEW},
        {"dockerfile_mtime": 2e9},
        "silent",
        "custom sandbox image",
    ),
    "bakes-unknown": ({}, {"bakes_unknown": True}, "silent", "bakes current Booley|stale code"),
}


@pytest.mark.parametrize("row", _STALENESS_ROWS)
def test_host_doctor_image_freshness_judges_image_build_times(
    row: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Build times and baked sources judge a Sandbox Image only where they apply."""
    from booley.harness import doctor_shared, host_doctor

    created, options, kind, text = _STALENESS_ROWS[row]
    booley_dir = write_project(tmp_path, sandbox_image=options.get("image"))
    _patch_host_environment(
        monkeypatch, tmp_path, booley_dir, bakes_unknown=bool(options.get("bakes_unknown"))
    )
    names = {"base": DOCKER_IMAGE, "derived": project_image_name(tmp_path)}
    stamps = {names.get(role, role): stamp for role, stamp in created.items()}

    def answer(argv: list[str], _env: dict[str, str]) -> subprocess.CompletedProcess[str] | None:
        stamp = next((t for name, t in stamps.items() if name in argv), None)
        if "{{json .Created}}" in argv and stamp:
            return subprocess.CompletedProcess(argv, 0, stdout=f'"{stamp}"\n', stderr="")
        return None

    answer_doctor_commands(monkeypatch, answer)
    if "dockerfile_mtime" in options:
        dockerfile = booley_dir / "common" / "docker" / "Dockerfile"
        dockerfile.parent.mkdir(parents=True, exist_ok=True)
        dockerfile.write_bytes(b"FROM booley-sandbox\n")
        os.utime(dockerfile, (options["dockerfile_mtime"],) * 2)
    project = readiness.load_project(tmp_path).project
    assert project is not None

    image = doctor_shared.sandbox_image(project)
    result = host_doctor.inspect_sandbox_image_freshness(
        project, "docker", image, checkout=tmp_path
    )

    warns = [f.message for f in result.report.findings if f.severity is Severity.WARN]
    passes = [f.message for f in result.report.findings if f.severity is Severity.PASS]
    if kind == "silent":
        assert not [m for m in warns + passes if re.search(text, m)]
    else:
        assert warns == []
        assert any(text in message for message in passes)


def _assert_recovery_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from booley.harness import host_doctor

    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    place(monkeypatch, RuntimeLocation.HOST)
    assert host_doctor.inspect_sandbox_recovery().startup_error is None

    session.prepare_invalidation(str(tmp_path))
    pending = host_doctor.inspect_sandbox_recovery()
    assert isinstance(pending.startup_error, session.RecoveryPendingError)
    assert any(f.check_id == "host.sandbox-recovery-pending" for f in pending.report.findings)

    for journal in xdg.rglob("*.json"):
        journal.write_bytes(b"{not-json\n")
    corrupt = host_doctor.inspect_sandbox_recovery()
    assert isinstance(corrupt.startup_error, session.SessionError)
    assert corrupt.report.findings == ()


def _assert_runtime_marker_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    from booley.harness import host_doctor

    runtime_report = host_doctor.inspect_host_runtime_location("docker", "booley-sandbox")
    assert any(f.check_id == "session.agent-on-host" for f in runtime_report.findings)
    assert any("bakes BOOLEY_CONTAINER=1" in f.message for f in runtime_report.findings)

    with monkeypatch.context() as mp:
        place(mp, RuntimeLocation.HOST, container_host=True)
        override = host_doctor.inspect_host_runtime_location("docker", "booley-sandbox")
        assert any(
            f.severity is Severity.PASS and f.check_id == "sandbox.runtime-marker"
            for f in override.findings
        )

    for payload in ("[]\n", "not-json\n"):
        with monkeypatch.context() as mp:
            docker_cli_answers(mp, payload)
            missing = host_doctor.inspect_image_runtime_marker("docker", "booley-sandbox")
            warns = [f for f in missing.findings if f.severity is Severity.WARN]
            assert len(warns) == 1
            assert warns[0].check_id == "sandbox.runtime-marker"
            assert warns[0].subject is None

    assert any(
        f.severity is Severity.SKIP
        for f in host_doctor.inspect_image_runtime_marker(None, "booley-sandbox").findings
    )


def test_host_doctor_prerequisites_recovery_runtime_and_issuance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Host-side prerequisites, recovery, runtime marker, issuance, relay, and notes work."""
    from booley.harness import host_doctor

    booley_dir = write_project(tmp_path)
    _patch_host_environment(monkeypatch, tmp_path, booley_dir)
    project = readiness.load_project(tmp_path).project
    assert project is not None

    prereqs = host_doctor.inspect_host_prerequisites(tmp_path)
    assert prereqs.docker_exe == "docker"
    assert prereqs.report.health.clean
    assert any(f.severity is Severity.PASS for f in prereqs.report.findings)

    _assert_recovery_cases(tmp_path, monkeypatch)
    _assert_runtime_marker_cases(monkeypatch)

    portability = host_doctor.inspect_host_worktree_portability(
        project, "docker", "booley-sandbox"
    )
    assert portability.health.clean
    assert any(f.severity is Severity.PASS for f in portability.findings)

    store_issued_spec(tmp_path, SandboxSpec(image=project_image_name(tmp_path)))
    req = host_doctor.HostSandboxIssuanceRequest(
        project=project,
        sandbox=project,
        docker_exe="docker",
        image=project_image_name(tmp_path),
        fpga_enabled=False,
    )
    issuance = host_doctor.inspect_host_sandbox_issuance(req)
    assert issuance.health.clean
    assert any(f.severity is Severity.PASS for f in issuance.findings)

    retained = host_doctor.inspect_host_retained_resources(tmp_path, "docker")
    assert retained.health.clean
    assert any(f.severity is Severity.PASS for f in retained.findings)

    relay = host_doctor.inspect_host_t3_relay(tmp_path)
    assert relay.health.clean
    assert any(f.severity is Severity.SKIP and "T3 Code" in f.message for f in relay.findings)

    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "gateway")
    handoff = host_doctor.inspect_host_gateway_handoff()
    assert any(f.check_id == "agent.credential-policy" for f in handoff.findings)
    sub_note = host_doctor.inspect_host_subscription_note("claude")
    assert any(
        f.severity is Severity.NOTE and "Claude Code" in f.message for f in sub_note.findings
    )


def test_host_doctor_check_id_validation() -> None:
    with pytest.raises(ValueError, match="stable check ID"):
        Findings().pass_("bad id", check_id="INVALID ID")


def test_host_doctor_and_doctor_module_boundaries() -> None:
    """host_doctor is acyclic from doctor; doctor drops host-only imports and helpers."""
    from booley.harness import host_doctor

    src_root = Path(__file__).resolve().parents[2] / "src" / "booley"
    deps = analyze_imports(src_root)
    edges: dict[str, set[str]] = {}
    for dep in deps:
        edges.setdefault(dep.source, set()).add(dep.target)

    host_direct = edges.get("booley.harness.host_doctor", set())
    assert not host_direct.intersection(
        {"booley.harness.booley", "booley.presentation.colors", "booley.harness.setup.common"}
    )

    seen: set[str] = set()
    queue: deque[str] = deque(["booley.harness.host_doctor"])
    while queue:
        mod = queue.popleft()
        for nxt in edges.get(mod, ()):
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    assert "booley.harness.doctor" not in seen

    # The `booley host doctor` command shares Doctor's report policy, not its checks.
    command_direct = edges.get("booley.harness.host_doctor_cmd", set())
    assert "booley.harness.doctor_shared" in command_direct
    reached: set[str] = set()
    pending = ["booley.harness.host_doctor_cmd"]
    while pending:
        for nxt in edges.get(pending.pop(), set()) - reached:
            reached.add(nxt)
            pending.append(nxt)
    assert "booley.harness.doctor" not in reached

    doctor_direct = edges.get("booley.harness.doctor", set())
    assert not doctor_direct.intersection(
        {
            "booley.harness.host_diagnostics",
            "booley.harness.image_lifecycle",
            "booley.core.docker_cli",
            "booley.core.sandbox_detection",
        }
    )

    for name in _EXTRACTED_DOCTOR_NAMES:
        assert not hasattr(doctor, name), f"extracted host helper still on doctor: {name}"

    def host_doctor_names(module: str) -> set[str]:
        tree = ast.parse((src_root / "harness" / module).read_bytes())
        return {
            node.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "host_doctor"
        }

    # Doctor runs in the Sandbox: it calls no host producer, only two shared helpers.
    assert host_doctor_names("doctor.py") == {"image_stale_remedy", "RUNTIME_MARKER_FIX"}
    # `booley host doctor` and the credential section it runs call every producer.
    referenced = host_doctor_names("host_doctor_cmd.py") | host_doctor_names(
        "doctor_agent_credentials.py"
    )
    for name in dir(host_doctor):
        if name.startswith(("inspect_host_", "inspect_sandbox_")):
            assert name in referenced, f"unused host_doctor producer: {name}"


def test_booley_doctor_keeps_its_sections_and_leaves_host_checks_to_host_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """In the Sandbox, booley doctor keeps its section order and points host checks elsewhere."""
    runtime_setup(tmp_path, monkeypatch)
    args = argparse.Namespace(verbose=False, deep=False, concise=False)
    result = doctor.run_doctor_result(args, tmp_path, record_clean=False)
    out = capsys.readouterr().out

    sections = [
        "Sandbox environment checks",
        "Container checks",
        "Sandbox setup checks",
        "T3 Code checks",
        "Booley Flow setup checks",
    ]
    positions = [out.index(sec) for sec in sections]
    assert positions == sorted(positions)
    assert "Host checks" not in out

    passed = finding_messages(result, Severity.PASS)
    assert any(m.startswith("Python 3.") for m in passed)
    assert any(m.startswith("booley package v") for m in passed)
    assert not any(
        fixed in m
        for m in finding_messages(result)
        for fixed in (
            "Host Bootstrap check skipped",
            "container runtime check skipped",
            "interactive state-volume check skipped",
        )
    )
    assert any("BOOLEY_CONTAINER=1" in m for m in passed)
    assert not finding_messages(result, check_id="session.agent-on-host")
    assert not finding_messages(result, check_id="sandbox.image-stale")
    assert "`booley host doctor`" in out
    assert not re.search(
        r"booley doctor`? on the host|host `booley doctor`|on the host run `booley doctor`", out
    )


def _answer_runtime_marker_row(monkeypatch: pytest.MonkeyPatch, row: str) -> None:
    """Answer the Sandbox Image inspection the runtime marker check makes for *row*."""
    baked_env = {"no-marker": '["PATH=/usr/bin"]\n', "unreadable-env": "null\n"}
    if row in baked_env:
        _answer_command(
            monkeypatch, lambda cmd: "{{json .Config.Env}}" in cmd, stdout=baked_env[row]
        )
    elif row == "image-absent":
        _answer_command(monkeypatch, lambda cmd: "{{json .Config.Env}}" in cmd, returncode=1)
    elif row == "no-runtime":
        report = DiagnosticReport((DiagnosticFinding(Severity.PASS, "Host Bootstrap: ok"),))
        monkeypatch.setattr(
            host_diagnostics,
            "inspect_host",
            lambda _root, *, sandbox_root=None: host_diagnostics.HostDiagnosticResult(
                report, None
            ),
        )


@pytest.mark.parametrize(
    "row", ["marker", "no-marker", "unreadable-env", "image-absent", "no-runtime"]
)
def test_host_doctor_grades_the_runtime_marker_the_image_bakes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, row: str
) -> None:
    """ADR 0028: the Sandbox Image bakes BOOLEY_CONTAINER=1; host doctor says when it cannot tell."""
    _patch_host_environment(monkeypatch, tmp_path, write_project(tmp_path))
    _answer_runtime_marker_row(monkeypatch, row)

    result = run_host_doctor(monkeypatch, tmp_path)

    warns = finding_messages(result, Severity.WARN, check_id="sandbox.runtime-marker")
    skips = finding_messages(result, Severity.SKIP)
    if row == "marker":
        assert any(
            "bakes BOOLEY_CONTAINER=1" in m for m in finding_messages(result, Severity.PASS)
        )
        assert warns == []
    elif row in {"no-marker", "unreadable-env"}:
        (warning,) = warns
        assert f"recreate the Sandbox: {UNKNOWN_SANDBOX_STEPS}" in warning
        assert "VS Code" not in warning
        assert not any("runtime marker" in m for m in finding_messages(result, Severity.FAIL))
    elif row == "image-absent":
        assert any("runtime marker check skipped" in m for m in skips)
    else:
        assert any(
            "runtime marker check skipped - container runtime unavailable" in m for m in skips
        )


@pytest.mark.parametrize("app", [None, "claude", "codex"])
def test_host_agent_session_explains_the_sandbox_boundary(
    monkeypatch: pytest.MonkeyPatch, app: str | None
) -> None:
    """A host agent gets no Booley Flows and no error: host doctor explains the Sandbox boundary."""
    from booley.harness import host_doctor

    place(monkeypatch, RuntimeLocation.HOST)
    if app is not None:
        monkeypatch.setenv({"claude": "CLAUDECODE", "codex": "CODEX_SANDBOX"}[app], "1")

    report = host_doctor.inspect_host_runtime_location(None, "booley-sandbox")

    (finding,) = [f for f in report.findings if f.check_id == "session.agent-on-host"]
    assert finding.severity is Severity.PASS
    assert "Sandbox" in finding.message
    if app is not None:
        for fragment in (
            app,
            "Project Setup",
            "booley_status",
            "booley session up",
            "pairing link",
            "T3 Code thread",
        ):
            assert fragment in finding.message
        assert "Reopen in Container" not in finding.message


# `container create`/`cp`/`rm` are absent: the issuance rebuild that uses them is faked here and
# runs for real in test_inspection_spec_drift.py::test_doctor_and_init_check_write_nothing.
_READ_ONLY_DOCKER = (
    ("image", "inspect"),
    ("image", "ls"),
    ("container", "inspect"),
    ("container", "ls"),
    ("volume", "ls"),
    ("network", "inspect"),
    ("context", "inspect"),
    ("ps",),
    ("info",),
    ("version",),
    ("exec",),
    ("run", "--rm"),
)


def _host_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, image_exists: bool = True
) -> tuple[Path, list[list[str]]]:
    """A Project on a healthy fake host, entered; returns its Booley Directory and commands."""
    # A short image name keeps the Summary table from wrapping its rows.
    booley_dir = write_project(tmp_path, sandbox_image="unit-image")
    commands = _patch_host_environment(
        monkeypatch, tmp_path, booley_dir, image_exists=image_exists
    )
    monkeypatch.chdir(tmp_path)
    return booley_dir, commands


def test_host_doctor_sends_its_reruns_to_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _host_project(tmp_path, monkeypatch)
    place(monkeypatch, RuntimeLocation.HOST)
    session.prepare_invalidation(str(tmp_path))  # a pending Sandbox recovery

    run_booley(monkeypatch, "host", "doctor")
    out = capsys.readouterr().out

    assert "then rerun `booley host doctor`" in out
    # Plain `booley doctor` appears only in the Sandbox route.
    sandbox_route = "`booley doctor` in a T3 Code thread's terminal"
    assert out.count("`booley doctor`") == out.count(sandbox_route)


def _tree(*roots: Path) -> dict[Path, bytes | None]:
    return {
        path: path.read_bytes() if path.is_file() else None
        for root in roots
        for path in sorted(root.rglob("*"))
    }


def _assert_read_only_docker(commands: list[list[str]]) -> None:
    calls = [command for command in commands if Path(command[0]).name == "docker"]
    assert calls
    for call in calls:
        assert any(tuple(call[1 : 1 + len(verb)]) == verb for verb in _READ_ONLY_DOCKER), call
        if call[1] == "run":
            assert "--pull=never" in call, call


@pytest.mark.parametrize("case", ["host", "container-host", "missing-image"])
def test_host_doctor_checks_the_host_without_changing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    _, commands = _host_project(tmp_path, monkeypatch, image_exists=case != "missing-image")
    place(monkeypatch, RuntimeLocation.HOST, container_host=case == "container-host")

    Path.home()  # the fixture creates its home on first use
    before = _tree(tmp_path, config_dir())

    code = run_booley(monkeypatch, "host", "doctor")
    out = capsys.readouterr().out

    assert code == (1 if case == "missing-image" else 0), out
    assert "Host checks" in out
    assert "failed" in out.split("Summary")[-1]
    if case == "missing-image":
        assert "image missing" in out.split("Summary")[-1]
    else:
        for row in ("image present", "bakes BOOLEY_CONTAINER=1", "has valid host issuance"):
            assert row in out
    assert ("BOOLEY_CONTAINER=0 set" in out) is (case == "container-host")
    assert _tree(tmp_path, config_dir()) == before
    _assert_read_only_docker(commands)
    # Every other host-only command keeps refusing this noncanonical installation.
    assert run_booley(monkeypatch, "projects") == 2
    assert "booley bootstrap" in capsys.readouterr().err


@pytest.mark.parametrize("case", ["concise", "waived-stale"])
def test_host_doctor_shares_doctors_report_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    booley_dir, _ = _host_project(tmp_path, monkeypatch)
    if case == "waived-stale":
        answer_image_check(monkeypatch, images.Status.STALE, diagnostics=("base changed",))
        (booley_dir / "config" / "doctor-waivers.toml").write_bytes(
            b'version = 1\n[[waiver]]\ncheck = "sandbox.image-stale"\n'
            b'reason = "pinned"\npermanent = true\n'
        )
        # A waiver for a check only `booley doctor` runs is not unmatched here.
        with (booley_dir / "config" / "doctor-waivers.toml").open("ab") as waivers:
            waivers.write(
                b'[[waiver]]\ncheck = "sim.trace-unavailable"\n'
                b'reason = "no trace"\npermanent = true\n'
            )
    argv = ["--concise"] if case == "concise" else ["--verbose"]

    code = run_booley(monkeypatch, "host", "doctor", *argv)
    out = capsys.readouterr().out

    assert code == 0, out
    checks, summary = out.split("Summary")
    assert "passed" in summary and "failed" in summary
    if case == "concise":
        assert "\u2713" not in checks
    else:
        assert "did not match" not in out
        assert "sandbox.image-stale:unit-image" in checks
        assert "~  " in checks
        assert re.search(r"waived\s+1\b", summary)


@pytest.mark.parametrize(
    ("table", "finding"),
    [
        ("[jobs]\nmax_heavy = 2\n", "max_heavy"),
        ('[features]\nenable = ["no-such-flag"]\n', "unknown Feature Flag 'no-such-flag'"),
    ],
    ids=["retired", "features"],
)
def test_host_doctor_reports_refused_project_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    table: str,
    finding: str,
) -> None:
    booley_dir, _ = _host_project(tmp_path, monkeypatch)
    config = booley_dir / "config" / "booley.toml"
    config.write_bytes(config.read_bytes() + table.encode("utf-8"))

    code = run_booley(monkeypatch, "host", "doctor")
    output = capsys.readouterr()

    assert code == 1, output.out
    assert finding in output.out
    assert "ERROR:" not in output.err
    assert run_booley(monkeypatch, "targets") == 2
    assert "ERROR:" in capsys.readouterr().err


@pytest.mark.parametrize(
    "location",
    [RuntimeLocation.ISSUED_SANDBOX, RuntimeLocation.HAND_WRITTEN_SANDBOX],
    ids=["issued", "hand-written"],
)
def test_host_doctor_refuses_inside_a_sandbox(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    location: RuntimeLocation,
) -> None:
    _host_project(tmp_path, monkeypatch)
    place(monkeypatch, location)

    assert run_booley(monkeypatch, "host", "doctor") == 2
    output = capsys.readouterr()

    assert "`booley host` is a host-side command" in output.err
    assert "Host checks" not in output.out


@pytest.mark.parametrize(
    ("case", "code", "expected"),
    [
        ("unreadable-config", 1, "Sandbox checks skipped - no valid project config"),
        ("linked-booley-dir", 1, "project.booley-dir-link"),
        ("corrupt-recovery-journal", 1, "cannot check for pending Sandbox recovery"),
    ],
)
def test_host_doctor_stops_where_the_project_cannot_be_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    code: int,
    expected: str,
) -> None:
    booley_dir, _ = _host_project(tmp_path, monkeypatch)
    config = booley_dir / "config" / "booley.toml"
    if case == "corrupt-recovery-journal":
        session.prepare_invalidation(str(tmp_path))
        for journal in (config_dir() / "runtime" / "issuance-invalidations").glob("*.json"):
            journal.write_bytes(b"{not-json\n")
    elif case == "unreadable-config":
        config.write_bytes(b"[project\n")
    else:
        moved = booley_dir.rename(tmp_path / "elsewhere")
        try:
            booley_dir.symlink_to(moved, target_is_directory=True)
        except OSError:
            pytest.skip("symlinks are unavailable")

    assert run_booley(monkeypatch, "host", "doctor") == code
    out = capsys.readouterr().out

    assert expected in out
    # Without a declared policy that signs in inside the Sandbox, there is no such note.
    if case != "corrupt-recovery-journal":
        assert "subscription sign-in is checked" not in out


_FIXTURE_AGENT = b'[agent]\nauth = "subscription"\n'
# Claude's subscription sign-in is checked inside the Sandbox; the Reviewer pins Codex.
_CODEX_AUTH = b'[agent.auth]\nclaude = "subscription"\ncodex = "api_key"\n'
_CODEX_API_KEY = _CODEX_AUTH + b'[models]\nreviewer = "gpt-5"\n'
_CODEX_KEY_MISSING = "codex: no usable credential under auth = 'api_key'"
_AUTH_ROW = "claude: booley.toml [agent] auth {}; detected: subscription"
_CODEX_KEY_FIX = "export OPENAI_API_KEY, or on the host: booley auth --cli codex"
# The host grades both Agent CLIs: a per-CLI table keeps the finding Claude's alone.
_AUTH_FIX = 'set claude = "subscription" under [agent.auth] in booley.toml'
_PIN_ENV = {"BOOLEY_GATEWAY_MODEL": "synthetic-model", "BOOLEY_GATEWAY_EFFORT": "turbo"}

# case -> ([agent] table, glyph, message fragment, row ending, hint fragment, exit code)
_HOST_CREDENTIAL_CASES = {
    "stored-key-readable": (
        _CODEX_API_KEY,
        "!",
        "stored credential is readable by others",
        "agent.stored-credential-permissions:codex",
        "chmod 600",
        0,
    ),
    "required-key-missing": (
        _CODEX_API_KEY,
        "\u2717",
        _CODEX_KEY_MISSING,
        "agent.credential-missing:codex",
        _CODEX_KEY_FIX,
        1,
    ),
    "optional-key-missing": (
        _CODEX_AUTH + b'[models]\nreviewer = ["claude-opus-5-5", "gpt-5"]\n',
        "!",
        _CODEX_KEY_MISSING,
        "agent.credential-missing:codex",
        _CODEX_KEY_FIX,
        0,
    ),
    "auth-retired": (
        b'[agent.auth]\nclaude = "auto"\n',
        "\u2717",
        _AUTH_ROW.format("'auto' is retired"),
        "agent.credential-policy:claude",
        _AUTH_FIX,
        1,
    ),
    "auth-visitor": (
        b'[agent.auth]\nclaude = "visitor"\n',
        "\u2717",
        _AUTH_ROW.format("'visitor' applies only in a Sandbox set up by hand"),
        "agent.credential-policy:claude",
        _AUTH_FIX,
        1,
    ),
    "pin-ignored": (
        _FIXTURE_AGENT,
        "\u00b7",
        "BOOLEY_GATEWAY_MODEL and BOOLEY_GATEWAY_EFFORT ignored",
        "inside a Sandbox applies them",  # a NOTE carries no check ID
        "",
        0,
    ),
}


def _host_credentials_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_table: bytes
) -> None:
    """A host Project whose ``[agent]`` is *agent_table*, with no host credential anywhere."""
    booley_dir, _ = _host_project(tmp_path, monkeypatch)
    place(monkeypatch, RuntimeLocation.HOST)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    ambient = (
        "BOOLEY_AGENT_APP BOOLEY_AGENT_CLIS BOOLEY_PRIMARY_PROVIDER BOOLEY_PRIMARY_AUTH "
        "BOOLEY_GATEWAY_MODEL BOOLEY_GATEWAY_EFFORT"
    )
    for name in (*auth_token.CREDENTIAL_ENV_KEYS, *ambient.split()):
        monkeypatch.delenv(name, raising=False)
    config = booley_dir / "config" / "booley.toml"
    config.write_bytes(config.read_bytes().replace(_FIXTURE_AGENT, agent_table))
    # The issued record seeds both CLIs under the table's policies, so issuance stays current.
    if b"codex" in agent_table:
        policies = {"claude": "subscription", "codex": "api_key"}
        store_issued_spec(
            tmp_path, SandboxSpec(image="unit-image", agent_app="claude", cli_policies=policies)
        )


@pytest.mark.parametrize("case", list(_HOST_CREDENTIAL_CASES))
def test_host_doctor_grades_host_agent_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    """`booley host doctor` grades each allowed Agent CLI's host credential, as `booley doctor` does."""
    agent_table, glyph, fragment, identity, hint, code = _HOST_CREDENTIAL_CASES[case]
    _host_credentials_project(tmp_path, monkeypatch, agent_table)
    if case == "stored-key-readable":
        auth_token.store_token("sk-synthetic-codex-key", "codex").chmod(0o644)
    if case == "pin-ignored":
        for name, value in _PIN_ENV.items():
            monkeypatch.setenv(name, value)
    Path.home()  # the fixture creates its home on first use
    before = _tree(tmp_path, config_dir())

    exit_code = run_booley(monkeypatch, "host", "doctor")
    checks = capsys.readouterr().out.split("Summary")[0]

    lines = checks.splitlines()
    rows = [i for i, line in enumerate(lines) if fragment in line]
    assert rows, f"no row reports {fragment!r}:\n{checks}"
    row = lines[rows[0]]
    assert row.lstrip().startswith(glyph), row
    assert row.rstrip().endswith(identity), row
    assert hint in lines[rows[0] + 1], checks
    assert exit_code == code, checks
    # The exit code is this row's alone: no other check FAILs.
    assert [line for line in lines if line.lstrip().startswith("\u2717")] == [row][:code], checks
    assert not any(value in checks for value in _PIN_ENV.values())
    assert _tree(tmp_path, config_dir()) == before
    if case == "stored-key-readable":  # the WARN's chmod fix is the user's to run
        assert auth_token.token_path("codex").stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("checkout", ["main", "worktree", "invalid-main"])
def test_host_doctor_checks_the_main_checkouts_sandbox_spec_from_a_linked_worktree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    checkout: str,
) -> None:
    isolate_git(tmp_path, monkeypatch)  # also unsets BOOLEY_DIR, which prepare refuses
    main = tmp_path / "main"
    toml = doctor_project(main)
    root = main if checkout == "main" else prepared_worktree(main, tmp_path / "thread")
    if checkout == "invalid-main":
        toml.write_text("sandbox = 1\n", encoding="utf-8")
    _patch_host_environment(monkeypatch, root, root / ".booley", rebuilt_memory="1g")
    git = subprocess.run.__self__  # the Git fake that environment installed
    monkeypatch.chdir(root)

    run_booley(monkeypatch, "host", "doctor")
    out = colors.strip_ansi(capsys.readouterr().out)

    if checkout == "invalid-main":
        assert re.search(r"✗  Sandbox checks skipped - the main checkout .* config", out)
        assert "run `booley host doctor` in" in out
        assert "provenance matches" not in out
        return
    # Interactive Git reads the checkout's own Booley Directory, not the main checkout's.
    assert [o["cwd"] for _, o in git.calls("common/job_logs")] == [root / ".booley"]
    assert "!  issued Sandbox spec differs from the spec `booley init` would issue" in out
    assert "no issued Sandbox spec" not in out
    assert ("this is a linked worktree of" in out) is (checkout == "worktree")
    # The drift remedy recreates the main checkout's Sandbox via `booley session refresh`.
    assert HEADLESS_REFRESH in " ".join(out.split())
    assert "VS Code" not in out


def test_host_doctor_fails_on_unparseable_sandbox_memory_and_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cases = [
        ("bad-text", 'memory = "8 gigs"\n'),
        ("space", 'memory = "8 g"\n'),
        ("zero", 'memory = "0"\n'),
        ("bad-swap", 'memory = "16g"\nswap = "lots"\n'),
    ]
    for name, snippet in cases:
        root = tmp_path / name
        root.mkdir()
        booley_dir = write_project(root)
        toml = booley_dir / "config" / "booley.toml"
        toml.write_text(
            toml.read_text(encoding="utf-8").replace('memory = "16g"\n', snippet),
            encoding="utf-8",
            newline="\n",
        )
        _patch_host_environment(monkeypatch, root, booley_dir)
        result = run_host_doctor(monkeypatch, root)
        assert result.exit_code == 1, (name, result.findings)
        fails = finding_messages(result, Severity.FAIL)
        assert any("unparseable" in m for m in fails), (name, fails)


@pytest.mark.parametrize(
    "mask_paths",
    [
        pytest.param('["/etc"]', id="absolute"),
        pytest.param('["ok/path", "../outside"]', id="parent"),
        pytest.param('[".booley", "qa-masked"]', id="booley-dir"),
    ],
)
def test_host_doctor_fails_on_invalid_mask_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mask_paths: str,
) -> None:
    booley_dir, _ = _host_project(tmp_path, monkeypatch)
    place(monkeypatch, RuntimeLocation.HOST)
    toml = booley_dir / "config" / "booley.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8").replace(
            'memory = "16g"\n', f'memory = "16g"\nmask_paths = {mask_paths}\n'
        ),
        encoding="utf-8",
        newline="\n",
    )
    before = _tree(tmp_path, config_dir())

    code = run_booley(monkeypatch, "host", "doctor", "--concise")
    out = capsys.readouterr().out
    checks, summary = out.split("Summary", 1)

    assert code == 1, out
    assert "mask_paths" in checks and "mask_paths" in summary
    assert re.search(r"failed\s+1\b", summary), summary
    assert "All clear" not in out
    assert _tree(tmp_path, config_dir()) == before
