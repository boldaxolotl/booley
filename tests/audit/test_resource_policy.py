"""Focused regression tests for memory resource policy."""

import ast
from pathlib import Path

import pytest

from booley.audit import resource_policy

_ROOT = Path(__file__).resolve().parents[2]
_GIB = resource_policy.GIB_BYTES


_PARSE_ROWS = [
    ("6g", False, 6 * _GIB),
    ("512M", False, 512 * 1024**2),
    ("2048", False, 2048),
    ("lots", False, None),
    ("8 gigs", False, None),
    ("8 g", False, None),
    (" 8g ", False, None),
    ("0", False, None),
    ("0g", False, None),
    ("08g", False, None),
    ("00", False, None),
    ("0", True, 0),
    ("0g", True, 0),
    ("0 g", True, None),
    (" 0 ", True, None),
    ("00", True, None),
    ("08g", True, None),
]


def test_parse_memory_limit() -> None:
    for text, allow_zero, expected in _PARSE_ROWS:
        got = (
            resource_policy.parse_memory_limit(text, allow_zero=True)
            if allow_zero
            else resource_policy.parse_memory_limit(text)
        )
        assert got == expected, (text, allow_zero)


_FORMAT_ROWS: list[tuple[int | float, str]] = [
    (0, "0g"),
    (16 * _GIB, "16g"),
    (int(1.5 * _GIB), "1.5g"),
    (180 * 1024**2, "180m"),
    (45 * 1024**2, "45m"),
    (1280 * 1024, "1280k"),
    (512 * 1024, "512k"),
    (_GIB - 1, "1073741823b"),
    (1024**2 - 1, "1048575b"),
    (512, "512b"),
    (0.5, "0.5b"),
]


def test_format_memory() -> None:
    for byte_count, expected in _FORMAT_ROWS:
        assert resource_policy.format_memory(byte_count) == expected, byte_count


def test_configured_sandbox_memory_accepts_current_and_legacy_shapes() -> None:
    assert resource_policy.configured_sandbox_memory({"sandbox": {"memory": " 8g "}}) == "8g"
    assert (
        resource_policy.configured_sandbox_memory({"sandbox": {"memory": {"default": "12g"}}})
        == "12g"
    )
    assert resource_policy.configured_sandbox_memory({"sandbox": "invalid"}) == ""


_MEMINFO = "MemTotal:       16384000 kB\nMemFree: 1 kB\nSwapTotal:       2097152 kB\n"


def test_parse_meminfo_reads_memory_and_swap_in_bytes() -> None:
    host = resource_policy.parse_meminfo(_MEMINFO)
    assert host == resource_policy.HostMemory(16384000 * 1024, 2 * _GIB)
    with pytest.raises(ValueError, match="SwapTotal"):
        resource_policy.parse_meminfo("MemTotal: 1 kB\n")
    with pytest.raises(ValueError, match="MemTotal"):
        resource_policy.parse_meminfo("SwapTotal: 1 kB\n")


def test_configured_sandbox_swap_reads_the_section() -> None:
    assert resource_policy.configured_sandbox_swap({"sandbox": {"swap": " 2g "}}) == "2g"
    assert resource_policy.configured_sandbox_swap({"sandbox": {"swap": 3}}) == ""
    assert resource_policy.configured_sandbox_swap({"sandbox": "invalid"}) == ""


_SWAP_ROWS = [
    ("12g", "", 16 * _GIB, "15g"),
    ("12g", "", 1 * _GIB, "13g"),
    ("12g", "", 0, "12g"),
    ("12g", "lots", 16 * _GIB, ""),
    ("12g", "2 g", 16 * _GIB, ""),
    ("12g", "0", 16 * _GIB, "12g"),
    ("12g", "2g", 0, "14g"),
    ("0", "", 16 * _GIB, ""),
    ("1000m", "", 16 * _GIB, "1250m"),
    ("1000k", "", 16 * _GIB, "1250k"),
    ("1001", "", 16 * _GIB, "1251"),
    ("", "2g", 16 * _GIB, ""),
    ("lots", "2g", 16 * _GIB, ""),
]


def test_memory_swap_limit() -> None:
    """The default swap is a quarter of memory, capped at the host's swap."""
    for memory, swap, host_swap, expected in _SWAP_ROWS:
        assert resource_policy.memory_swap_limit(memory, swap, host_swap) == expected, (
            memory,
            swap,
            host_swap,
        )


def test_sandbox_limit_problems_in_file(tmp_path: Path) -> None:
    toml = tmp_path / "booley.toml"
    assert resource_policy.sandbox_limit_problems_in_file(toml) == ()
    toml.write_bytes(b"[sandbox\n")
    assert resource_policy.sandbox_limit_problems_in_file(toml) == ()
    toml.write_bytes(b'[sandbox]\nmemory = "8 gigs"\n')
    problems = resource_policy.sandbox_limit_problems_in_file(toml)
    assert len(problems) == 1 and "unparseable" in problems[0][0]


def test_cgroup_limit_handles_v2_and_v1_unlimited_values(tmp_path: Path, monkeypatch) -> None:
    invalid = tmp_path / "memory.max"
    invalid.write_text("invalid", encoding="utf-8")
    v1 = tmp_path / "memory.limit_in_bytes"
    v1.write_text(str(1 << 62), encoding="utf-8")
    monkeypatch.setattr(resource_policy, "CGROUP_MEMORY_LIMIT_PATHS", (invalid, v1))

    assert resource_policy.cgroup_memory_limit_bytes() is None

    invalid.write_text(str(9 * _GIB), encoding="utf-8")
    assert resource_policy.cgroup_memory_limit_bytes() == 9 * _GIB


def test_cgroup_swap_limit_reads_v2_then_v1(tmp_path: Path, monkeypatch) -> None:
    v2 = tmp_path / "memory.swap.max"
    v1 = tmp_path / "memory.memsw.limit_in_bytes"
    monkeypatch.setattr(resource_policy, "CGROUP_SWAP_LIMIT_PATHS", (v2, v1))

    # Neither file: a host without swap accounting.
    assert resource_policy.cgroup_swap_limit_bytes(8 * _GIB) is None

    # v1 states memory plus swap, so the memory limit comes off; never below 0.
    v1.write_text(str(10 * _GIB), encoding="utf-8")
    assert resource_policy.cgroup_swap_limit_bytes(8 * _GIB) == 2 * _GIB
    assert resource_policy.cgroup_swap_limit_bytes(12 * _GIB) == 0
    v1.write_text(str(1 << 62), encoding="utf-8")
    assert resource_policy.cgroup_swap_limit_bytes(8 * _GIB) == 1 << 60

    # v2 wins and states the swap itself; an unparseable file falls through to v1.
    v2.write_text("invalid", encoding="utf-8")
    assert resource_policy.cgroup_swap_limit_bytes(8 * _GIB) == 1 << 60
    v2.write_text(str(4 * _GIB), encoding="utf-8")
    assert resource_policy.cgroup_swap_limit_bytes(8 * _GIB) == 4 * _GIB
    v2.write_text("max", encoding="utf-8")
    assert resource_policy.cgroup_swap_limit_bytes(8 * _GIB) == 1 << 60
    v2.write_text(str(1 << 61), encoding="utf-8")
    assert resource_policy.cgroup_swap_limit_bytes(8 * _GIB) == 1 << 60


def test_memory_events_reads_both_counters_from_one_snapshot(tmp_path: Path) -> None:
    events = tmp_path / "memory.events"
    events.write_bytes(b"low 0\nhigh 0\noom 3\noom_kill 2\n")
    assert resource_policy.cgroup_memory_events(events) == resource_policy.MemoryEvents(2, 3)
    # A counter that is absent or garbled is unknown, the other stays known.
    events.write_bytes(b"oom_kill x\noom 1\n")
    assert resource_policy.cgroup_memory_events(events) == resource_policy.MemoryEvents(None, 1)
    events.write_bytes(b"low 0\n")
    assert resource_policy.cgroup_memory_events(events) == resource_policy.MemoryEvents(None, None)
    events.unlink()
    assert resource_policy.cgroup_memory_events(events) == resource_policy.MemoryEvents(None, None)


def test_doctor_does_not_reimplement_extracted_resource_mechanisms() -> None:
    doctor_path = _ROOT / "src" / "booley" / "harness" / "doctor.py"
    tree = ast.parse(doctor_path.read_text(encoding="utf-8"))
    function_names = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    extracted = {
        "_cgroup_memory_limit_bytes",
        "_configured_sandbox_memory",
        "_fmt_g",
        "_parse_mem_limit",
    }
    assert not function_names & extracted


def test_resource_policy_does_not_depend_on_presentation_layers() -> None:
    module_path = _ROOT / "src" / "booley" / "audit" / "resource_policy.py"
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    imports = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    imports.update(
        node.module or ""
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.level == 0
    )

    forbidden = ("booley.harness", "booley.mcp", "booley.specialists")
    assert not {
        module for module in imports if any(module.startswith(prefix) for prefix in forbidden)
    }
