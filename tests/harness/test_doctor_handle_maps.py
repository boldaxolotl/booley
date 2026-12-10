"""Doctor warns when a Project's Job handle map nears its size cap (#1550)."""

import pytest

from booley.runtime import handles
from booley.runtime.runtime_context import RuntimeLocation
from tests.harness.doctor_environment_support import patch_doctor_environment
from tests.harness.doctor_run_support import findings, run_doctor, write_project
from tests.sandbox_venue_fake import place

THRESHOLD = handles.MAX_MAP_BYTES * 3 // 4


def _project_with_map(tmp_path, monkeypatch, *, size):
    """Set up the whole-run fixtures for a Project whose Job handle map is *size* bytes."""
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    store = handles.HandleStore(booley_dir)
    store.root.mkdir(parents=True)
    with store.path.open("wb") as stream:
        stream.truncate(size)


@pytest.mark.parametrize("excess", [0, 1], ids=["at-threshold", "above"])
def test_handle_map_size_warns_only_above_three_quarters_of_cap(tmp_path, monkeypatch, excess):
    _project_with_map(tmp_path, monkeypatch, size=THRESHOLD + excess)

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


@pytest.mark.parametrize("owner", ["inside", "inside-hand-written"])
def test_handle_map_fix_names_the_restart_for_each_owner(tmp_path, monkeypatch, owner):
    _project_with_map(tmp_path, monkeypatch, size=THRESHOLD + 1)
    if owner == "inside-hand-written":
        place(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)

    (finding,) = findings(run_doctor(tmp_path), "handles.map-size")

    expected = {
        "inside": _INSIDE_RESTART,
        "inside-hand-written": "stop this Sandbox, then start it again",
    }[owner]
    assert finding.fix == _PREFIX + expected
