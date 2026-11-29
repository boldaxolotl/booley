"""`booley session down --project` still stops a Session whose Project directory is gone."""

from __future__ import annotations

import os
import re
import shlex
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from booley.runtime import session_admission
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.harness.session_docker_fake import isolate_session_cli, run_cli


def install_docker_fake(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeDocker:
    """A Docker host with no Sandbox; the Standalone Job probe finds no running Job."""
    isolate_session_cli(monkeypatch, tmp_path)
    docker = install_fake_docker(tmp_path / "docker", monkeypatch, {}, images={})
    docker.answer("exec", "python3", stdout='{"running": [], "unreadable": []}')
    return docker


def start_deleted_session(docker: FakeDocker, root: Path) -> str:
    """Start a fake Session for *root*, then delete the Project directory."""
    root.mkdir()
    name = docker.add_headless_session(root)
    shutil.rmtree(root)
    return name


def test_session_down_removes_session_of_deleted_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = install_docker_fake(monkeypatch, tmp_path)
    root = tmp_path / "proj"
    name = start_deleted_session(fake, root)

    for selector in ("--project", "-C"):
        fake.add_headless_session(root)  # the directory is gone; the identity is its path
        fake.forget_calls()
        assert run_cli(monkeypatch, ["session", "down", selector, str(root)]) == 0
        assert ["rm", "-f", f"id-{name}"] in fake.calls, selector
        assert name not in fake.containers
        assert f"removed {name}" in capsys.readouterr().out
        assert any(call[0] == "exec" for call in fake.calls), "the probe sees the Sandbox"


def test_session_down_absolute_path_without_session_reports_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = install_docker_fake(monkeypatch, tmp_path)

    code = run_cli(monkeypatch, ["session", "down", "--project", str(tmp_path / "never-existed")])

    assert code == 0
    assert "no Sandbox container for this Project" in capsys.readouterr().out
    assert not any(call[0] in {"stop", "rm"} for call in fake.calls)


def test_session_down_still_rejects_missing_relative_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = install_docker_fake(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)

    code = run_cli(monkeypatch, ["session", "down", "--project", "gone"])

    assert code == 2
    assert "Project path must be an existing directory: gone" in capsys.readouterr().err
    assert fake.calls == []


def _down_hint(message: str) -> list[str]:
    """Extract the `booley session down ...` argv a hint message recommends."""
    commands = re.findall(r"`([^`]*booley session down[^`]*)`", message)
    assert commands, message
    return shlex.split(commands[0])[1:]


def _capacity_refusal(tmp_path: Path, root: Path) -> str:
    """The refusal a second Project gets while *root*'s Session fills the host's one slot."""
    config = tmp_path / "xdg-config" / "booley"
    for private in (config.parent, config):  # the claim store refuses a looser ancestor
        private.mkdir(exist_ok=True)
        private.chmod(0o700)
    (config / "config.toml").write_text("[sandbox]\nmax_sessions = 1\n", encoding="utf-8")
    other = tmp_path / "other-project"
    other.mkdir(exist_ok=True)
    with pytest.raises(session_admission.AdmissionError) as refused:
        session_admission.admit_start(other, target_name="other")
    assert str(root.resolve()) in str(refused.value)
    return str(refused.value)


@pytest.mark.skipif(os.name == "nt", reason="hint quoting is PowerShell there")
def test_every_session_down_hint_works_for_deleted_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = install_docker_fake(monkeypatch, tmp_path)

    def sandbox(_root: Path) -> session_admission.Sandbox:
        (item,) = session_admission.running_sandboxes()
        return item

    builders: dict[str, Callable[[Path], str]] = {
        "recreate remedy": lambda root: session_admission.recreate_remedy(sandbox(root)),
        "capacity refusal": lambda root: _capacity_refusal(tmp_path, root),
        # Private: its public callers raise it only for a Sandbox whose identity disagrees,
        # and `session down` for that Project refuses the same Sandbox, so no public call
        # yields this hint for a Session the round trip can remove.
        "identity recovery": lambda root: session_admission._identity_recovery(
            sandbox(root), str(root.resolve())
        ),
    }
    for label, build in builders.items():
        root = tmp_path / label.replace(" ", "-")
        name = start_deleted_session(fake, root)
        hint = build(root)

        assert run_cli(monkeypatch, _down_hint(hint)) == 0, label
        assert ["rm", "-f", f"id-{name}"] in fake.calls, label
        assert not fake.containers, label
