from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from booley.harness.setup import project_git_hook_bundle as bundle_module
from booley.harness.setup.project_git_hook_bundle import BUNDLE_NAME, build_project_git_hook_bundle
from tests.subprocess_budget import run_bounded_child
from tests.time_budget import hang_guard_s


def test_bundle_is_deterministic_and_has_fixed_archive_metadata(
    source_copy: tuple[Path, tuple[tuple[str, Path], ...]],
) -> None:
    copy, _inventory = source_copy
    assert not (copy / "dev_support").exists()
    first = build_project_git_hook_bundle()
    second = build_project_git_hook_bundle()

    assert first.content == second.content
    assert first.sha256 == second.sha256 == hashlib.sha256(first.content).hexdigest()

    with zipfile.ZipFile(io.BytesIO(first.content)) as archive:
        names = archive.namelist()
        assert names == sorted(names)
        assert all(info.date_time == (1980, 1, 1, 0, 0, 0) for info in archive.infolist())
        assert all(info.external_attr >> 16 & 0o111 == 0 for info in archive.infolist())
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["members"] == names
        assert set(manifest["source_sha256"]) == {
            "boundary.py",
            "booley_commit_policy.py",
            "booley_commit_validation.py",
            "checkout_role.py",
            "run_command.py",
            "host_shell.py",
            "commit_msg_utils.py",
            "validate_commit_msg.py",
            "commit_msg_hook.py",
            "pre_push_hook.py",
        }


@pytest.fixture
def source_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[Path, tuple[tuple[str, Path], ...]]:
    """Copy the canonical sources under `tmp_path` and point the build at the copy."""
    # Private seam: the canonical sources are the installed package files; only
    # `_source_package_root` points the build at a copy.
    root = bundle_module._source_package_root()
    inventory = bundle_module._SOURCE_INVENTORY
    copy = tmp_path / "sources"
    for _name, relative in inventory:
        (copy / relative).parent.mkdir(parents=True, exist_ok=True)
        (copy / relative).write_bytes((root / relative).read_bytes())
    monkeypatch.setattr(bundle_module, "_source_package_root", lambda: copy)
    return copy, inventory


@pytest.mark.parametrize("newline", [b"\n", b"\r\n", b"\r"], ids=["lf", "crlf", "cr"])
def test_lf_and_crlf_canonical_sources_build_identical_bundles(
    source_copy: tuple[Path, tuple[tuple[str, Path], ...]], newline: bytes
) -> None:
    copy, inventory = source_copy
    expected = build_project_git_hook_bundle().content
    for _name, relative in inventory:
        lines = (copy / relative).read_bytes().replace(b"\r\n", b"\n").split(b"\n")
        (copy / relative).write_bytes(newline.join(lines))

    assert build_project_git_hook_bundle().content == expected


def test_bundle_runs_without_ambient_booley_package(tmp_path: Path) -> None:
    project = tmp_path / "project"
    managed = project / ".booley" / ".managed"
    managed.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    bundle = managed / BUNDLE_NAME
    bundle.write_bytes(build_project_git_hook_bundle().content)
    message = project / "message.txt"
    message.write_text("fix: clean message\n", encoding="utf-8")

    fake = tmp_path / "fake"
    (fake / "booley").mkdir(parents=True)
    (fake / "booley" / "__init__.py").write_text(
        "raise AssertionError('ambient package imported')\n", encoding="utf-8"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(fake)
    result = run_bounded_child(
        ["python3", "-I", "-S", str(bundle), "commit-msg", str(message)], cwd=project, env=env
    )

    assert result.returncode == 0, result.stderr
    assert message.read_text(encoding="utf-8") == "fix: clean message\n"


@pytest.mark.parametrize("argv", [["unknown"], []])
def test_launcher_rejects_missing_or_unknown_commands(tmp_path: Path, argv: list[str]) -> None:
    bundle = tmp_path / BUNDLE_NAME
    bundle.write_bytes(build_project_git_hook_bundle().content)

    result = run_bounded_child(["python3", "-I", "-S", str(bundle), *argv])

    assert result.returncode == 2
    assert "project-git-hooks.pyz" in result.stderr
    assert "expected commit-msg or pre-push" in result.stderr


def test_unreadable_canonical_source_aborts_build(
    source_copy: tuple[Path, tuple[tuple[str, Path], ...]],
) -> None:
    """A source path that cannot be read as a file gets the same clear error."""
    copy, inventory = source_copy
    (copy / inventory[0][1]).unlink()
    (copy / inventory[0][1]).mkdir()

    with pytest.raises(FileNotFoundError, match="canonical hook source"):
        build_project_git_hook_bundle()


@pytest.mark.parametrize("minimum", [False, True], ids=["current", "minimum-2.37.2"])
def test_bundled_hook_accepts_destination_history_and_blocks_new_identity(
    tmp_path: Path, minimum: bool
) -> None:
    env = _bundled_hook_environment(minimum)
    project = tmp_path / "project"
    project.mkdir()

    def git(*args: str) -> str:
        return _bundled_git(project, env, *args)

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Real Dev")
    git("config", "user.email", "dev@example.com")
    git("commit", "--allow-empty", "--no-verify", "-m", "fix(core): generated by claude")
    base = git("rev-parse", "HEAD")
    destination = tmp_path / "destination.git"
    git("clone", "--bare", str(project), str(destination))
    managed = project / ".booley" / ".managed"
    managed.mkdir(parents=True)
    (project / ".booley" / "booley.toml").write_text("[stealth]\nenabled = true\n")
    bundle = managed / BUNDLE_NAME
    bundle.write_bytes(build_project_git_hook_bundle().content)

    def push(sha: str) -> subprocess.CompletedProcess[str]:
        return _bundled_push(project, bundle, destination, env, sha)

    result = push(base)
    assert result.returncode == 0, result.stderr
    assert "destination advertisement unavailable" not in result.stderr
    git("commit", "--allow-empty", "--no-verify", "-m", "fix(core): claude fresh identity")
    result = push(git("rev-parse", "HEAD"))
    assert result.returncode == 1 and "banned terms: claude" in result.stderr
    empty = tmp_path / "empty.git"
    git("init", "--bare", str(empty))
    destination = empty
    assert push(base).returncode == 1
    git("checkout", "--orphan", "ordinary")
    git(
        "commit",
        "--allow-empty",
        "--no-verify",
        "-m",
        "fix(core): generated docker verification agent",
    )
    result = push(git("rev-parse", "HEAD"))
    assert result.returncode == 0, result.stderr


def _bundled_git(project: Path, env: dict[str, str], *args: str) -> str:
    return run_bounded_child(
        ["git", "-C", str(project), *args], env=env, check=True
    ).stdout.strip()


def _bundled_push(
    project: Path, bundle: Path, destination: Path, env: dict[str, str], sha: str
) -> subprocess.CompletedProcess[str]:
    # Kept on subprocess.run: needs stdin data (pre-push ref line)
    return subprocess.run(
        [sys.executable, "-I", "-S", str(bundle), "pre-push", "destination", str(destination)],
        input=f"refs/heads/main {sha} refs/heads/main {'0' * 40}\n",
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=hang_guard_s(),
    )


def _bundled_hook_environment(minimum):
    env = os.environ.copy()
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
    if minimum:
        executable = env.get("BOOLEY_TEST_MIN_GIT")
        if not executable:
            if env.get("BOOLEY_TEST_REQUIRE_MIN_GIT") == "1":
                pytest.fail("required minimum Git bundle executable absent")
            pytest.skip("optional bundled minimum Git execution needs BOOLEY_TEST_MIN_GIT")
        version = run_bounded_child([executable, "--version"], check=True)
        assert re.fullmatch(r"git version 2\.37\.2(?:\.windows\.\d+)?", version.stdout.strip())
        env["PATH"] = str(Path(executable).resolve().parent) + os.pathsep + env["PATH"]
    return env


def test_bundle_identifier_tiers_refresh_from_current_config(tmp_path):
    project = tmp_path / "project"
    directory = project / ".booley"
    directory.mkdir(parents=True)
    run_bounded_child(["git", "init", "-q", str(project)], check=True)
    bundle = directory / BUNDLE_NAME
    bundle.write_bytes(build_project_git_hook_bundle().content)
    config = directory / "booley.toml"
    message = project / "message.txt"
    original = "fix: booley_config BooleyRunner myquokkafile axi_agent reagent precursor\n"
    for setting, rejected in (
        ('banned_words = ["booley", "agent"]\nbanned_substrings = ["quokka"]', True),
        ("banned_words = []\nbanned_substrings = []", False),
    ):
        config.write_text("[stealth]\nenabled = true\n" + setting + "\n")
        message.write_text(original)
        result = run_bounded_child(
            ["python3", "-I", "-S", str(bundle), "commit-msg", str(message)], cwd=project
        )
        # The hook never rewrites the message, accepted or rejected.
        assert message.read_text() == original
        if rejected:
            assert result.returncode == 1
            for term in ("booley", "agent", "quokka"):
                assert f"'{term}' in the subject" in result.stderr
        else:
            assert result.returncode == 0, result.stderr
