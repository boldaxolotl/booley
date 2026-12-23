"""Resolution of the native (Rust) bwave binary: booley.runtime.paths.

The Sandbox image puts the native binary on PATH, and every caller that wants it
(FIFO streaming, coverage stats, internal queries, the MCP tool) resolves it through
`native_bwave_binary`, so `BOOLEY_BWAVE_BIN` and the candidate list win over PATH.
"""

from __future__ import annotations

import sys

import pytest

from booley.runtime import paths


def _bwave_name() -> str:
    return "bwave.exe" if sys.platform == "win32" else "bwave"


def _native(path):
    """A stand-in for the compiled binary (ELF magic, not a script)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x7fELF native bwave placeholder")
    path.chmod(0o755)  # shutil.which only sees executables
    return path


@pytest.fixture(autouse=True)
def _no_ambient_candidates(monkeypatch):
    """Isolate from the dev host's real cargo build / installed package data."""
    # Private: the real list names the checkout's cargo build and the image's static paths,
    # which a dev host may hold, so only a stated list makes the order observable.
    monkeypatch.setattr(paths, "_native_bwave_candidates", list)
    monkeypatch.delenv("BOOLEY_BWAVE_BIN", raising=False)


def test_candidate_wins_over_path(monkeypatch, tmp_path):
    """Package data (and friends) are checked before PATH — PATH is last resort."""
    native = _native(tmp_path / _bwave_name())
    path_dir = tmp_path / "bin"
    path_dir.mkdir()
    _native(path_dir / _bwave_name())
    # Private: a stated candidate list, as in the autouse fixture above.
    monkeypatch.setattr(paths, "_native_bwave_candidates", lambda: [native])
    monkeypatch.setenv("PATH", str(path_dir))

    assert paths.native_bwave_binary() == native


def test_path_native_is_accepted(monkeypatch, tmp_path):
    """A binary on PATH still counts: it is the Sandbox's own `bwave`."""
    path_dir = tmp_path / "bin"
    path_dir.mkdir()
    native = _native(path_dir / _bwave_name())
    monkeypatch.setenv("PATH", str(path_dir))

    assert paths.native_bwave_binary() == native


def test_windows_exe_on_path_is_accepted(monkeypatch, tmp_path):
    """A PATH hit on bwave.exe is the binary — accept it (Windows dev boxes)."""
    monkeypatch.setattr(sys, "platform", "win32")
    path_dir = tmp_path / "bin"
    path_dir.mkdir()
    exe = path_dir / "bwave.exe"
    exe.write_bytes(b"MZ")
    exe.chmod(0o755)
    monkeypatch.setattr(paths.shutil, "which", lambda _name: str(exe))

    assert paths.native_bwave_binary() == exe


def test_nothing_on_path_resolves_to_none(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))

    assert paths.native_bwave_binary() is None


def test_env_override_takes_precedence(monkeypatch, tmp_path):
    """BOOLEY_BWAVE_BIN is the escape hatch when resolution guesses wrong."""
    monkeypatch.undo()  # drop the autouse candidate stub; exercise the real list
    override = _native(tmp_path / _bwave_name())
    monkeypatch.setenv("BOOLEY_BWAVE_BIN", str(override))

    assert paths.native_bwave_binary() == override
