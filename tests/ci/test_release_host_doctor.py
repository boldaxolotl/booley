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


# What ``booley bootstrap`` checks of the isolated environment: no editor stub is provided.
_BOOTSTRAP = """
import os
assert os.environ['HOME'] == HOME, os.environ['HOME']
assert os.environ['XDG_CONFIG_HOME'] == os.path.join(HOME, '.config')
assert os.environ['OPENAI_API_KEY']
code = os.path.join(HOME, 'bin', 'code')
assert not os.path.exists(code), code
"""
# ``booley init`` finds the stubbed agent CLI, then prints its status rows.
_INIT = """
import os, shutil, subprocess
agent = shutil.which('codex')
assert agent == os.path.join(os.environ['HOME'], 'bin', 'codex'), agent
subprocess.run([agent, '--version'], check=True, capture_output=True, timeout=60)
"""
_DOCTOR_LINES = (
    "  ✓  canonical Booley host installation v0.1.0",
    "  ✓  Host Bootstrap git: git version 2.43.0",
    "  ✓  Host Bootstrap host-agent-cli: on PATH: codex",
    "  ✓  Host Bootstrap docker: Docker version 27.0.0",
    "  ✓  booley-sandbox image present",
    "  ✓  booley-sandbox bakes BOOLEY_CONTAINER=1 (runtime marker)",
    "  ✓  Sandbox spec has valid host issuance (0123456789ab)",
    "  ✗ failed     0",
)
_DOCTOR = "\n".join(_DOCTOR_LINES) + "\n"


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
    fake.answer("host", "doctor", stdout=doctor_output)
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
    from booley.harness import doctor_shared
    from booley.presentation import colors

    monkeypatch.setattr(colors, "COLORS_ENABLED", scenario == "colored")
    # Doctor prints its counts table only from ``Reporter.finish``; the public ``run_doctor``
    # needs a whole host Project for a clean run.
    reporter = doctor_shared.Reporter.create()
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
        ["host", "doctor"],
    ]
    assert git(project, "rev-parse", "--is-inside-work-tree") == "true"
    assert evidence["schema"] == 1
    assert evidence["candidate"] == {"sha": "candidate-sha", "image_digest": "sha256:candidate"}
    assert evidence["identity"] == {"uid": os.getuid(), "gid": os.getgid()}
    assert evidence["checks"][-5:] == [
        {"id": "host-doctor.prerequisites", "status": "pass"},
        {"id": "host-doctor.docker", "status": "pass"},
        {"id": "host-doctor.sandbox-image", "status": "pass"},
        {"id": "host-doctor.sandbox-issuance", "status": "pass"},
        {"id": "host-doctor.summary", "status": "pass"},
    ]
    assert evidence["cleanup"] == {"agent_cli_probe_removed": True}
    assert not (home / "bin" / "codex").exists()


def _doctor_output_without(fragment: str, *, extra: str = "") -> str:
    lines = [line for line in _DOCTOR_LINES if fragment not in line]
    if extra:
        lines.insert(-1, extra)
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize(
    ("doctor_output", "expected_error"),
    [
        pytest.param(
            _doctor_output_without(
                "canonical Booley host installation",
                extra="  ✓  MCP server exposes 17 MCP tool(s)",
            ),
            "host Doctor did not prove host prerequisites readiness",
            id="missing-host-prereq-even-with-legacy-mcp",
        ),
        pytest.param(
            _DOCTOR.replace(
                "  ✓  Host Bootstrap host-agent-cli:", "  !  Host Bootstrap host-agent-cli:"
            ),
            "host Doctor did not prove host prerequisites readiness",
            id="warn-host-agent-cli",
        ),
        pytest.param(
            _DOCTOR.replace("  ✓  Host Bootstrap docker:", "  ✗  Host Bootstrap docker:"),
            "host Doctor did not prove Docker daemon readiness",
            id="fail-docker",
        ),
        pytest.param(
            _doctor_output_without("image present"),
            "host Doctor did not prove Sandbox Image readiness",
            id="missing-image-present",
        ),
        pytest.param(
            _doctor_output_without("BOOLEY_CONTAINER=1"),
            "host Doctor did not prove Sandbox Image readiness",
            id="missing-runtime-marker",
        ),
        pytest.param(
            _doctor_output_without("valid host issuance"),
            "host Doctor did not prove Sandbox Issuance readiness",
            id="missing-issuance",
        ),
        pytest.param(
            _DOCTOR.replace("  ✗ failed     0", "  ✗ failed     1"),
            "host Doctor summary contains failures",
            id="nonzero-failed-count",
        ),
        pytest.param(
            "\n".join(f"\x1b[32m{line}\x1b[0m" for line in _DOCTOR_LINES[:-1])
            + "\n  ✓  MCP server exposes 17 MCP tool(s)\n\x1b[31m  ✗ failed     0\x1b[0m\n",
            None,
            id="ansi-and-legacy-mcp-tolerated",
        ),
    ],
)
def test_host_doctor_requires_host_docker_image_and_issuance_readiness(
    tmp_path: Path, doctor_output: str, expected_error: str | None
) -> None:
    fake = _fake_booley(tmp_path, doctor_output=doctor_output)
    if expected_error is not None:
        with pytest.raises(RuntimeError, match=re.escape(expected_error)):
            _validate(tmp_path, fake)
        return
    evidence = _validate(tmp_path, fake)
    assert [c["id"] for c in evidence["checks"][-5:]] == [
        "host-doctor.prerequisites",
        "host-doctor.docker",
        "host-doctor.sandbox-image",
        "host-doctor.sandbox-issuance",
        "host-doctor.summary",
    ]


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
    # The stub is removed even when the gate fails.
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


def test_no_failure_check_uses_the_closing_counts_row() -> None:
    echoed = "  ✗ failed     3\ntool log\n  ✗ failed     0\n"

    assert host_doctor.doctor_reports_no_failures(echoed) is True
    assert host_doctor.doctor_reports_no_failures("  ✗ failed     0\n  ✗ failed     2\n") is False
