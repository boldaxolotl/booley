"""Doctor warns when a Project's Job handle map nears its size cap (#1550)."""

import os

import pytest

from booley.core.host_shell import quote_arg
from booley.runtime import handles
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.session import session_runtime
from tests.booley_checkouts_support import committed_linked_worktree, isolate_git
from tests.harness.doctor_environment_support import patch_doctor_environment
from tests.harness.doctor_run_support import (
    enter_sandbox,
    findings,
    hide_booley_dir,
    run_doctor,
    write_project,
)

THRESHOLD = handles.MAX_MAP_BYTES * 3 // 4


def _host_with_map(tmp_path, monkeypatch, *, size):
    """Set up the host fixtures for a Project whose Job handle map is *size* bytes."""
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    store = handles.HandleStore(booley_dir)
    store.root.mkdir(parents=True)
    with store.path.open("wb") as stream:
        stream.truncate(size)


@pytest.mark.parametrize("excess", [0, 1], ids=["at-threshold", "above"])
def test_handle_map_size_warns_only_above_three_quarters_of_cap(tmp_path, monkeypatch, excess):
    _host_with_map(tmp_path, monkeypatch, size=THRESHOLD + excess)

    rows = findings(run_doctor(tmp_path), "handles.map-size")

    if not excess:
        assert rows == []
        return
    assert [row.subject for row in rows] == ["job"]
    assert "16 MiB" in rows[0].message
    assert rows[0].fix.startswith("restart the Sandbox so its MCP server prunes")


_INSIDE_RESTART = (
    "stop the Sandbox container with `docker stop`, then run `booley session up` on the host"
)
_PREFIX = "restart the Sandbox so its MCP server prunes expired handles at start: "


@pytest.mark.parametrize("owner", ["host", "inside", "inside-hand-written"])
def test_handle_map_fix_names_the_restart_for_each_owner(tmp_path, monkeypatch, owner):
    _host_with_map(tmp_path, monkeypatch, size=THRESHOLD + 1)
    if owner == "inside":
        enter_sandbox(monkeypatch)
    if owner == "inside-hand-written":
        enter_sandbox(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)
    name = quote_arg(session_runtime.session_container_name(tmp_path))

    (finding,) = findings(run_doctor(tmp_path), "handles.map-size")

    expected = {
        "host": f"run `docker stop {name}`, then `booley session up` on the host",
        "inside": _INSIDE_RESTART,
        "inside-hand-written": "stop this Sandbox, then start it again",
    }[owner]
    assert finding.fix == _PREFIX + expected


def test_handle_map_fix_from_linked_worktree_names_main_checkout_container(tmp_path, monkeypatch):
    isolate_git(tmp_path, monkeypatch)
    main = tmp_path / "main"
    main.mkdir()
    booley_dir = write_project(main)
    hide_booley_dir(main)
    worktree = committed_linked_worktree(
        main, tmp_path / "thread", monkeypatch, os.environ.get("PATH", "")
    )
    worktree_booley = worktree / ".booley"
    worktree_booley.mkdir()
    (worktree_booley / "booley.toml").write_bytes((booley_dir / "booley.toml").read_bytes())
    patch_doctor_environment(monkeypatch, worktree, worktree_booley)
    store = handles.HandleStore(booley_dir)
    store.root.mkdir(parents=True)
    with store.path.open("wb") as stream:
        stream.truncate(THRESHOLD + 1)
    main_container = quote_arg(session_runtime.session_container_name(main))

    (finding,) = findings(run_doctor(worktree), "handles.map-size")

    assert (
        finding.fix
        == _PREFIX + f"run `docker stop {main_container}`, then `booley session up` on the host"
    )
