"""Cases from ``test_agent_readiness.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from tests.ci.test_agent_readiness import (
    CHECK_KEYS,
    PREPARE_IDS,
    _linked,
    _receipt,
    _report,
    _shared_environment,
    _write_pinned,
    _write_receipt,
    checkout,  # noqa: F401  (fixture)
)
from tests.git_support import repository
from tests.subprocess_budget import SUBPROCESS_TIMEOUT_S, run_bounded_child
from tests.time_budget import hang_guard_s

from booley.core import file_lock
from booley.dev_support import agent_readiness as readiness

LAUNCHER = Path(__file__).parents[2] / ".github/scripts/agent_readiness.py"


def _bootstrap_module():
    path = Path(__file__).parents[2] / ".github/scripts/bootstrap_agent_tools.py"
    spec = importlib.util.spec_from_file_location("bootstrap_agent_tools", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_develop_reports_verification_commands(checkout, capsys):  # noqa: F811 -- shared fixture keeps its required name
    root = checkout.resolve()
    document = _report(capsys, "--phase", "develop")
    python = str(readiness.venv_python(Path(document["commands"][0]["argv"][-3])))
    scripts, report = root / ".github/scripts", readiness.coverage_xml_path(root)
    commands = {command["id"]: command for command in document["commands"]}
    assert " ".join(command["id"] for command in document["commands"]) == (
        "python.bootstrap-agent-tools readiness.rerun-develop ruff.ci-check "
        "ruff.ci-format pyright.ci-check markdown.line-length function-length.check "
        "patch-count.check architecture.dependency-contract pytest.broad coverage.changed-lines"
    )
    options = ["-n", "auto", "--maxprocesses=8", "--dist=loadscope"]
    if sys.platform != "win32":
        options.append(f"--basetemp={readiness.pytest_basetemp(root)}")
    coverage = ["--cov=booley", f"--cov-report=xml:{report}", "--cov-fail-under=0"]
    tool, launcher = [python, "-m"], [python, "-B"]
    expected = {
        "ruff.ci-check": [*tool, "ruff", "check", "."],
        "ruff.ci-format": [*tool, "ruff", "format", "--check", "."],
        # CI's bare `pyright` step, with imports resolved in the shared environment.
        "pyright.ci-check": [*tool, "pyright", "--pythonpath", python],
        "markdown.line-length": [*launcher, str(scripts / "markdown_line_length.py")],
        "function-length.check": [*launcher, str(scripts / "check_function_length.py")],
        "patch-count.check": [*launcher, str(scripts / "ci_patch_count.py"), "--repo", str(root)],
        "architecture.dependency-contract": [
            *tool,
            "pytest",
            "tests/architecture/test_source_dependency_contract.py",
            "-q",
        ],
        "pytest.broad": [
            *tool,
            "pytest",
            "tests/",
            "--test-profile",
            "python",
            *options,
            *coverage,
        ],
        # CI's changed-line gate reads the report the broad run wrote.
        "coverage.changed-lines": [
            *launcher,
            str(scripts / "changed_line_coverage.py"),
            "--coverage-xml",
            str(report),
        ],
    }
    handoff = {
        "ruff.ci-format",
        "pyright.ci-check",
        "patch-count.check",
        "architecture.dependency-contract",
        "coverage.changed-lines",
    }
    for identifier, argv in expected.items():
        required_at = "handoff" if identifier in handoff else "before-commit"
        if identifier == "pytest.broad":
            required_at = "optional-broad-verification"
        assert commands[identifier]["argv"] == argv, identifier
        assert commands[identifier]["required_at"] == required_at, identifier
        assert commands[identifier]["cwd"] == str(root), identifier
    assert commands["ruff.ci-check"]["purpose"] == "lint"
    assert commands["ruff.ci-format"]["purpose"] == "format"


def _run_launcher(*args: str) -> subprocess.CompletedProcess[str]:
    """Run the real launcher in this checkout with a neutral readiness environment."""
    environment = os.environ.copy()
    environment.pop("PYTHONDONTWRITEBYTECODE", None)
    environment.pop("BOOLEY_AGENT_GIT_WRITE_POLICY", None)
    return run_bounded_child(
        [sys.executable, str(LAUNCHER), *args],
        cwd=LAUNCHER.parents[2],
        env=environment,
        timeout=SUBPROCESS_TIMEOUT_S,
    )


def test_real_launcher_reports_current_check_ids():
    result = _run_launcher("--phase", "prepare", "--branch", "codex/contract-test", "--json")
    assert result.returncode in {0, 1}
    assert not result.stderr
    document = json.loads(result.stdout)
    assert (document["schema_version"], document["phase"]) == (1, "prepare")
    assert [check["id"] for check in document["checks"]] == PREPARE_IDS
    assert all(set(check) == CHECK_KEYS for check in document["checks"])


def test_worktrees_of_one_repository_share_the_tools_environment(
    checkout,  # noqa: F811 -- shared fixture keeps its required name
    tmp_path,
    monkeypatch,
    capsys,
):
    nested = checkout / "nested"
    nested.mkdir()
    other = repository(tmp_path / "other")
    _write_pinned(other)
    plain = tmp_path / "plain"
    plain.mkdir()
    _write_pinned(plain)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    def fingerprint(folder: Path) -> str:
        monkeypatch.chdir(folder)
        return _shared_environment(capsys)[1]

    # `--git-common-dir` prints `.git` in the primary checkout: it names the root, not the folder.
    primary = fingerprint(nested)
    assert fingerprint(_linked(checkout)) == primary
    assert fingerprint(other) != primary
    assert len(fingerprint(plain)) == 32  # no Git: the root is the identity


@pytest.mark.timeout(240)  # One real venv build.
@pytest.mark.parametrize("cleanup_fails", [False, True], ids=["cleaned", "in-use"])
def test_failed_build_leaves_neither_tree_nor_receipt(
    offline_bootstrap, tmp_path, monkeypatch, cleanup_fails
):
    next(tmp_path.glob("*.whl")).unlink()  # the real `pip install` now fails
    environment = tmp_path / "fp"
    if not cleanup_fails:
        _write_receipt(environment, _receipt(schema_version=1))  # a stale tree to replace
    if cleanup_fails:

        def rmtree_in_use(path):
            raise PermissionError(13, "in use", str(path))

        monkeypatch.setattr(offline_bootstrap.shutil, "rmtree", rmtree_in_use)
    with pytest.raises(subprocess.CalledProcessError) as raised:
        offline_bootstrap.main(["--environment", str(environment), "--fingerprint", "fp"])
    assert not (environment / "receipt.json").exists()
    if cleanup_fails:
        assert "partial agent-tools tree" in raised.value.__notes__[0]
    else:
        assert sorted(path.name for path in tmp_path.iterdir()) == [".fp.lock"]


def test_waiting_bootstrap_reuses_the_published_environment(
    offline_bootstrap, monkeypatch, tmp_path
):
    acquire, contended = file_lock.acquire_file_lock, threading.Event()

    def observed_acquire(handle, **kwargs):
        try:
            acquire(handle, **kwargs)
        except file_lock.LockContentionError:
            contended.set()
            raise

    # Patched only to observe contention: no public event says the waiter is blocked on the lock.
    monkeypatch.setattr(file_lock, "acquire_file_lock", observed_acquire)
    argv = ["--environment", str(tmp_path / "fp"), "--fingerprint", "fp"]
    lock = tmp_path / ".fp.lock"
    with ThreadPoolExecutor() as pool, lock.open("a+", encoding="utf-8") as first:
        acquire(first)
        second = pool.submit(offline_bootstrap.main, argv)
        assert contended.wait(hang_guard_s())
        _write_receipt(tmp_path / "fp")
        published = (tmp_path / "fp" / "receipt.json").read_text(encoding="utf-8")
        file_lock.release_file_lock(first)
        assert second.result(2 * hang_guard_s()) == 0
    # A rebuild would have rewritten the receipt.
    assert (tmp_path / "fp" / "receipt.json").read_text(encoding="utf-8") == published


def _console_script_wheel(directory: Path) -> Path:
    """Write an offline wheel whose only content is a ``demo-tool`` console script."""
    wheel = directory / "demo_tool-1.0-py3-none-any.whl"
    files = {
        "demo_tool.py": "def main():\n    print('demo-tool ran')\n",
        "demo_tool-1.0.dist-info/METADATA": "Metadata-Version: 2.1\nName: demo-tool\nVersion: 1.0\n",
        "demo_tool-1.0.dist-info/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
        "demo_tool-1.0.dist-info/entry_points.txt": "[console_scripts]\ndemo-tool = demo_tool:main\n",
    }
    record = "".join(f"{name},,\n" for name in files) + "demo_tool-1.0.dist-info/RECORD,,\n"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
        archive.writestr("demo_tool-1.0.dist-info/RECORD", record)
    return wheel


def _run_console_script(environment: Path) -> subprocess.CompletedProcess[str]:
    """Start ``demo-tool`` through its installed launcher, as PATH lookups do.

    A dangling direct shebang makes ``execve`` itself fail with ENOENT, while a
    ``/bin/sh`` trampoline (used for long paths) exits 127; both map to 127.
    """
    name = "demo-tool.exe" if sys.platform == "win32" else "demo-tool"
    launcher = str(readiness.venv_python(environment).with_name(name))
    try:
        return run_bounded_child([launcher], timeout=2 * hang_guard_s())
    except OSError as error:
        return subprocess.CompletedProcess((launcher,), 127, "", str(error))


@pytest.fixture
def offline_bootstrap(monkeypatch, tmp_path):
    """Make the bootstrap install one offline console-script wheel and no pins."""
    pytest.importorskip("ensurepip")
    wheel = _console_script_wheel(tmp_path)
    monkeypatch.setattr(readiness, "runner_pins", lambda _root: {})
    monkeypatch.setattr(
        readiness,
        "dependency_argv",
        lambda _root: ("install", "--no-index", "--disable-pip-version-check", str(wheel)),
    )
    return _bootstrap_module()


# Real venv + offline pip install. No Windows CI duration observed yet: these
# take 2-5 s on Linux; the budget assumes a Windows venv build is ~10x slower
# (tests/timeout_headroom.py sizing rule).
@pytest.mark.timeout(240)  # Two real venv builds.
def test_schema_one_receipt_is_rebuilt_with_working_console_scripts(offline_bootstrap, tmp_path):
    """Launchers once named a deleted staging interpreter (exit 127); schema 2 retires them."""
    environment = tmp_path / "agent-tools" / "fingerprint"
    receipt = environment / "receipt.json"
    argv = ["--environment", str(environment), "--fingerprint", "fingerprint"]
    assert offline_bootstrap.main(argv) == 0
    old = {**json.loads(receipt.read_text(encoding="utf-8")), "schema_version": 1}
    receipt.write_text(json.dumps(old), encoding="utf-8")
    (environment / "stale").touch()
    assert offline_bootstrap.main(argv) == 0

    result = _run_console_script(environment)
    assert (result.returncode, result.stdout.strip()) == (0, "demo-tool ran"), result.stderr
    assert not (environment / "stale").exists()
    assert readiness.validate_environment(
        environment, "fingerprint", readiness.venv_python(environment), {}
    )[0]
