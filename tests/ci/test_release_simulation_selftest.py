from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from tests.git_support import git, repository
from tests.path_tool_fake import PathToolFake

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / ".github/scripts"))

from release_validation import simulation_selftest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="release container validation requires POSIX executables"
)

_GOOD = "[OK] sim self-test good case 'smoke' passes"
_BAD = "[OK] sim self-test bad case 'smoke + bad overlay' correctly graded a failure"
_FALSE_PASS = "[XX] sim self-test bad case 'smoke + bad overlay' FALSE-PASSED"
_CLEAN = "  ✗ failed     0"
_PROOF = f"{_GOOD}\n{_BAD}\n{_CLEAN}\n"
_EDA_TOOLS = ("verilator", "yosys", "iverilog", "sv2v")
_VALID_MCP_PAYLOAD = {
    "tools": ["bwave", "lint", "sim"],
    "errors": [],
    "logs_dir": "/work/.booley/job_logs/test",
    "logs_dir_ok": True,
    "logs_dir_writable": True,
}


def _booley(root: Path, output: str, returncode: int = 0) -> PathToolFake:
    (root / "bin").mkdir(exist_ok=True)
    fake = PathToolFake(root / "bin", "booley")
    words = ("doctor", "--deep", "--skip-agent-checks")
    fake.answer(*words, stdout=output, returncode=returncode)
    return fake


def _write_project_config(project: Path, *, synth_enabled: bool = False) -> None:
    booley_dir = project / ".booley"
    booley_dir.mkdir(parents=True, exist_ok=True)
    enabled = "true" if synth_enabled else "false"
    (booley_dir / "booley.toml").write_text(
        f"[flows.synth]\nenabled = {enabled}\n", encoding="utf-8", newline="\n"
    )


def _install_eda_fakes(
    bin_dir: Path, *, failing: str | None = None, omit: str | None = None
) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in _EDA_TOOLS:
        if name == omit:
            continue
        fake = PathToolFake(bin_dir, name)
        flag = "-V" if name in {"yosys", "iverilog"} else "--version"
        rc = 1 if name == failing else 0
        fake.answer(flag, stdout=f"{name} 1.0\n", stderr="boom\n" if rc else "", returncode=rc)


def _fake_python(
    root: Path, *, stdout: str, returncode: int = 0, stderr: str = ""
) -> PathToolFake:
    (root / "bin").mkdir(exist_ok=True)
    fake = PathToolFake(root / "bin", "python-probe")
    fake.answer("-m", "booley.mcp.probe", stdout=stdout, stderr=stderr, returncode=returncode)
    return fake


def test_main_guards_every_worktree_repository_and_records_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Doctor's prune guard also checks a standalone nested Booley Directory's repository (#915)."""
    project = repository(tmp_path / "project")
    booley_dir = repository(project / ".booley")
    _write_project_config(project, synth_enabled=False)
    eda_bin = tmp_path / "eda-bin"
    _install_eda_fakes(eda_bin)
    monkeypatch.setenv("PATH", f"{eda_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    src_path = str(ROOT / "src")
    existing_py = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv(
        "PYTHONPATH", f"{src_path}{os.pathsep}{existing_py}" if existing_py else src_path
    )
    # Reproduce docker-publish.yml's Sandbox env, /booley mount, and inherited exposure-narrowing.
    monkeypatch.setenv("BOOLEY_IN_SANDBOX", "1")
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    monkeypatch.setenv("BOOLEY_DIR", "/booley")
    monkeypatch.setenv("BOOLEY_LOGS_DIR", str(tmp_path / "external-logs"))
    monkeypatch.setenv("BOOLEY_MCP_TOOLS", "booley_status")
    monkeypatch.setenv("BOOLEY_NESTED_AGENT", "1")
    monkeypatch.setenv("BOOLEY_NESTED_MCP_TOOLS", "booley_status")
    monkeypatch.setenv("BOOLEY_COVERAGE_RECORD", "1")
    monkeypatch.setenv("BOOLEY_COVERAGE_PROJECT", "1")
    fake = _booley(tmp_path, _PROOF)
    evidence = tmp_path / "out" / "result.json"
    arguments = {
        "--project": project,
        "--booley": fake.executable,
        "--candidate-sha": "candidate-sha",
        "--image-digest": "sha256:image",
        "--evidence": evidence,
    }
    argv = ["simulation_selftest.py", *(str(word) for pair in arguments.items() for word in pair)]
    monkeypatch.setattr(sys, "argv", argv)

    assert simulation_selftest.main() == 0

    document = json.loads(evidence.read_text(encoding="utf-8"))
    assert document["candidate"] == {"sha": "candidate-sha", "image_digest": "sha256:image"}
    assert document["checks"] == [
        {"id": "sandbox.mcp-tools", "status": "pass"},
        {"id": "sandbox.eda-tools", "status": "pass"},
        {"id": "simulation-selftest.good", "status": "pass"},
        {"id": "simulation-selftest.bad-overlay", "status": "pass"},
        {"id": "doctor.summary", "status": "pass"},
    ]
    assert {"bwave", "lint", "sim", "booley_status", "booley_poll"} <= set(document["mcp_tools"])
    assert document["eda_tools"] == list(_EDA_TOOLS)
    assert [call.args for call in fake.calls()] == [["doctor", "--deep", "--skip-agent-checks"]]
    for guarded in (project, booley_dir):
        value = git(guarded, "config", "--local", "--get", "gc.worktreePruneExpire")
        assert value == "never", guarded


@pytest.mark.parametrize(
    ("output", "returncode", "message"),
    [
        pytest.param(
            f"{_GOOD}\n{_FALSE_PASS}\n  ✗ failed     1\n",
            0,
            "bad runtime overlay",
            id="bad-overlay-false-passed",
        ),
        pytest.param(f"{_BAD}\n{_CLEAN}\n", 0, "good Simulation self-test", id="no-good-case"),
        pytest.param(
            f"{_GOOD}\n{_BAD}\n  ✗ failed     1\n",
            0,
            "summary contains failures",
            id="failed-count",
        ),
        pytest.param(_PROOF, 1, "deep Doctor failed", id="doctor-exits-nonzero"),
    ],
)
def test_validate_refuses_doctor_output_without_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str, returncode: int, message: str
) -> None:
    _write_project_config(tmp_path, synth_enabled=False)
    eda_bin = tmp_path / "eda-bin"
    _install_eda_fakes(eda_bin)
    monkeypatch.setenv("PATH", f"{eda_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    fake = _booley(tmp_path, output, returncode)
    py_fake = _fake_python(tmp_path, stdout=json.dumps(_VALID_MCP_PAYLOAD) + "\n")

    with pytest.raises(RuntimeError, match=message):
        simulation_selftest.validate(
            project=tmp_path,
            booley=fake.executable,
            candidate_sha="candidate-sha",
            image_digest="sha256:image",
            python=py_fake.executable,
        )


def _mcp_json(**overrides: object) -> str:
    payload = {**_VALID_MCP_PAYLOAD, **overrides}
    return json.dumps({k: v for k, v in payload.items() if v is not _OMIT}) + "\n"


_OMIT = object()


@pytest.mark.parametrize(
    ("probe_stdout", "probe_rc", "synth_enabled", "failing_eda", "omit_eda", "message"),
    [
        pytest.param("", 1, False, None, None, "in-Sandbox MCP probe failed", id="mcp-nonzero"),
        pytest.param("not-json\n", 0, False, None, None, "invalid JSON", id="mcp-invalid-json"),
        pytest.param(
            _mcp_json(errors=["broken tool"]),
            0,
            False,
            None,
            None,
            "discovery errors",
            id="mcp-errors",
        ),
        pytest.param(
            _mcp_json(logs_dir_writable=False),
            0,
            False,
            None,
            None,
            "unwritable or invalid logs_dir",
            id="mcp-unwritable-logs",
        ),
        pytest.param(
            _mcp_json(logs_dir_writable=_OMIT),
            0,
            False,
            None,
            None,
            "unwritable or invalid logs_dir",
            id="mcp-missing-logs-writable",
        ),
        pytest.param(
            _mcp_json(),
            0,
            True,
            None,
            None,
            r"missing required MCP tool\(s\): synth",
            id="mcp-missing-enabled-synth",
        ),
        pytest.param(
            _mcp_json(),
            0,
            False,
            None,
            "verilator",
            "EDA tool check failed for verilator",
            id="eda-missing-verilator",
        ),
        pytest.param(
            _mcp_json(),
            0,
            False,
            "yosys",
            None,
            "EDA tool check failed for yosys",
            id="eda-failing-yosys",
        ),
    ],
)
def test_validate_enforces_in_sandbox_mcp_and_eda_readiness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    probe_stdout: str,
    probe_rc: int,
    synth_enabled: bool,
    failing_eda: str | None,
    omit_eda: str | None,
    message: str,
) -> None:
    _write_project_config(tmp_path, synth_enabled=synth_enabled)
    eda_bin = tmp_path / "eda-bin"
    _install_eda_fakes(eda_bin, failing=failing_eda, omit=omit_eda)
    monkeypatch.setenv("PATH", str(eda_bin))
    fake = _booley(tmp_path, _PROOF)
    py_fake = _fake_python(tmp_path, stdout=probe_stdout, returncode=probe_rc)

    with pytest.raises(RuntimeError, match=message):
        simulation_selftest.validate(
            project=tmp_path,
            booley=fake.executable,
            candidate_sha="candidate-sha",
            image_digest="sha256:image",
            python=py_fake.executable,
        )
