"""The former mounts of a Sandbox: ``record_former_mount`` and ``recorded_former_mounts``."""

from __future__ import annotations

import json
from pathlib import Path, PureWindowsPath

import pytest

from booley.runtime import mount_history


def _history(source: Path, mounts: list[str]) -> None:
    path = source / mount_history.MOUNT_HISTORY
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(json.dumps({"schema": 1, "mounts": mounts}).encode("utf-8"))


def _spec_bytes(mount: str) -> bytes:
    return json.dumps({"remoteEnv": {"BOOLEY_DIR": mount}}).encode("utf-8")


@pytest.mark.parametrize(
    ("history", "spec_mount", "expected"),
    [
        pytest.param(
            ["/older"], "/former-mount", ("/older", "/former-mount"), id="history-and-spec"
        ),
        pytest.param(
            ["/older", "/former-mount"],
            "/former-mount",
            ("/older", "/former-mount"),
            id="already-recorded",
        ),
        pytest.param(None, "/booley", (), id="current-mount"),
        pytest.param(None, None, (), id="nothing"),
    ],
)
def test_recorded_former_mounts(
    tmp_path: Path, history: list[str] | None, spec_mount: str | None, expected: tuple[str, ...]
) -> None:
    spec = tmp_path / "devcontainer.json"
    if history is not None:
        _history(tmp_path, history)
    if spec_mount is not None:
        spec.write_bytes(_spec_bytes(spec_mount))

    assert mount_history.recorded_former_mounts(tmp_path, spec) == expected


def test_unreadable_spec_is_a_history_error(tmp_path: Path) -> None:
    with pytest.raises(mount_history.MountHistoryError, match="cannot read"):
        mount_history.recorded_former_mounts(tmp_path, tmp_path)


def test_posix_former_mount_is_usable_on_a_windows_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The host OS flavor of `Path`: what a Windows host changes about the usability check.
    monkeypatch.setattr(mount_history, "Path", PureWindowsPath)
    spec = tmp_path / "devcontainer.json"

    mount_history.record_former_mount(tmp_path, _spec_bytes("/former-mount"), "/booley", spec)

    assert mount_history.recorded_former_mounts(tmp_path, spec) == ("/former-mount",)
    with pytest.raises(mount_history.MountHistoryError, match="unusable"):
        mount_history.record_former_mount(tmp_path, _spec_bytes("/work/x"), "/booley", spec)
