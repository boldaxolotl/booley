from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest
from tests.git_support import git
from tests.path_tool_fake import PathToolFake

from booley.harness import terminal_status as ts

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / ".github/scripts"))

from release_validation import host_doctor

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="host release validation requires POSIX identity and executables",
)


# What ``booley bootstrap`` checks of the isolated environment, and its editor probe use.
_BOOTSTRAP = """
import os, subprocess
assert os.environ['HOME'] == HOME, os.environ['HOME']
assert os.environ['XDG_CONFIG_HOME'] == os.path.join(HOME, '.config')
assert os.environ['OPENAI_API_KEY']
def extensions():
    command = ['code', '--list-extensions']
    run = subprocess.run(command, check=True, capture_output=True, text=True, timeout=60)
    return run.stdout
assert 'ms-vscode-remote.remote-containers' not in extensions()
subprocess.run(
    ['code', '--install-extension', 'ms-vscode-remote.remote-containers', '--force'],
    check=True,
    timeout=60,
)
assert 'ms-vscode-remote.remote-containers' in extensions()
"""
# ``booley init`` finds the stubbed agent CLI, then prints its status rows.
_INIT = """
import os, shutil, subprocess
agent = shutil.which('codex')
assert agent == os.path.join(os.environ['HOME'], 'bin', 'codex'), agent
subprocess.run([agent, '--version'], check=True, capture_output=True, timeout=60)
"""
_DOCTOR = "MCP server exposes 17 MCP tool(s)\n  ✗ failed     0\n"


def _fake_booley(
    root: Path, *, init_output: str = "[OK] initialized", doctor_output: str = _DOCTOR
) -> PathToolFake:
    """A ``booley`` for the host commands, beside an empty Project and home."""
    for name in ("bin", "project", "home"):
        (root / name).mkdir()
    fake = PathToolFake(root / "bin", "booley")
    home = str((root / "home").resolve())
    fake.answer("bootstrap", script=f"HOME = {home!r}\n{_BOOTSTRAP}")
    fake.answer("init", stdout=f"{init_output}\n", script=_INIT)
    fake.answer("doctor", stdout=doctor_output)
    return fake


def _validate(root: Path, booley: PathToolFake, **overrides: Path) -> dict[str, object]:
    arguments = {
        "allowed_root": root,
        "project": root / "project",
        "home": root / "home",
        "booley": booley.executable,
        "expected_uid": os.getuid(),
        "expected_gid": os.getgid(),
        "candidate_sha": "candidate-sha",
        "image_digest": "sha256:candidate",
    }
    return host_doctor.validate(**(arguments | overrides))


@pytest.mark.parametrize("scenario", ["clean", "failing", "colored"])
def test_no_failure_check_reads_real_doctor_counts(
    scenario: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from booley.harness import doctor
    from booley.presentation import colors

    monkeypatch.setattr(colors, "COLORS_ENABLED", scenario == "colored")
    # Doctor prints its counts table only from ``_Reporter.finish``; the public ``run_doctor``
    # needs a whole host Project for a clean run.
    reporter = doctor._Reporter.create()
    reporter.pass_("fine")
    if scenario == "failing":
        reporter.fail_("broken")
    reporter.finish()

    output = capsys.readouterr().out
    assert host_doctor.doctor_reports_no_failures(output) is (scenario != "failing")


def test_host_doctor_uses_isolated_paths_and_records_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _fake_booley(tmp_path)
    project, home = tmp_path / "project", tmp_path / "home"
    # The run must not leak the runner's own configuration into the isolated home.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "ambient-config"))

    evidence = _validate(tmp_path, fake)

    assert [call.args for call in fake.calls()] == [
        ["bootstrap"],
        [
            "init",
            "--scaffold",
            "release_host_doctor",
            "--sim-eda-tool",
            "verilator",
            "--tb-style",
            "sv",
            "--lint-eda-tool",
            "verilator",
            "--no-asic",
            "--provider",
            "codex",
            "--auth",
            "api-key",
            "--skip-credentials",
        ],
        ["doctor"],
    ]
    assert git(project, "rev-parse", "--is-inside-work-tree") == "true"
    assert evidence["schema"] == 1
    assert evidence["candidate"] == {"sha": "candidate-sha", "image_digest": "sha256:candidate"}
    assert evidence["identity"] == {"uid": os.getuid(), "gid": os.getgid()}
    assert evidence["checks"][-1] == {"id": "host-doctor.plain-issued-image", "status": "pass"}
    assert evidence["cleanup"] == {
        "editor_probe_removed": True,
        "agent_cli_probe_removed": True,
        "editor_marker_removed": True,
    }
    assert not (home / "bin" / "code").exists()
    assert not (home / "bin" / "codex").exists()
    assert not (home / ".booley-ci-dev-containers").exists()


def test_host_doctor_requires_the_issued_image_mcp_line(tmp_path: Path) -> None:
    fake = _fake_booley(tmp_path, doctor_output="  ✗ failed     0\n")

    with pytest.raises(RuntimeError, match="did not prove the issued-image MCP seam"):
        _validate(tmp_path, fake)


def test_host_doctor_rejects_project_outside_isolated_root(tmp_path: Path) -> None:
    fake = _fake_booley(tmp_path)

    with pytest.raises(ValueError, match="project must be inside allowed root"):
        _validate(tmp_path, fake, project=tmp_path.parent)


# ``row`` is a ``terminal_status.LineStatus`` name, ``hint`` or ``colored``.
@pytest.mark.parametrize(
    ("row", "is_problem"),
    [
        ("WARN", True),
        ("FAIL", True),
        ("PASS", False),
        ("CURRENT", False),
        ("PENDING", False),
        ("SKIP", False),
        ("NOTE", False),
        ("hint", False),
        ("colored", True),
    ],
)
def test_host_doctor_fails_on_an_initialization_warning_or_failure_row(
    tmp_path: Path, row: str, is_problem: bool
) -> None:
    """A warning or failure row fails the gate, and the error carries the line itself."""
    if row == "colored":
        printed = "  \x1b[33m!\x1b[0m  host-agent-cli: something drifted"
        plain = "  !  host-agent-cli: something drifted"
    elif row == "hint":
        printed = plain = ts.hint_line("remedy text")
    else:
        printed = plain = ts.status_line(getattr(ts.LineStatus, row), "init row")
    fake = _fake_booley(tmp_path, init_output=printed)

    if is_problem:
        with pytest.raises(RuntimeError, match=re.escape(plain)):
            _validate(tmp_path, fake)
    else:
        assert _validate(tmp_path, fake)["checks"][-1]["status"] == "pass"
    # Both stubs are removed even when the gate fails.
    assert not (tmp_path / "home" / "bin" / "code").exists()
    assert not (tmp_path / "home" / "bin" / "codex").exists()


def test_host_doctor_keeps_a_preexisting_agent_cli(tmp_path: Path) -> None:
    """A ``codex`` this run did not write is refused and left in place."""
    fake = _fake_booley(tmp_path)
    home = tmp_path / "home"
    (home / "bin").mkdir()
    existing = home / "bin" / "codex"
    existing.write_text("not ours", encoding="utf-8")

    with pytest.raises(ValueError, match="codex probe path already exists"):
        _validate(tmp_path, fake)
    assert existing.read_text(encoding="utf-8") == "not ours"
    assert not (home / "bin" / "code").exists()


def test_no_failure_check_uses_the_closing_counts_row() -> None:
    echoed = "  ✗ failed     3\ntool log\n  ✗ failed     0\n"

    assert host_doctor.doctor_reports_no_failures(echoed) is True
    assert host_doctor.doctor_reports_no_failures("  ✗ failed     0\n  ✗ failed     2\n") is False
