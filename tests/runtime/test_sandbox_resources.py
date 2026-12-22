"""The Sandbox resources owner returns complete reports; its rules need no Doctor.

Every assertion reads the returned ``DiagnosticReport``: severity, message, fix
and check ID. The owner module is imported inside helpers so this file collects,
and each test fails on its own, before the owner exists. Nothing here patches
Doctor; the inputs are the environment, the venue, a cgroup limit file, a
meminfo file and the slot store directory.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

import pytest
from tests.docker_host_support import fake_sandbox_meminfo
from tests.sandbox_venue_fake import place

from booley.audit import resource_policy
from booley.audit.diagnostic_results import DiagnosticReport, Severity
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.sandbox_apply import UNKNOWN_SANDBOX_STEPS

_GIB = 1024**3
_ROW = tuple[Severity, str, str, str | None]

_SANDBOX = {"memory": "16g"}


def _inspect(booley_toml: dict[str, Any] | None, *, fpga_covered: bool = False) -> list[_ROW]:
    """Run the owner and return its findings as (severity, message, fix, check ID) rows."""
    owner = importlib.import_module("booley.runtime.sandbox_resources")
    report: DiagnosticReport = owner.inspect_sandbox_resources(
        owner.SandboxResourcesRequest(booley_toml, fpga_covered=fpga_covered)
    )
    return [(f.severity, f.message, f.fix, f.check_id) for f in report.findings]


def _setup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    venue: RuntimeLocation = RuntimeLocation.ISSUED_SANDBOX,
    marker: bool = True,
    slots: str = "slots",
    cgroup: str | None = f"{16 * _GIB}",
) -> None:
    """Place the run in a Sandbox with a marker, a slot store, a cgroup limit and a host meminfo."""
    place(monkeypatch, venue)
    if marker:
        monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    else:
        monkeypatch.delenv("BOOLEY_CONTAINER", raising=False)
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / slots))
    limit = tmp_path / "memory.max"
    if cgroup is not None:
        limit.write_bytes(f"{cgroup}\n".encode())
    monkeypatch.setattr(  # boundary: the Sandbox's cgroup memory.max
        resource_policy, "CGROUP_MEMORY_LIMIT_PATHS", (limit,)
    )
    fake_sandbox_meminfo(monkeypatch, tmp_path)  # 32g of memory and 16g of swap


def _matching(rows: list[_ROW], text: str) -> list[_ROW]:
    return [row for row in rows if text in row[1]]


@pytest.mark.parametrize("row", ["set", "missing-issued", "missing-hand-written"])
def test_runtime_marker(row, tmp_path, monkeypatch):
    """A missing marker WARNs with the fix of the Sandbox kind, and the slot store row follows."""
    venue = (
        RuntimeLocation.HAND_WRITTEN_SANDBOX
        if row == "missing-hand-written"
        else RuntimeLocation.ISSUED_SANDBOX
    )
    _setup(monkeypatch, tmp_path, venue=venue, marker=row == "set")

    rows = _inspect(None)

    first, second = rows[:2]
    assert second[:2] == (
        Severity.PASS,
        f"Memory Reservation store root writable: {tmp_path / 'slots'}",
    )
    if row == "set":
        assert first == (
            Severity.PASS,
            "BOOLEY_CONTAINER=1 set (authoritative runtime detection)",
            "",
            None,
        )
        return
    fix = (
        "set BOOLEY_CONTAINER=1 in this Sandbox's devcontainer spec (containerEnv), "
        "then rebuild the Sandbox"
        if row == "missing-hand-written"
        else f"the image predates the Sandbox runtime marker; recreate the Sandbox: {UNKNOWN_SANDBOX_STEPS}"
    )
    assert first == (
        Severity.WARN,
        "container detected only via the /.dockerenv fallback — "
        f"BOOLEY_CONTAINER=1 is missing; {fix}",
        "",
        "sandbox.runtime-marker",
    )


@pytest.mark.parametrize("row", ["writable-wal", "not-writable", "corrupt"])
def test_slot_store(row, tmp_path, monkeypatch):
    """The slot store probe verifies WAL writability and FAILs with a fix on a bad store."""
    from booley.runtime import admission_db

    _setup(monkeypatch, tmp_path, slots="file-not-dir/slots" if row == "not-writable" else "slots")
    store = tmp_path / "slots"
    if row == "not-writable":
        (tmp_path / "file-not-dir").write_bytes(b"")  # mkdir under a file fails
    elif row == "corrupt":
        store.mkdir()
        (store / admission_db.DB_FILENAME).write_bytes(b"not-a-sqlite-database")

    rows = _matching(_inspect(None), "Memory Reservation store")

    ((severity, message, fix, check_id),) = rows
    assert check_id is None
    if row == "writable-wal":
        assert (severity, message) == (
            Severity.PASS,
            f"Memory Reservation store root writable: {store}",
        )
        with admission_db.open_read(store / admission_db.DB_FILENAME) as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()
            assert mode is not None and str(mode[0]).lower() == "wal"
            meta = admission_db.read_store_meta(conn, store / admission_db.DB_FILENAME)
            assert meta is not None and "doctor_probe" not in meta
    elif row == "corrupt":
        assert severity is Severity.FAIL
        assert message.startswith(f"Memory Reservation store database invalid: {store} (")
        assert fix == (
            f"inspect or remove the corrupt admission database under {store} "
            "once no Jobs are running"
        )
    else:
        root = tmp_path / "file-not-dir" / "slots"
        assert severity is Severity.FAIL
        assert message.startswith(f"Memory Reservation store root not writable: {root} (")
        assert fix == f"fix ownership/permissions on {root}"


_UNSET = "[sandbox].memory is unset: the Memory Budget falls back to installed memory"
_UNSET_FIX = 'set [sandbox] memory = "<size>" (booley resources shows Job peaks)'
_LIVE_16G = "[sandbox].memory = 16g: the Sandbox's memory limit, which sizes the Memory Budget"
_RECREATE = f"recreate the Sandbox: {UNKNOWN_SANDBOX_STEPS}"
_HAND_WRITTEN = RuntimeLocation.HAND_WRITTEN_SANDBOX
_MEMORY_ROWS = {
    "no-project": (
        None,
        {},
        [(Severity.SKIP, "sandbox memory skipped - no valid project config", "", None)],
    ),
    "unset-synth-enabled": (
        {"flows": {"synth": {}}},
        {},
        [(Severity.WARN, _UNSET, _UNSET_FIX, "sandbox.memory-unset")],
    ),
    "unset-fpga-enabled": (
        {"flows": {"fpga": {}, "synth": {"enabled": False}}},
        {},
        [(Severity.WARN, _UNSET, _UNSET_FIX, "sandbox.memory-unset")],
    ),
    "unset-synth-disabled": (
        {"flows": {"synth": {"enabled": False}}},
        {},
        [(Severity.NOTE, _UNSET, _UNSET_FIX, None)],
    ),
    "unset-synth-absent": ({}, {}, [(Severity.NOTE, _UNSET, _UNSET_FIX, None)]),
    "applied": ({"sandbox": _SANDBOX}, {}, [(Severity.PASS, _LIVE_16G, "", None)]),
    # The kernel keeps whole pages: one byte over 16g is the same limit.
    "unaligned": (
        {"sandbox": {"memory": "17179869185"}},
        {},
        [(Severity.PASS, _LIVE_16G, "", None)],
    ),
    "unapplied": (
        {"sandbox": {"memory": "2290m"}},
        {},
        [
            (
                Severity.WARN,
                "[sandbox] memory = '2290m' is not in effect: the Sandbox's memory limit is "
                "still 16g, and the Memory Budget comes from it",
                _RECREATE,
                "sandbox.memory-drift",
            )
        ],
    ),
    "unreadable": (
        {"sandbox": _SANDBOX},
        {"cgroup": None},
        [
            (
                Severity.WARN,
                "[sandbox] memory = '16g' is not in effect: the Sandbox has no readable "
                "memory limit, so the Memory Budget falls back to installed memory",
                _RECREATE,
                "sandbox.memory-drift",
            )
        ],
    ),
    "hand-written-unreadable": (
        {"sandbox": _SANDBOX},
        {"venue": _HAND_WRITTEN, "cgroup": None},
        [
            (
                Severity.NOTE,
                "[sandbox] memory = '16g' cannot be applied in this Sandbox, which Booley "
                "did not create: the Memory Budget uses installed memory",
                "",
                None,
            )
        ],
    ),
    "hand-written-unapplied": (
        {"sandbox": {"memory": "2290m"}},
        {"venue": _HAND_WRITTEN},
        [
            (
                Severity.NOTE,
                "[sandbox] memory = '2290m' cannot be applied in this Sandbox, which Booley "
                "did not create: the Memory Budget uses this Sandbox's own memory limit "
                "of 16g, set by its devcontainer spec",
                "",
                None,
            )
        ],
    ),
}


@pytest.mark.parametrize("row", _MEMORY_ROWS)
def test_sandbox_memory(row, tmp_path, monkeypatch):
    """ADR 0087: ``[sandbox].memory`` sizes the Memory Budget; inside the Sandbox, the live limit does."""
    booley_toml, options, expected = _MEMORY_ROWS[row]
    _setup(monkeypatch, tmp_path, **options)

    rows = _inspect(booley_toml)

    assert rows[2:3] == expected  # the marker and the slot store row come first, then swap


_SWAP_OVER = "[sandbox].swap = 20g is more than the 16g of swap the Docker host has"
_SWAP_TOTAL = (
    "[sandbox].memory + swap = 18g is more than the 12g of memory plus swap the Docker host has"
)
_SWAP_ROWS = {
    "no-project": (
        None,
        Severity.SKIP,
        "sandbox swap skipped - no valid project config",
        "",
        None,
    ),
    "no-memory": (
        {},
        Severity.SKIP,
        "sandbox swap skipped - no swap limit without a parseable [sandbox].memory",
        "",
        None,
    ),
    "fits": (
        {"sandbox": _SANDBOX},
        Severity.PASS,
        "[sandbox].swap: the Sandbox may swap up to 4g beyond its memory",
        "",
        None,
    ),
    "sub-gib": (
        {"sandbox": {"memory": "180m"}},
        Severity.PASS,
        "[sandbox].swap: the Sandbox may swap up to 45m beyond its memory",
        "",
        None,
    ),
    "over-host-swap": (
        {"sandbox": {**_SANDBOX, "swap": "20g"}},
        Severity.WARN,
        _SWAP_OVER,
        'lower [sandbox].swap ("0" disables swap) or add host swap, '
        "then run `booley session refresh`",
        "sandbox.swap-unbacked",
    ),
    "over-host-total": (
        {"sandbox": {**_SANDBOX, "swap": "2g"}},
        Severity.WARN,
        _SWAP_TOTAL,
        "lower [sandbox].memory or [sandbox].swap, then run `booley session refresh`",
        "sandbox.swap-unbacked",
    ),
    "hand-written": (
        {"sandbox": _SANDBOX},
        Severity.SKIP,
        "sandbox swap skipped - Booley did not create this Sandbox, "
        "so [sandbox].swap is not applied here",
        "",
        None,
    ),
}


@pytest.mark.parametrize("row", [*_SWAP_ROWS, "host-unknown", "host-unparseable"])
def test_sandbox_swap(row, tmp_path, monkeypatch):
    """ADR 0087: warn on a ``[sandbox].swap`` the Docker host cannot back."""
    _setup(
        monkeypatch,
        tmp_path,
        venue=_HAND_WRITTEN if row == "hand-written" else RuntimeLocation.ISSUED_SANDBOX,
    )
    owner = importlib.import_module("booley.runtime.sandbox_resources")
    meminfo = tmp_path / "meminfo"
    if row == "over-host-total":
        fake_sandbox_meminfo(monkeypatch, tmp_path, memory_gib=8, swap_gib=4)
    elif row == "host-unknown":
        meminfo.unlink()
    elif row == "host-unparseable":
        meminfo.write_bytes(b"nothing\n")
    toml = {"sandbox": _SANDBOX} if row.startswith("host-") else _SWAP_ROWS[row][0]

    rows = _inspect(toml)[3:4]  # after the marker, slot store and memory rows

    if row.startswith("host-"):
        ((severity, message, fix, check_id),) = rows
        assert (severity, fix, check_id) == (Severity.SKIP, "", None)
        assert message.startswith(
            "sandbox swap skipped - the Docker host's swap is unknown: cannot read /proc/meminfo"
        )
        assert meminfo == owner._PROC_MEMINFO
    else:
        assert rows == [_SWAP_ROWS[row][1:]]


_NO_SEAT_CAP = "vivado has no Seat Cap: every licensed EDA tool the Project uses needs one"
_SEAT_FIX = "add [jobs.seats] vivado = <seats you own> to booley.toml; only you know how many seats you own"
_UNCAPPED = [(Severity.FAIL, _NO_SEAT_CAP, _SEAT_FIX, None)]
_SEAT_ROWS = {
    "fpga-flow": ({"flows": {"fpga": {}}}, True, _UNCAPPED),
    "vivado-declared": ({"eda": {"vivado": {}}}, False, _UNCAPPED),
    "capped": (
        {"flows": {"fpga": {}}, "jobs": {"seats": {"vivado": 2}}},
        True,
        [(Severity.PASS, "Seat Cap: vivado = 2", "", None)],
    ),
    # Vivado is declared but the FPGA Flow is off: Booley provisions none, no seat is owed.
    "vivado-fpga-disabled": (
        {"flows": {"fpga": {"enabled": False}}, "eda": {"vivado": {}}},
        True,
        [],
    ),
    "nothing-licensed": ({}, False, []),
    # A Doctor Target covers the FPGA axis without a [flows.fpga] table.
    "fpga-covered-by-target": ({}, True, _UNCAPPED),
    # The schema audit reports a malformed [jobs.seats]; no second finding here.
    "malformed": ({"flows": {"fpga": {}}, "jobs": {"seats": {"vivado": 0}}}, True, []),
    "no-project": (None, True, []),
}


@pytest.mark.parametrize("row", _SEAT_ROWS)
def test_seat_caps(row, tmp_path, monkeypatch):
    """ADR 0087: every licensed EDA tool in use needs a Seat Cap."""
    _setup(monkeypatch, tmp_path)
    booley_toml, fpga_covered, expected = _SEAT_ROWS[row]

    rows = _inspect(booley_toml, fpga_covered=fpga_covered)

    assert rows[4:] == expected  # after the marker, slot store, memory and swap rows


def test_doctor_defines_no_sandbox_resource_rule():
    """Doctor renders the owner's report; none of the moved rules is left in it."""
    from booley.harness import doctor

    moved = (
        "_check_runtime_location",
        "_check_slot_store_writable",
        "_check_sandbox_memory",
        "_check_live_sandbox_memory",
        "_implementation_flow_enabled",
        "_read_host_memory",
        "_check_sandbox_swap",
        "_check_seat_caps",
        "_licensed_tools_in_use",
        "_HAND_WRITTEN_MARKER_FIX",
        "_MEMORY_DRIFT_FIX",
        "_PROC_MEMINFO",
    )
    owner = importlib.import_module("booley.runtime.sandbox_resources")

    assert [name for name in moved if hasattr(doctor, name)] == []
    assert all(hasattr(owner, name) for name in owner.__all__)
