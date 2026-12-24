"""Yosys reuse in synth (#8257) behind the ``synth-yosys-reuse`` Feature Flag.

Driven through the real configure half with the stage boundary faked, as the
OpenROAD reuse tests are: the bench counts ``synth.ys`` and ``structure.ys``
runs, so no tool runs.
"""

from __future__ import annotations

import gzip
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from booley.flows.base import SubprocessResult
from booley.mcp.base import EXIT_SUCCESS
from tests.flows.synth.stage_reuse_bench import TARGET, Bench, make_bench
from tests.flows.synth.stage_reuse_bench import without_volatile as _without_volatile
from tests.flows.test_terminal_progress import observer, shown_steps

if TYPE_CHECKING:
    from tests.conftest import FeatureFlagHelper

_LIBERTY = "cell/lib/NangateOpenCellLibrary_typical_ccs.lib"
_LOGICAL = ("--synth-mode", "logical")


@pytest.fixture()
def bench(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, feature_flags: FeatureFlagHelper
) -> Bench:
    bench = make_bench(tmp_path, monkeypatch)
    bench.enable_yosys_reuse(feature_flags)
    return bench


def _append(path: Path, text: str) -> None:
    path.write_text(path.read_text() + text)


def _append_bytes(path: Path, data: bytes) -> None:
    path.write_bytes(path.read_bytes() + data)


def _slot_files(bench: Bench) -> dict[Path, bytes]:
    root = bench.yosys_slot_root
    return {p: p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _generation(bench: Bench) -> Path:
    return next(bench.yosys_slot_root.glob("gen-*"))


@pytest.mark.parametrize("case", ["physical", "logical_latch"])
def test_unchanged_sv2v_rerun_reuses_yosys_with_producer_label(bench: Bench, case: str) -> None:
    bench.vary_yosys = True
    argv: tuple[str, ...] = ()
    if case == "logical_latch":  # a design failure: no OpenROAD stage runs
        bench.latch = True
        argv = _LOGICAL
    _, first = bench.run_yosys_fresh(*argv)
    openroad_calls = bench.openroad_calls

    outcome, second = bench.run_yosys_hit(*argv)

    producer = first["provenance"]["producer"]["run_id"]
    assert second["cache"]["yosys_reuse"]["producer_run_id"] == producer
    assert second["identity"]["invocation_run_id"] != producer
    assert outcome.detail[TARGET]["yosys_reuse"]["producer_run_id"] == producer
    assert f"REUSED -- Yosys results reused from run {producer}" in outcome.report_text
    log = (bench.root / second["artifacts"]["log"]).read_text()
    assert f"BOOLEY_YOSYS_REUSED: run_id={producer} started_at=" in log
    # The producer's Yosys result, not a second call's (that would count 102 cells).
    assert second["metrics"]["cell_count"] == first["metrics"]["cell_count"] == 101
    assert _without_volatile(second) == _without_volatile(first)
    if case == "physical":
        assert bench.openroad_calls == openroad_calls  # both stages hit
        assert second["cache"]["openroad_reuse"]["producer_run_id"] == producer
    else:
        assert second["status"]["termination"] == "design_failure"
        assert (
            second["conditions"]["unexpected_latches"]
            == first["conditions"]["unexpected_latches"]
            == 1
        )


@pytest.mark.parametrize("damage", ["missing_slot", "corrupt_manifest", "missing_file", "empty"])
def test_unusable_yosys_slot_runs_yosys(bench: Bench, damage: str) -> None:
    bench.run_yosys_fresh()
    bench.run_yosys_hit()
    if damage == "missing_slot":
        shutil.rmtree(bench.yosys_slot_root)
    elif damage == "corrupt_manifest":
        (bench.yosys_slot_root / "slot.json").write_text("{")
    elif damage == "missing_file":
        (_generation(bench) / "stat_dut.txt").unlink()
    else:  # restores fine, then fails the required-output check
        (_generation(bench) / "stat_dut.txt").write_text("")

    outcome, report = bench.run_yosys_fresh()

    assert outcome.exit_code == EXIT_SUCCESS
    assert report["status"]["infra_error"] is None
    bench.run_yosys_hit()


def test_fallback_yosys_cannot_pass_on_restored_outputs(bench: Bench) -> None:
    bench.abc_log = True
    _, fresh = bench.run_yosys_fresh(*_LOGICAL)
    assert fresh["metrics"]["estimated_fmax_mhz"] > 0
    bench.run_yosys_hit(*_LOGICAL)
    (_generation(bench) / "stat_dut.txt").write_text("")
    bench.abc_log = False  # the fallback Yosys fails before writing the ABC log
    bench.on_yosys = lambda: SubprocessResult(returncode=1)

    _, report = bench.run(*_LOGICAL)

    assert "yosys_reuse" not in bench.cache(report)
    assert report["metrics"].get("estimated_fmax_mhz") is None
    assert report["status"]["termination"] != "completed"


def _change_environment(_: Bench, mp: pytest.MonkeyPatch) -> None:
    mp.setenv("YOSYS_X", "1")


_YOSYS_CHANGES: dict[str, Callable[[Bench, pytest.MonkeyPatch], None]] = {
    "sv2v_output": lambda b, _: setattr(b, "sv2v", b.sv2v.replace("clk", "clk, input b")),
    "recipe": lambda b, _: b.argv.extend(["--abc-recipe", "fast"]),
    "liberty": lambda b, _: _append(b.lib / _LIBERTY, " "),
    "yosys_binary": lambda b, _: _append_bytes(b.root / "bin" / "yosys", b"\0"),
    "yosys_abc_binary": lambda b, _: _append_bytes(b.root / "bin" / "yosys-abc", b"\0"),
    "yosys_share": lambda b, _: _append(b.root / "share" / "yosys" / "techmap.v", "// x\n"),
    "environment": _change_environment,
    "package_inventory": lambda b, _: _append(b.root / "dpkg-status", "Package: extra\n"),
}


@pytest.mark.parametrize("change", sorted(_YOSYS_CHANGES))
def test_changing_one_yosys_input_misses(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    bench.run_yosys_fresh()
    bench.run_yosys_hit()

    _YOSYS_CHANGES[change](bench, monkeypatch)

    bench.run_yosys_fresh()
    bench.run_yosys_hit()


def test_logical_run_fills_the_yosys_slot_a_physical_run_reuses(bench: Bench) -> None:
    _, logical = bench.run_yosys_fresh(*_LOGICAL)
    assert bench.openroad_calls == 0

    _, physical = bench.run_yosys_hit()

    assert (
        physical["cache"]["yosys_reuse"]["producer_run_id"]
        == logical["provenance"]["producer"]["run_id"]
    )
    assert bench.openroad_calls == 1
    outcome, third = bench.run_yosys_hit()
    assert bench.openroad_calls == 1
    assert (
        third["cache"]["openroad_reuse"]["producer_run_id"]
        == physical["provenance"]["producer"]["run_id"]
    )
    assert "Yosys results reused" in outcome.report_text
    assert "OpenROAD results reused" in outcome.report_text


def _use_slang(bench: Bench, _: pytest.MonkeyPatch) -> None:
    bench.frontend = "slang"


def _relative_liberty(bench: Bench, mp: pytest.MonkeyPatch) -> None:
    mp.chdir(bench.root)
    mp.setenv("PRJ_LIB_DIR", "lib")


def _dangling_share_link(bench: Bench, _: pytest.MonkeyPatch) -> None:
    try:
        (bench.root / "share" / "yosys" / "dangling.v").symlink_to(bench.root / "absent")
    except OSError:  # no symlinks here (Windows without the privilege)
        pytest.skip("cannot create a symbolic link")


def _home_abc_rc(bench: Bench, mp: pytest.MonkeyPatch) -> None:
    home = bench.root / "home"
    home.mkdir()
    (home / ".abc.rc").write_text("x")
    mp.setenv("HOME", str(home))


def _linked_share_directory(bench: Bench, _: pytest.MonkeyPatch) -> None:
    try:
        (bench.root / "share" / "yosys" / "linked").symlink_to(
            bench.root, target_is_directory=True
        )
    except OSError:  # no symlinks here (Windows without the privilege)
        pytest.skip("cannot create a symbolic link")


_UNKEYABLE: dict[str, Callable[[Bench, pytest.MonkeyPatch], None]] = {
    "slang": _use_slang,
    "no_yosys_abc": lambda b, _: (b.root / "bin" / "yosys-abc").unlink(),
    "no_share_directory": lambda b, _: shutil.rmtree(b.root / "share"),
    "unreadable_share": _dangling_share_link,
    "outside_sandbox": lambda _, mp: mp.delenv("BOOLEY_CONTAINER"),
    "relative_liberty": _relative_liberty,
    "liberty_include_file": lambda b, _: _append(b.lib / _LIBERTY, "include_file(x);"),
    "liberty_gzip": lambda b, _: (b.lib / _LIBERTY).write_bytes(gzip.compress(b"library(x){}")),
    "ld_preload": lambda _, mp: mp.setenv("LD_PRELOAD", "/lib/libx.so"),
    "readmem": lambda b, _: setattr(b, "sv2v", b.sv2v + '// initial $readmemh("m.hex", mem);\n'),
    "abc_script": lambda b, _: b.argv.extend(["--abc-script", "+strash"]),
    "abc_skip_file": lambda b, _: b.build_extras.update(
        {"NangateOpenCellLibrary.skip": "NAND2_X1"}
    ),
    "abc_rc_in_build": lambda b, _: b.build_extras.update({".abc.rc": "x"}),
    "abc_rc_in_home": _home_abc_rc,
    "relative_home": lambda _, mp: mp.setenv("HOME", "home"),
    "path_list_home": lambda b, mp: mp.setenv("HOME", f"{b.root}:{b.root / 'x'}"),
    "empty_home": lambda _, mp: mp.setenv("HOME", ""),
    "linked_share_directory": _linked_share_directory,
    "relative_path_entry": lambda b, mp: mp.setenv("PATH", f".:{b.root / 'bin'}:/usr/bin:/bin"),
}


@pytest.mark.parametrize("case", sorted(_UNKEYABLE))
def test_unkeyable_input_always_runs_yosys(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    bench.run_yosys_fresh()
    bench.run_yosys_hit()
    shutil.rmtree(bench.yosys_slot_root)

    _UNKEYABLE[case](bench, monkeypatch)

    for _ in range(2):
        before = bench.yosys_calls
        _, report = bench.run()
        assert bench.yosys_calls == before + 1
        assert "yosys_reuse" not in bench.cache(report)
    assert not (bench.yosys_slot_root / "slot.json").exists()


def _fail(returncode: int = 1, *, timed_out: bool = False) -> Callable[[], SubprocessResult]:
    return lambda: SubprocessResult(returncode=returncode, timed_out=timed_out)


def _interrupt() -> SubprocessResult:
    raise KeyboardInterrupt


@pytest.mark.parametrize(
    "case", ["failed", "timed_out", "interrupted", "structure_failed", "input_changed_mid_run"]
)
def test_unfinished_yosys_stage_leaves_no_hittable_slot(bench: Bench, case: str) -> None:
    bench.run_yosys_fresh()
    bench.run_yosys_hit()
    liberty = bench.lib / _LIBERTY
    original = liberty.read_bytes()

    def edit_liberty() -> None:
        _append_bytes(liberty, b" ")

    if case == "structure_failed":
        bench.on_structure = lambda _build: SubprocessResult(returncode=1)
    else:
        bench.on_yosys = {
            "failed": _fail(),
            "timed_out": _fail(-1, timed_out=True),
            "interrupted": _interrupt,
            "input_changed_mid_run": edit_liberty,
        }[case]
    if case == "interrupted":
        with pytest.raises(KeyboardInterrupt):
            bench.run("--no-cache")
    else:
        bench.run("--no-cache")
    bench.on_yosys = bench.on_structure = None
    liberty.write_bytes(original)  # the edit and its undo: the post-run key guard

    assert not (bench.yosys_slot_root / "slot.json").exists()
    bench.run_yosys_fresh()
    bench.run_yosys_hit()


def test_no_cache_runs_yosys_and_refreshes_its_slot(bench: Bench) -> None:
    _, first = bench.run_yosys_fresh()
    bench.run_yosys_hit()

    _, refreshed = bench.run_yosys_fresh("--no-cache")
    _, reused = bench.run_yosys_hit()

    producer = refreshed["provenance"]["producer"]["run_id"]
    assert producer != first["provenance"]["producer"]["run_id"]
    assert reused["cache"]["yosys_reuse"]["producer_run_id"] == producer


def test_measurement_child_never_reuses_yosys(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bench.run_yosys_fresh()
    bench.run_yosys_hit()
    slot = _slot_files(bench)
    # What `booley measure` gives each child: a runtime dir holding the export marker.
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "commit-export").write_bytes(b"")
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(runtime))

    bench.run_yosys_fresh()
    bench.run_yosys_fresh()

    assert _slot_files(bench) == slot


def test_baseline_neither_reads_nor_writes_the_yosys_slot(bench: Bench) -> None:
    from tests.subprocess_budget import run_bounded_child

    def git(*args: str) -> None:
        identity = ["-c", "user.name=Booley", "-c", "user.email=booley@example.invalid"]
        argv = ["git", *identity, "-c", "commit.gpgsign=false", *args]
        run_bounded_child(argv, cwd=bench.root, check=True)

    git("init", "-q")
    (bench.root / ".git" / "info" / "exclude").write_bytes(b"/.booley\n/synth*\n")
    (bench.root / "rtl.v").write_bytes(b"module dut; endmodule\n")
    git("add", "rtl.v")
    git("commit", "-q", "-m", "baseline")
    bench.run_yosys_fresh()
    slot = _slot_files(bench)
    before = bench.yosys_calls

    sink = observer(bench.root, flow="synth")
    with sink.installed():
        _, report = bench.run("--baseline", "HEAD")

    fresh = ["configure", "sv2v", "yosys", "structure check", "openroad"]
    reused = ["configure", "sv2v", "yosys", "Yosys reused", "openroad", "OpenROAD reused"]
    assert shown_steps(sink) == [
        *(f"baseline: {step}" for step in fresh),
        *(f"candidate: {step}" for step in reused),
    ]
    assert bench.yosys_calls == before + 1  # the baseline's own Yosys; the candidate hits
    assert "yosys_reuse" in bench.cache(report)
    assert _slot_files(bench) == slot


def test_steps_name_no_role_without_a_baseline(bench: Bench) -> None:
    sink = observer(bench.root, flow="synth")
    with sink.installed():
        bench.run_yosys_fresh()
        bench.run_yosys_hit()
        bench.frontend = "slang"
        bench.run()
    fresh = ["configure", "sv2v", "yosys", "structure check", "openroad"]
    assert shown_steps(sink) == [*fresh, "Yosys reused", "OpenROAD reused", "read_slang check"]


def test_flag_off_runs_yosys_every_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bench = make_bench(tmp_path, monkeypatch)
    for _ in range(2):
        outcome, report = bench.run_yosys_fresh()
        assert "Yosys results reused" not in outcome.report_text
    assert not bench.yosys_slot_root.exists()
    assert bench.openroad_calls == 1  # OpenROAD reuse is unchanged: the second run hit
    assert "yosys_reuse" not in bench.cache(report)
