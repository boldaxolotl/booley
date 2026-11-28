"""Discovery of installed VS Code-family editors."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from booley.config import editor as editor_config


def _host(monkeypatch, tmp_path: Path, platform: str) -> Path:
    """Make *tmp_path* the home and local application data of a *platform* host."""
    monkeypatch.setattr(editor_config.sys, "platform", platform)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    return tmp_path


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    return path


@pytest.mark.skipif(sys.platform == "darwin", reason="a macOS host's /Applications is searched")
def test_install_resolution_requires_the_application_executable(tmp_path, monkeypatch):
    application = _host(monkeypatch, tmp_path, "darwin") / "Applications" / "Cursor.app"
    application.mkdir(parents=True)
    assert editor_config.resolve_editor_install() is None

    _touch(application / "Contents" / "MacOS" / "Cursor")
    assert editor_config.resolve_editor_install() == application


@pytest.mark.skipif(sys.platform == "darwin", reason="a macOS host's /Applications is searched")
def test_system_applications_precede_user_applications(tmp_path, monkeypatch):
    home = _host(monkeypatch, tmp_path, "darwin")
    _touch(home / "Applications/Cursor.app/Contents/MacOS/Cursor")
    application = Path("/Applications/Cursor.app")
    executable = application / "Contents" / "MacOS" / "Cursor"
    is_file = Path.is_file
    # A test cannot install under the real /Applications, so the filesystem answers for it.
    monkeypatch.setattr(Path, "is_file", lambda path: path == executable or is_file(path))

    assert editor_config.resolve_editor_install() == application


_CODE = Path("Programs/Microsoft VS Code/Code.exe")
_CODE_CLI = Path("Programs/Microsoft VS Code/bin/code.cmd")


@pytest.mark.skipif(sys.platform == "darwin", reason="a macOS host's /Applications is searched")
@pytest.mark.parametrize(
    ("platform", "installed", "on_path", "expected"),
    [
        pytest.param("linux", [], {"code": "/opt/bin/code"}, "/opt/bin/code", id="path-command"),
        pytest.param("win32", [_CODE, _CODE_CLI], {}, _CODE_CLI, id="native-cli"),
        pytest.param(
            "win32",
            [_CODE, _CODE_CLI],
            {"cursor": "/opt/bin/cursor"},
            _CODE_CLI,
            id="native-first",
        ),
        pytest.param("win32", [_CODE], {"cursor": "/opt/bin/cursor"}, None, id="no-fall-through"),
        pytest.param(
            "darwin",
            [Path("Applications/Visual Studio Code.app/Contents/MacOS/Electron")],
            {},
            None,
            id="no-macos-cli",
        ),
    ],
)
def test_management_command_comes_from_the_highest_priority_installed_editor(
    tmp_path, monkeypatch, platform, installed, on_path, expected
):
    home = _host(monkeypatch, tmp_path, platform)
    for relative in installed:
        _touch(home / relative)

    command = editor_config.resolve_editor_management_command(on_path.get)

    assert command == (str(home / expected) if isinstance(expected, Path) else expected)
