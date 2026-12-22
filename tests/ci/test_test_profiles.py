"""Profile prerequisites and fail-fast pytest controller contracts."""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import ModuleType

import pytest
from tests.subprocess_budget import run_nested_pytest
from tests.time_budget import hang_guard_s

ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS_DIR = ROOT / ".github" / "scripts"


def _profiles() -> ModuleType:
    scripts = str(_SCRIPTS_DIR)
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    return importlib.import_module("test_profiles")


def test_native_path_is_checkout_local_and_platform_specific(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profiles = _profiles()
    monkeypatch.setenv("BOOLEY_BWAVE_BIN", str(tmp_path / "override"))
    monkeypatch.setattr(profiles.sys, "platform", "win32")
    assert (
        profiles.native_test_binary(tmp_path)
        == tmp_path.resolve() / "crates/bwave/target/debug/bwave.exe"
    )


def test_release_and_override_do_not_satisfy_debug_prerequisite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profiles = _profiles()
    release = tmp_path / "crates/bwave/target/release/bwave"
    release.parent.mkdir(parents=True)
    release.write_bytes(b"release")
    monkeypatch.setenv("BOOLEY_BWAVE_BIN", str(release))
    assert profiles.native_test_problem(tmp_path) == "native B-Wave debug binary is missing"


def _run_suite(
    tmp_path: Path,
    options: list[str],
    *,
    preflight_ready: bool = False,
    native_body: str = "pytest.skip('missing prerequisite')",
    seed_fallback: bool = False,
) -> subprocess.CompletedProcess[str]:
    suite = tmp_path / "tests"
    suite.mkdir()
    source = (ROOT / "tests/conftest.py").read_text()
    if preflight_ready:
        source += "\nimport test_profiles\ntest_profiles.native_test_problem = lambda root: None\n"
    if seed_fallback:
        source += (
            "\nfrom booley.runtime import paths\n"
            "_fallback = Path(__file__).parent / 'fallback-bwave'\n"
            "_fallback.write_bytes(b'controlled native fallback')\n"
            "paths._native_bwave_candidates = lambda: [_fallback]\n"
            "from booley.bwave import native_query\n"
        )
    (suite / "conftest.py").write_text(source)
    (suite / "test_sample.py").write_text(
        "import pytest\n"
        "def test_python() -> None: pass\n"
        "@pytest.mark.native_bwave\n"
        f"def test_native() -> None:\n{textwrap.indent(native_body, '    ')}\n"
    )
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    native_bwave: native integration\n"
    )
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), str(_SCRIPTS_DIR), str(ROOT)])
    return run_nested_pytest(
        [str(suite), "-q", f"--basetemp={tmp_path / 'pytest-temp'}", *options],
        cwd=tmp_path,
        env=env,
    )


def test_full_profile_fails_before_xdist_workers_start(tmp_path: Path) -> None:
    result = _run_suite(tmp_path, ["--test-profile", "full", "-n", "2"])
    assert result.returncode == pytest.ExitCode.USAGE_ERROR
    assert "native B-Wave debug binary is missing" in result.stderr
    assert "cargo build --locked" in result.stderr
    assert "bringing up nodes" not in result.stdout
    assert "passed" not in result.stdout


@pytest.mark.parametrize(
    "options",
    [
        ["-m", "not native_bwave"],
        ["-k", "python"],
        ["--deselect", "tests/test_sample.py::test_native"],
        ["--sw-skip"],
        ["--sw-reset"],
    ],
)
def test_full_profile_rejects_partial_selection(tmp_path: Path, options: list[str]) -> None:
    result = _run_suite(tmp_path, ["--test-profile", "full", *options], preflight_ready=True)
    assert result.returncode == pytest.ExitCode.USAGE_ERROR
    assert "complete tests/ suite without filters" in result.stderr


@pytest.mark.parametrize("consumer", ["runtime", "cached_cli", "child_cli"])
def test_native_test_fixture_refuses_runtime_fallback(tmp_path: Path, consumer: str) -> None:
    bodies = {
        "runtime": "from booley.runtime import paths\nassert paths.native_bwave_binary() is None",
        "cached_cli": (
            "from booley.bwave import native_query\n"
            "with pytest.raises(FileNotFoundError, match='native B-Wave debug binary is missing'):\n"
            "    native_query.native_bwave_binary()"
        ),
        "child_cli": (
            "import os, subprocess, sys\nfrom pathlib import Path\n"
            'script = "import sys; from pathlib import Path; from booley.runtime import paths; '
            "fallback=Path(sys.argv.pop(1)); paths._native_bwave_candidates=lambda:[fallback]; "
            'from tests.bwave.native_binary import main; main()"\n'
            "result = subprocess.run([sys.executable, '-c', script, "
            "str(Path(__file__).with_name('fallback-bwave')), os.environ['BOOLEY_BWAVE_BIN'], "
            "'query', 'build', 'missing.vcd'], env={**os.environ, 'BOOLEY_CONTAINER': '1'}, "
            f"capture_output=True, text=True, timeout={hang_guard_s()}, check=False)\n"
            "assert result.returncode != 0\n"
            "assert 'native B-Wave debug binary is missing' in result.stderr\n"
            "assert 'building from' not in result.stderr"
        ),
    }
    result = _run_suite(tmp_path, [], native_body=bodies[consumer], seed_fallback=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 passed" in result.stdout
