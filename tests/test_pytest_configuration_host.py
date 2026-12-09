"""Cases from ``test_pytest_configuration.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import ntpath
import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

from tests.subprocess_budget import run_nested_pytest
from tests.test_pytest_configuration import REPOSITORY_ROOT, _named_step, _test_workflow, _workflow


def _suite_config(pytestconfig: pytest.Config):
    config_path = Path(__file__).with_name("conftest.py")
    return next(
        plugin
        for plugin in pytestconfig.pluginmanager.get_plugins()
        if Path(getattr(plugin, "__file__", "")) == config_path
    )


def test_claude_sdk_floor_owns_windows_launcher_safety() -> None:
    project = tomllib.loads((REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert "claude-agent-sdk>=0.2.140" in project["project"]["dependencies"]


def test_windows_worker_temp_shares_workspace_drive(monkeypatch, pytestconfig) -> None:
    """FuseSoC cannot relativize a temp core across Windows drive letters."""
    suite_config = _suite_config(pytestconfig)
    workspace = Path("D:/workspace")
    monkeypatch.delenv("RUNNER_TEMP", raising=False)
    monkeypatch.setattr(suite_config.sys, "platform", "win32")
    monkeypatch.setattr(suite_config.tempfile, "tempdir", "C:/system-temp")
    monkeypatch.setattr(suite_config.Path, "cwd", lambda: workspace)

    worker_temp = suite_config._xdist_worker_temp_base()

    ntpath.relpath(str(worker_temp / "project.core"), str(workspace / "build"))


def test_windows_headroom_only_warns() -> None:
    """Windows CI reports headroom drift; only the per-test timeout fails a test."""
    pytest_steps = [
        (str(job.get("runs-on", "")), f"{step['run']} {step.get('env', {})}")
        for name in ("test.yml", "full-python-matrix.yml")
        for job in _workflow(name)["jobs"].values()
        for step in job.get("steps", [])
        if re.search(r"\bpytest\s", step.get("run", ""))
    ]
    windows = [text for runner, text in pytest_steps if not runner.startswith("ubuntu")]
    assert windows
    assert all("--timeout-headroom-warn=0.5" in text for text in windows)
    assert not [text for _, text in pytest_steps if "--timeout-headroom=" in text]


def test_windows_shards_are_exactly_verified() -> None:
    from ci_changes import DEFAULT_WINDOWS_SHARD_COUNT  # pyright: ignore[reportMissingImports]

    workflow = _test_workflow()
    jobs = workflow["jobs"]
    test_verify_steps = jobs["test-verify"]["steps"]
    test_verify_download = next(
        step for step in test_verify_steps if "pattern" in step.get("with", {})
    )
    test_verifier = "\n".join(str(step) for step in test_verify_steps).replace("\n", " ")

    assert test_verify_download["with"]["pattern"] == "shard-windows-*"
    assert '--group windows --shard-count "${WINDOWS_SHARD_COUNT}"' in test_verifier
    assert "--group coverage" not in test_verifier
    verify_step = next(
        step
        for step in test_verify_steps
        if step.get("name") == "Prove every sharded test ran exactly once"
    )
    fallback = f"${{{{ inputs.windows_shard_count || '{DEFAULT_WINDOWS_SHARD_COUNT}' }}}}"
    assert verify_step["env"]["WINDOWS_SHARD_COUNT"] == fallback
    assert fallback in _named_step(jobs["changes"], "Classify changed paths")["run"]
    # PyYAML reads the `on:` key as the boolean True.
    dispatch = workflow[True]["workflow_dispatch"]["inputs"]["windows_shard_count"]
    assert dispatch["default"] == str(DEFAULT_WINDOWS_SHARD_COUNT)
    assert dispatch["default"] in dispatch["options"]


@pytest.mark.parametrize(
    ("options", "environment_timeout", "expected"),
    [
        ([], None, "120s"),
        (["--timeout=0"], None, "0.0s"),
        (["--timeout=600"], None, "600.0s"),
        (["-o", "timeout=0"], None, "0.0s"),
        (["-o", "timeout=900"], None, "900.0s"),
        ([], "0", "0.0s"),
        ([], "600", "600.0s"),
        (["--timeout=60", "-o", "timeout=900"], "600", "60.0s"),
    ],
)
def test_suite_default_timeout_preserves_explicit_settings(
    options: list[str], environment_timeout: str | None, expected: str
) -> None:
    """The 120 s fallback must preserve explicit CLI, environment, and ini settings."""
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("PYTEST_") and name != "BOOLEY_TEST_TIME_SCALE"
    }
    if environment_timeout is not None:
        environment["PYTEST_TIMEOUT"] = environment_timeout
    result = run_nested_pytest(
        [
            "--collect-only",
            "-p",
            "no:cacheprovider",
            "tests/test_timeout_headroom.py::test_guard_is_off_without_the_option",
            *options,
        ],
        cwd=REPOSITORY_ROOT,
        env=environment,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    if expected == "0.0s":
        assert "\ntimeout:" not in result.stdout
    else:
        assert f"\ntimeout: {expected}\n" in result.stdout


def _collect_with_time_scale(scale: str, *options: str) -> subprocess.CompletedProcess[str]:
    """Start a nested collect-only session under *scale*, ignoring the outer environment."""
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("PYTEST_") and name != "BOOLEY_TEST_TIME_SCALE"
    }
    environment["BOOLEY_TEST_TIME_SCALE"] = scale
    return run_nested_pytest(
        [
            "--collect-only",
            "-p",
            "no:cacheprovider",
            "tests/test_timeout_headroom.py::test_guard_is_off_without_the_option",
            *options,
        ],
        cwd=REPOSITORY_ROOT,
        env=environment,
    )


@pytest.mark.parametrize(
    ("scale", "options", "returncode", "expected"),
    [
        pytest.param(
            "abc",
            [],
            4,
            "BOOLEY_TEST_TIME_SCALE='abc' is not a positive finite number",
            id="invalid-scale",
        ),
        pytest.param(
            "2",
            ["--timeout=60"],
            4,
            "--timeout=60 is below twice the hang guard (60 s",
            id="timeout-below-hang-guard",
        ),
        pytest.param(
            "0.01",
            ["--timeout=30"],
            4,
            "--timeout=30 is below",
            id="fractional-scale-keeps-60s-floor",
        ),
        pytest.param(
            "2", ["--help", "--timeout=60"], 0, "--timeout-headroom", id="help-is-never-refused"
        ),
    ],
)
def test_session_refuses_an_unsafe_time_budget(
    scale: str, options: list[str], returncode: int, expected: str
) -> None:
    """A session whose per-test limit cannot outlast the hang guard fails at startup."""
    result = _collect_with_time_scale(scale, *options)

    assert result.returncode == returncode, result.stdout + result.stderr
    assert expected in result.stdout + result.stderr


def test_scaled_session_default_timeout() -> None:
    """The default per-test limit rises to the minimum instead of refusing itself."""
    result = _collect_with_time_scale("3")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "\ntimeout: 180s\n" in result.stdout


def test_suite_resolves_failed_tmp_path_retention(pytestconfig: pytest.Config) -> None:
    """The running session keeps `tmp_path` only for failing tests.

    Catches a higher-precedence ini file (`pytest.ini`, `tox.ini`) shadowing the
    `pyproject.toml` setting, which a TOML-only assertion would miss.
    """
    assert pytestconfig.getini("tmp_path_retention_policy") == "failed"


def test_explicit_basetemp_keeps_only_failing_tmp_path(tmp_path: Path) -> None:
    """With an explicit `--basetemp`, a passing test's directory is removed."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "test_inner.py").write_bytes(
        b"def test_passes(tmp_path):\n"
        b"    (tmp_path / 'out.txt').write_text('x')\n"
        b"\n"
        b"def test_fails(tmp_path):\n"
        b"    (tmp_path / 'out.txt').write_text('x')\n"
        b"    assert False\n"
    )
    basetemp = tmp_path / "inner-basetemp"
    environment = {
        name: value
        for name, value in os.environ.items()
        if name != "PYTEST_ADDOPTS" and not name.startswith("PYTEST_XDIST_")
    }
    result = run_nested_pytest(
        [
            "-q",
            "-c",
            str(REPOSITORY_ROOT / "pyproject.toml"),
            "--rootdir",
            str(project),
            "-p",
            "no:cacheprovider",
            "-p",
            "no:xdist",
            f"--basetemp={basetemp}",
            "test_inner.py",
        ],
        cwd=project,
        env=environment,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "1 failed, 1 passed" in output, output
    # pytest's `*current` convenience links are platform-dependent; ignore them.
    kept = sorted(entry.name for entry in basetemp.iterdir() if not entry.is_symlink())
    assert kept == ["test_fails0"], output
    assert (basetemp / "test_fails0" / "out.txt").exists()


def test_issuance_journal_store_resolves_under_the_test_tmp_path(tmp_path: Path) -> None:
    from booley.runtime import session

    journal = session.journal_store().path(str((tmp_path / "project").resolve()))
    assert journal.is_relative_to(tmp_path)
    assert not journal.is_relative_to(Path.home() / ".config")
