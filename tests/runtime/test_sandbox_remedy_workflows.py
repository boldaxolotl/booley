"""Sandbox remedies name the documented apply workflow for the Sandbox's owner (#4182)."""

from __future__ import annotations

import contextlib
import ntpath
import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.booley_checkouts_support import committed_linked_worktree, isolate_git
from tests.conftest import require_symlinks
from tests.fake_docker_executable import install_fake_docker
from tests.sandbox_venue_fake import place

from booley.core import host_shell
from booley.runtime import sandbox_apply, session_admission, session_issuance, session_runtime
from booley.runtime.project_image import project_image_name
from booley.runtime.runtime_context import RuntimeLocation

HEADLESS_REFRESH = "run `booley session refresh` on the host"
HEADLESS_RESEED = (
    "run `booley session down`, `booley init --seed`, and `booley session up` on the host"
)
EXTERNAL = "rebuild/pull the selected external image, then "
DOC = "https://booley.dev/docs/sandbox/#applying-sandbox-changes"
UNKNOWN_MANAGED = f"{HEADLESS_REFRESH}; with your own image, follow the steps in {DOC}"

_OWN_IMAGE = "registry.example/own:1"
_PATH_WITH_GIT = os.environ.get("PATH", "")


def _write_image(root: Path, image: str | None) -> None:
    booley = root / ".booley"
    booley.mkdir(exist_ok=True)
    text = f'[sandbox]\nimage = "{image}"\n' if image else ""
    (booley / "booley.toml").write_bytes(text.encode())


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Host-side remedy for a Project without an issuance stamp, on the shared Docker CLI fake."""
    root = tmp_path / "Proj"
    root.mkdir()
    place(monkeypatch, RuntimeLocation.HOST)
    docker = install_fake_docker(tmp_path / "docker-bin", monkeypatch, {}, images={})
    return SimpleNamespace(root=root, docker=docker)


def _misname_stamp(monkeypatch: pytest.MonkeyPatch, root: Path) -> Path:
    """Leave a stamp named by the old case-folding rule; return its path."""
    monkeypatch.setattr(os.path, "normcase", ntpath.normcase)
    store = session_issuance.stamp_store()
    old = store.paths(str(root.resolve()))[1]
    store.private.ensure_directory()
    old.write_bytes(b"{}")
    return old


@pytest.mark.parametrize(
    ("external", "expected", "linked"),
    [
        pytest.param(False, HEADLESS_REFRESH, False, id="managed"),
        pytest.param(True, EXTERNAL + HEADLESS_RESEED, False, id="own-image"),
        pytest.param(False, HEADLESS_REFRESH, True, id="linked-managed"),
        pytest.param(True, EXTERNAL + HEADLESS_RESEED, True, id="linked-own-image"),
    ],
)
def test_sandbox_remedy_names_owner_workflow(
    host: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    external: bool,
    expected: str,
    linked: bool,
) -> None:
    _write_image(host.root, _OWN_IMAGE if external else None)
    checkout = None
    if linked:
        isolate_git(tmp_path, monkeypatch)
        checkout = committed_linked_worktree(
            host.root, tmp_path / "thread", monkeypatch, _PATH_WITH_GIT
        )
        scope = f" --project {host_shell.quote_arg(str(host.root.resolve()))}`"
        expected = expected.replace("`booley init --seed`", f"`booley init --seed{scope}")

    remedy = session_runtime.sandbox_remedy(host.root, checkout=checkout)

    assert remedy == expected
    assert host.docker.calls == []
    assert "VS Code" not in remedy
    assert "headless," not in remedy


@pytest.mark.parametrize("stamp", ["corrupt", "misnamed"])
def test_an_unusable_stamp_needs_the_reseed_steps(
    host: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, stamp: str
) -> None:
    prefix = ""
    if stamp == "misnamed":
        prefix = f"remove {_misname_stamp(monkeypatch, host.root)}, then "
    else:
        session_issuance.stamp_store().write(str(host.root.resolve()), "not json")

    assert session_runtime.sandbox_remedy(host.root) == prefix + HEADLESS_RESEED


def test_own_image_named_like_the_generated_one_is_external(host: SimpleNamespace) -> None:
    _write_image(host.root, project_image_name(host.root) + "-custom")

    assert session_runtime.sandbox_remedy(host.root) == EXTERNAL + HEADLESS_RESEED


@pytest.mark.parametrize("location", ["issued", "hand-written"])
def test_inside_the_sandbox_lists_both_workflows(
    host: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, location: str
) -> None:
    hand_written = location == "hand-written"
    place(
        monkeypatch,
        RuntimeLocation.HAND_WRITTEN_SANDBOX if hand_written else RuntimeLocation.ISSUED_SANDBOX,
    )

    expected = (
        UNKNOWN_MANAGED if location == "issued" else sandbox_apply.HAND_WRITTEN_SANDBOX_STEPS
    )
    remedy = session_runtime.sandbox_remedy(host.root)
    assert remedy == expected
    assert "VS Code" not in remedy
    assert "headless," not in remedy


@pytest.mark.parametrize("setting", ["invalid-value", "symlinked-booley-dir"])
def test_an_unreadable_image_setting_counts_as_managed(
    host: SimpleNamespace, tmp_path: Path, setting: str
) -> None:
    if setting == "invalid-value":
        (host.root / ".booley").mkdir()
        (host.root / ".booley" / "booley.toml").write_bytes(b"[sandbox]\nimage = 5\n")
    else:
        require_symlinks(tmp_path)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "booley.toml").write_bytes(f'[sandbox]\nimage = "{_OWN_IMAGE}"\n'.encode())
        (host.root / ".booley").symlink_to(elsewhere, target_is_directory=True)

    assert session_runtime.sandbox_remedy(host.root) == HEADLESS_REFRESH


def _listed(root: Path) -> session_admission.Sandbox:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    return session_admission.Sandbox("id", "box", str(root), None, now, now, True, egress="proxy")


@pytest.mark.parametrize(
    ("image", "project", "expected"),
    [
        (None, ".", "recreate it: run `booley session refresh --project {root}` on the host"),
        (
            "own:1",
            ".",
            "recreate it: run `booley session down --project {root}`, "
            "`booley init --seed --project {root}`, and "
            "`booley session up --project {root}` on the host",
        ),
        (None, "gone", "stop it: run `booley session down --project {root}`"),
    ],
)
def test_egress_recreate_remedy_names_owner_workflow(
    tmp_path: Path, image: str | None, project: str, expected: str
) -> None:
    directory = tmp_path / project
    if directory.exists():
        _write_image(directory, image)
    root = host_shell.quote_arg(str(directory))

    remedy = session_admission.recreate_remedy(_listed(directory))

    assert remedy == expected.format(root=root)


def test_stale_image_advice_for_headless_containers(tmp_path: Path) -> None:
    assert (
        session_runtime.stale_image_advice(tmp_path) == "run `booley session refresh` on the host"
    )


_THEN_RETRY = HEADLESS_REFRESH + ", then retry"


@pytest.mark.parametrize(
    ("error", "docker_cli", "expected"),
    [
        pytest.param(
            session_runtime.SessionError("Sandbox start refused: host is at capacity"),
            True,
            "free Sandbox capacity using the command in the refusal, then retry",
            id="capacity",
        ),
        pytest.param(
            session_runtime.SessionError("bad issuance"), True, _THEN_RETRY, id="session-error"
        ),
        pytest.param(OSError("boom"), True, _THEN_RETRY, id="os-error"),
        pytest.param(session_runtime.SessionError("x"), False, _THEN_RETRY, id="no-docker-cli"),
    ],
)
def test_sandbox_entry_remedy(
    host: SimpleNamespace, error: Exception, docker_cli: bool, expected: str
) -> None:
    with contextlib.nullcontext() if docker_cli else host.docker.absent():
        assert session_runtime.sandbox_entry_remedy(host.root, error) == expected
