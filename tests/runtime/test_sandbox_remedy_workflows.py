"""Sandbox remedies name the documented apply workflow for the Sandbox's owner (#4182)."""

from __future__ import annotations

import contextlib
import ntpath
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.booley_checkouts_support import commit_all, init_repo, isolate_git
from tests.conftest import require_symlinks
from tests.fake_docker_executable import install_fake_docker
from tests.project_runtime_git_support import git
from tests.sandbox_venue_fake import place
from tests.time_budget import scaled

from booley.core import host_shell
from booley.runtime import sandbox_apply, session_admission, session_issuance, session_runtime
from booley.runtime.project_image import project_image_name
from booley.runtime.runtime_context import RuntimeLocation

VSCODE_INIT = "on the host run `booley init`, then use Dev Containers: Rebuild Container"
VSCODE_SEED = "on the host run `booley init --seed`, then use Dev Containers: Rebuild Container"
HEADLESS_REFRESH = "run `booley session refresh` on the host"
HEADLESS_RESEED = (
    "run `booley session down`, `booley init --seed`, and `booley session up` on the host"
)
EXTERNAL = "rebuild/pull the selected external image, then "
DOC = "https://booley.dev/docs/sandbox/#applying-sandbox-changes"
UNKNOWN_MANAGED = (
    f"in VS Code, {VSCODE_INIT}; headless, {HEADLESS_REFRESH}; "
    f"with your own image, follow the steps in {DOC}"
)
UNKNOWN_EXTERNAL = f"in VS Code, {VSCODE_SEED}; headless, {HEADLESS_RESEED}"

_SPELLED = ("session refresh", "session down", "session up", "--force", "stop")
_OWN_IMAGE = "registry.example/own:1"
_PATH_WITH_GIT = os.environ.get("PATH", "")
_UNREACHABLE = (
    "restore Docker connectivity and inspect Sandbox ownership on the host before repair"
)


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


def _place(host: SimpleNamespace, owner: str | None, state: str) -> None:
    """Add the *owner*'s Sandbox: ``vscode``, ``headless``, ``both`` or none."""
    if owner is None:
        return
    name = host.docker.add_headless_session(host.root, running=state == "running")
    if owner == "headless":
        return
    record = dict(host.docker.containers[name])
    record["Id"] = "id-vscode-box"
    record["Labels"] = record["Labels"] | {"devcontainer.local_folder": str(host.root)}
    host.docker.containers["vscode-box"] = record
    if owner == "vscode":
        del host.docker.containers[name]


def _linked_worktree(root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    isolate_git(tmp_path, monkeypatch)
    worktree = tmp_path / "thread"
    with monkeypatch.context() as patch:
        patch.setenv("PATH", _PATH_WITH_GIT)  # the Docker fake replaced the search path
        init_repo(root)
        commit_all(root)
        git(root, "worktree", "add", "-q", "--detach", str(worktree))
    return worktree


def _misname_stamp(monkeypatch: pytest.MonkeyPatch, root: Path) -> Path:
    """Leave a stamp named by the old case-folding rule; return its path."""
    monkeypatch.setattr(os.path, "normcase", ntpath.normcase)
    store = session_issuance.stamp_store()
    old = store.paths(str(root.resolve()))[1]
    store.private.ensure_directory()
    old.write_bytes(b"{}")
    return old


_LINKED_ROWS = [
    ("vscode", False, VSCODE_INIT),
    ("vscode", True, EXTERNAL + VSCODE_SEED),
    ("headless", True, EXTERNAL + HEADLESS_RESEED),
    (None, True, EXTERNAL + UNKNOWN_EXTERNAL),
]

_ROWS = [
    ("vscode", "running", False, VSCODE_INIT),
    ("vscode", "stopped", False, VSCODE_INIT),
    ("vscode", "running", True, EXTERNAL + VSCODE_SEED),
    ("vscode", "stopped", True, EXTERNAL + VSCODE_SEED),
    ("headless", "running", False, HEADLESS_REFRESH),
    ("headless", "stopped", False, HEADLESS_REFRESH),
    ("headless", "running", True, EXTERNAL + HEADLESS_RESEED),
    ("headless", "stopped", True, EXTERNAL + HEADLESS_RESEED),
    (None, "absent", False, UNKNOWN_MANAGED.rsplit("; with", 1)[0]),
    (None, "absent", True, EXTERNAL + UNKNOWN_EXTERNAL),
    ("both", "stopped", False, UNKNOWN_MANAGED.rsplit("; with", 1)[0]),
]


@pytest.mark.parametrize(
    ("owner", "state", "external", "expected", "linked"),
    [
        pytest.param(
            *row,
            False,
            id=f"{row[0] or 'unknown'}-{row[1]}-{'own-image' if row[2] else 'managed'}",
        )
        for row in _ROWS
    ]
    + [
        pytest.param(
            owner,
            "running",
            external,
            expected,
            True,
            id=f"linked-{owner or 'unknown'}-{'own-image' if external else 'managed'}",
        )
        for owner, external, expected in _LINKED_ROWS
    ],
)
def test_sandbox_remedy_names_owner_workflow(
    host: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner: str | None,
    state: str,
    external: bool,
    expected: str,
    linked: bool,
) -> None:
    _write_image(host.root, _OWN_IMAGE if external else None)
    _place(host, owner, state)
    checkout = None
    if linked:
        checkout = _linked_worktree(host.root, tmp_path, monkeypatch)
        scope = f" --project {host_shell.quote_arg(str(host.root.resolve()))}`"
        for init in ("`booley init --seed", "`booley init"):
            expected = expected.replace(f"{init}`", f"{init}{scope}")

    remedy = session_runtime.sandbox_remedy(host.root, checkout=checkout)

    assert remedy == expected
    if owner == "vscode":
        assert not any(word in remedy for word in _SPELLED)


@pytest.mark.parametrize("stamp", ["corrupt", "misnamed"])
@pytest.mark.parametrize(
    ("owner", "steps"), [("vscode", VSCODE_INIT), ("headless", HEADLESS_RESEED)]
)
def test_an_unusable_stamp_needs_the_reseed_steps(
    host: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, stamp: str, owner: str, steps: str
) -> None:
    _place(host, owner, "running")
    prefix = ""
    if stamp == "misnamed":
        prefix = f"remove {_misname_stamp(monkeypatch, host.root)}, then "
    else:
        session_issuance.stamp_store().write(str(host.root.resolve()), "not json")

    assert session_runtime.sandbox_remedy(host.root) == prefix + steps


def test_own_image_named_like_the_generated_one_is_external(host: SimpleNamespace) -> None:
    _write_image(host.root, project_image_name(host.root) + "-custom")
    _place(host, "headless", "running")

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
    assert session_runtime.sandbox_remedy(host.root) == expected


def test_unreachable_docker_asks_for_connectivity(host: SimpleNamespace) -> None:
    host.docker.answer("ps", code=1, stderr="docker is down")

    assert session_runtime.sandbox_remedy(host.root) == _UNREACHABLE


@pytest.mark.skipif(os.name == "nt", reason="the hanging docker stub is a POSIX shell script")
@pytest.mark.docker_cli
def test_hung_docker_inventory_times_out_to_the_connectivity_remedy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    calls = tmp_path / "docker-calls"
    stub = tmp_path / "bin" / "docker"
    stub.parent.mkdir()
    # No Sandbox is running; the inventory of all Sandbox containers that follows hangs.
    # The stub outlasts twice the elapsed bound, so a missed timeout still fails it.
    bound_s = scaled(15)
    stub.write_text(
        f'#!/bin/sh\necho "$*" >> "{calls}"\ncase "$1 $2" in "ps -a") exec sleep {2 * bound_s:g};; esac\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub.parent}{os.pathsep}{os.environ['PATH']}")
    # Private patch: production's 30 s admission bound cannot elapse within a test, and the
    # hang is in the real Docker runner, which no faster public knob reaches.
    monkeypatch.setattr(session_admission, "_DOCKER_TIMEOUT_S", scaled(2))
    place(monkeypatch, RuntimeLocation.HOST)

    start = time.monotonic()
    remedy = session_runtime.sandbox_remedy(root)

    assert time.monotonic() - start < bound_s
    assert calls.read_text(encoding="utf-8").splitlines()[-1].startswith("ps -a ")
    assert remedy == _UNREACHABLE


@pytest.mark.parametrize("setting", ["invalid-value", "unpinned-link"])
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
        # Not symlink_or_skip: it would pin the link, and the unpinned link is the case.
        (host.root / ".booley").symlink_to(elsewhere, target_is_directory=True)
    _place(host, "vscode", "running")

    assert session_runtime.sandbox_remedy(host.root) == VSCODE_INIT


def _listed(root: Path, *, vscode: bool) -> session_admission.Sandbox:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    return session_admission.Sandbox(
        "id", "box", str(root), None, now, now, True, vscode, egress="proxy"
    )


@pytest.mark.parametrize(
    ("vscode", "image", "project", "expected"),
    [
        (
            True,
            None,
            ".",
            "recreate it: on the host run `booley init --project {root}`, then {rebuild} in its VS Code window",
        ),
        (
            True,
            "own:1",
            ".",
            "recreate it: on the host run `booley init --seed --project {root}`, then {rebuild} in its VS Code window",
        ),
        (
            False,
            None,
            ".",
            "recreate it: run `booley session refresh --project {root}` on the host",
        ),
        (
            False,
            "own:1",
            ".",
            "recreate it: run `booley session down --project {root}`, "
            "`booley init --seed --project {root}`, and "
            "`booley session up --project {root}` on the host",
        ),
        (False, None, "gone", "stop it: run `booley session down --project {root}`"),
    ],
)
def test_egress_recreate_remedy_names_owner_workflow(
    tmp_path: Path, vscode: bool, image: str | None, project: str, expected: str
) -> None:
    directory = tmp_path / project
    if directory.exists():
        _write_image(directory, image)
    root = host_shell.quote_arg(str(directory))

    remedy = session_admission.recreate_remedy(_listed(directory, vscode=vscode))

    assert remedy == expected.format(root=root, rebuild=sandbox_apply.REBUILD_CONTAINER)


def test_stale_image_advice_for_headless_and_vscode_containers(tmp_path: Path) -> None:
    canonical = session_runtime.session_container_name(tmp_path)

    assert (
        session_runtime.stale_image_advice(tmp_path, canonical)
        == "run `booley session refresh` on the host"
    )
    assert (
        session_runtime.stale_image_advice(tmp_path, "vsc-editor")
        == "use Dev Containers: Rebuild Container"
    )


_THEN_RETRY = VSCODE_INIT + ", then retry"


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
        pytest.param(
            session_runtime.SessionError("x"),
            False,
            _UNREACHABLE + ", then retry",
            id="no-docker-cli",
        ),
    ],
)
def test_sandbox_entry_remedy(
    host: SimpleNamespace, error: Exception, docker_cli: bool, expected: str
) -> None:
    _place(host, "vscode", "running")

    with contextlib.nullcontext() if docker_cli else host.docker.absent():
        assert session_runtime.sandbox_entry_remedy(host.root, error) == expected
