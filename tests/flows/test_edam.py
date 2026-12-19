"""Unit tests for the Edalize invocation layer (booley.flows.edam).

Two tiers:
  * pure EDAM construction + security (no Edalize import) — always run;
  * flow ``configure()`` + generated command-string assertions —
    ``importorskip("edalize")`` so they run wherever Edalize is installed
    (sandbox image / CI) and skip on a bare dev env.
"""

from __future__ import annotations

import multiprocessing
import os
import sys
from pathlib import Path
from typing import Any

import pytest

# Ensure src/ is importable (fallback when not installed via pip install -e .)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "src"))

from booley.core.build_paths import work_root_for
from booley.flows.edam import (
    EdamFile,
    EdamSecurityError,
    WorkRootLeaseError,
    build_edam,
    configure,
    work_root_lease,
)
from booley.flows.target_parameters import ParameterValue
from tests.conftest import symlink_or_skip
from tests.subprocess_budget import run_bounded_child
from tests.time_budget import hang_guard_s


def _hold_work_root(path: str, acquired, release) -> None:
    with work_root_lease(path, timeout_s=hang_guard_s()):
        acquired.set()
        if not release.wait(hang_guard_s()):
            raise TimeoutError("test did not release held work root")


def _wait_for_work_root(path: str, waiting, acquired) -> None:
    with work_root_lease(path, timeout_s=hang_guard_s(), on_wait=waiting.set):
        acquired.set()


# ---------------------------------------------------------------------------
# build_edam — structure + parameter encoding
# ---------------------------------------------------------------------------


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    """A workspace with a couple of source files and an include dir."""
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl" / "top.sv").write_text("module top; endmodule\n")
    (tmp_path / "rtl" / "pkg.v").write_text("// pkg\n")
    (tmp_path / "rtl" / "inc").mkdir()
    return tmp_path


def _sv(path: Path) -> EdamFile:
    return EdamFile(path, "systemVerilogSource")


def _edam(ws: Path, **overrides: Any) -> dict[str, Any]:
    """``build_edam`` for the workspace's ``top.sv`` with *overrides* applied."""
    options: dict[str, Any] = {
        "name": "d",
        "files": [_sv(ws / "rtl" / "top.sv")],
        "toplevel": "top",
        "eda_tool": "vivado",
        "workspace_root": ws,
    }
    options.update(overrides)
    return build_edam(**options)


def _param(datatype: str, paramtype: str, default: Any) -> dict[str, Any]:
    return {"datatype": datatype, "paramtype": paramtype, "default": default}


class TestBuildEdam:
    def test_files_keep_declared_type_and_are_absolute(self, ws: Path):
        # pkg.v is declared SystemVerilog: the declared type wins over the suffix.
        edam = _edam(
            ws,
            name="design",
            files=[EdamFile(ws / "rtl" / "top.sv", "verilogSource"), _sv(ws / "rtl" / "pkg.v")],
            eda_tool_options={"part": "xc7a35ticsg324-1L"},
        )
        assert edam["toplevel"] == "top"
        assert edam["flow_options"] == {"tool": "vivado", "part": "xc7a35ticsg324-1L"}
        names = {e["name"]: e["file_type"] for e in edam["files"]}
        assert names[str((ws / "rtl" / "top.sv").resolve())] == "verilogSource"
        assert names[str((ws / "rtl" / "pkg.v").resolve())] == "systemVerilogSource"

    def test_name_sanitized(self, ws: Path):
        assert _edam(ws, name="my design/cfg:1")["name"] == "my_design_cfg_1"

    @pytest.mark.parametrize(
        ("option", "value", "expected"),
        [
            pytest.param(
                "defines",
                ["SYNTHESIS"],
                {"SYNTHESIS": _param("bool", "vlogdefine", True)},
                id="bare-define-is-boolean",
            ),
            pytest.param(
                "defines",
                ["WIDTH=8", "MODE=fast"],
                {
                    "WIDTH": _param("int", "vlogdefine", 8),
                    "MODE": _param("str", "vlogdefine", "fast"),
                },
                id="valued-define-int-vs-str",
            ),
            pytest.param("defines", ["", "  "], {}, id="empty-defines-skipped"),
            pytest.param(
                "vlogparams",
                {"DEPTH": "16", "NAME": "abc"},
                {
                    "DEPTH": _param("int", "vlogparam", 16),
                    "NAME": _param("str", "vlogparam", "abc"),
                },
                id="vlogparams",
            ),
            pytest.param(
                "vlogparams",
                {
                    "S": ParameterValue("str", "123"),
                    "F": ParameterValue("file", "a b"),
                    "B": ParameterValue("bool", "1"),
                    "I": ParameterValue("int", "12"),
                    "R": ParameterValue("real", "1.25"),
                },
                {
                    "S": _param("str", "vlogparam", "123"),
                    "F": _param("file", "vlogparam", "a b"),
                    "B": _param("bool", "vlogparam", True),
                    "I": _param("int", "vlogparam", 12),
                    "R": _param("real", "vlogparam", 1.25),
                },
                id="explicit-target-datatypes-survive",
            ),
        ],
    )
    def test_parameters_keep_their_kind_and_type(
        self, ws: Path, option: str, value: Any, expected: dict[str, Any]
    ):
        parameters = _edam(ws, **{option: value})["parameters"]
        assert parameters == expected
        # 1 == True in dict equality: pin the default's exact type too.
        assert {k: type(v["default"]) for k, v in parameters.items()} == {
            k: type(v["default"]) for k, v in expected.items()
        }


# ---------------------------------------------------------------------------
# Security — workspace confinement + option whitelist
# ---------------------------------------------------------------------------


class TestSecurity:
    def test_file_outside_workspace_rejected(self, ws: Path, tmp_path: Path):
        outside = tmp_path.parent / "evil.sv"
        with pytest.raises(EdamSecurityError, match="outside the workspace"):
            _edam(ws, files=[_sv(outside)])

    @pytest.mark.parametrize("case", ["rtl_file", "booley_dir"])
    def test_symlink_escape_rejected(self, ws: Path, tmp_path: Path, case: str):
        if case == "rtl_file":
            secret = tmp_path.parent / "secret.sv"
            secret.write_text("module secret; endmodule\n", encoding="utf-8")
            target = ws / "rtl" / "link.sv"
            symlink_or_skip(target, secret)
        else:
            data = tmp_path.parent / f"{tmp_path.name}-linked-data"
            staged = data / "build" / "src" / "top.sv"
            staged.parent.mkdir(parents=True)
            staged.write_text("module top; endmodule\n", encoding="utf-8")
            symlink_or_skip(ws / ".booley", data, target_is_directory=True)
            target = ws / ".booley" / "build" / "src" / "top.sv"
        with pytest.raises(EdamSecurityError, match="outside the workspace"):
            _edam(ws, files=[_sv(target)])

    def test_non_whitelisted_flow_option_rejected(self, ws: Path):
        with pytest.raises(EdamSecurityError, match="not permitted"):
            _edam(
                ws,
                flow="vivado",
                eda_tool_options={"verilator_options": ["x"]},  # not allowed for vivado
            )

    @pytest.mark.parametrize("flow", ["sim", "lint", "generic", "bogus"])
    def test_unknown_flow_rejected(self, ws: Path, flow: str):
        with pytest.raises(EdamSecurityError, match="unknown flow"):
            _edam(ws, flow=flow)

    @pytest.mark.parametrize("flow", ["sim", "lint", "generic", "bogus"])
    def test_configure_rejects_unsupported_flow(self, tmp_path: Path, flow: str):
        with pytest.raises(ValueError, match="unsupported edalize flow"):
            configure(flow, {}, tmp_path / flow)


# ---------------------------------------------------------------------------
# Relocatable paths inside the Sandbox workspace
# ---------------------------------------------------------------------------


class TestRelativePaths:
    def test_relative_still_confines(self, ws: Path, tmp_path: Path):
        outside = tmp_path.parent / "evil.sv"
        with pytest.raises(EdamSecurityError):
            _edam(ws, files=[_sv(outside)], relative_to=work_root_for(ws, "lint", "cfg"))

    def test_work_root_refuses_booley_source_checkout(self, tmp_path: Path):
        source = tmp_path / "source"
        source.mkdir()
        (source / "pyproject.toml").write_text(
            "[tool.booley]\nsource_checkout = true\n", encoding="utf-8"
        )

        with pytest.raises(RuntimeError, match="cannot be initialized or used as a Project"):
            work_root_for(source, "lint", "cfg")
        assert not (source / ".booley").exists()

    def test_relative_configure_relocatable(self, ws: Path):
        pytest.importorskip("edalize")
        work_root = work_root_for(ws, "fpga", "cfg")
        edam = _edam(
            ws,
            name="design",
            flow="vivado",
            relative_to=work_root,
            eda_tool_options={"part": "xc7a35ticsg324-1L"},
        )
        configure("vivado", edam, work_root)
        tcl = (work_root / "design.tcl").read_text(encoding="utf-8")
        # The .tcl carries a relative path, not an absolute workspace path.
        assert str(ws) not in tcl
        assert "../" in tcl
        assert "xc7a35ticsg324-1L" in tcl


# ---------------------------------------------------------------------------
# Work-root ownership
# ---------------------------------------------------------------------------


class TestWorkRootLease:
    def test_open_failure_is_an_infrastructure_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        def fail_open(*_args, **_kwargs):
            raise OSError("cannot open lock")

        monkeypatch.setattr(Path, "open", fail_open)

        with (
            pytest.raises(WorkRootLeaseError, match="cannot open lock"),
            work_root_lease(tmp_path / "synth" / "toy", timeout_s=0),
        ):
            pytest.fail("unreachable")

    def test_acquisition_failure_is_an_infrastructure_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        def fail_acquire(*_args, **_kwargs):
            raise OSError("cannot acquire lock")

        monkeypatch.setattr(
            "booley.flows.edam.wait_for_file_lock", fail_acquire
        )  # boundary: OS file-lock acquisition error

        with (
            pytest.raises(WorkRootLeaseError, match="cannot acquire lock"),
            work_root_lease(tmp_path / "synth" / "toy", timeout_s=0),
        ):
            pytest.fail("unreachable")

    def test_same_root_is_exclusive_across_processes(self, tmp_path: Path):
        work_root = tmp_path / "synth" / "toy"
        source_root = Path(__file__).resolve().parents[2] / "src"
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            part for part in (str(source_root), env.get("PYTHONPATH", "")) if part
        )
        probe = (
            "from pathlib import Path\n"
            "import sys\n"
            "from booley.flows.edam import WorkRootLeaseError, work_root_lease\n"
            "try:\n"
            "    with work_root_lease(Path(sys.argv[1]), timeout_s=0):\n"
            "        print('acquired')\n"
            "except WorkRootLeaseError:\n"
            "    print('busy')\n"
        )

        with work_root_lease(work_root, timeout_s=hang_guard_s()):
            result = run_bounded_child(
                [sys.executable, "-c", probe, str(work_root)], check=True, env=env
            )

        assert result.stdout.strip() == "busy"

    def test_different_roots_remain_independent(self, tmp_path: Path):
        first = tmp_path / "synth" / "first"
        second = tmp_path / "synth" / "second"

        with (
            work_root_lease(first, timeout_s=hang_guard_s()),
            work_root_lease(second, timeout_s=0) as leased,
        ):
            assert leased == second.resolve()

    def test_sanitized_target_collision_uses_one_lease(self, ws: Path):
        slash = work_root_for(ws, "synth", "toy/target")
        colon = work_root_for(ws, "synth", "toy:target")
        assert slash == colon

        with (
            work_root_lease(slash, timeout_s=hang_guard_s()),
            pytest.raises(WorkRootLeaseError),
            work_root_lease(colon, timeout_s=0),
        ):
            pytest.fail("unreachable")

    def test_waiter_acquires_after_holder_releases(self, tmp_path: Path):
        ctx = multiprocessing.get_context("spawn")
        holder_acquired = ctx.Event()
        release_holder = ctx.Event()
        waiter_blocked = ctx.Event()
        waiter_acquired = ctx.Event()
        work_root = str(tmp_path / "synth" / "toy")
        holder = ctx.Process(
            target=_hold_work_root, args=(work_root, holder_acquired, release_holder)
        )
        waiter = ctx.Process(
            target=_wait_for_work_root, args=(work_root, waiter_blocked, waiter_acquired)
        )
        holder.start()
        try:
            assert holder_acquired.wait(hang_guard_s())
            waiter.start()
            assert waiter_blocked.wait(hang_guard_s())
            assert not waiter_acquired.is_set()
            release_holder.set()
            assert waiter_acquired.wait(hang_guard_s())
        finally:
            release_holder.set()
            holder.join(hang_guard_s())
            waiter.join(hang_guard_s())
            if holder.is_alive():
                holder.terminate()
                holder.join(hang_guard_s())
            if waiter.is_alive():
                waiter.terminate()
                waiter.join(hang_guard_s())

        assert holder.exitcode == 0
        assert waiter.exitcode == 0

    def test_owner_exit_releases_lease(self, tmp_path: Path):
        ctx = multiprocessing.get_context("spawn")
        acquired = ctx.Event()
        never_release = ctx.Event()
        work_root = tmp_path / "synth" / "toy"
        holder = ctx.Process(
            target=_hold_work_root, args=(str(work_root), acquired, never_release)
        )
        holder.start()
        assert acquired.wait(hang_guard_s())
        holder.terminate()
        holder.join(hang_guard_s())
        assert not holder.is_alive()

        with work_root_lease(work_root, timeout_s=hang_guard_s()) as leased:
            assert leased == work_root.resolve()

    def test_body_exception_releases_lease(self, tmp_path: Path):
        work_root = tmp_path / "synth" / "toy"

        with (
            pytest.raises(RuntimeError, match="body failed"),
            work_root_lease(work_root, timeout_s=hang_guard_s()),
        ):
            raise RuntimeError("body failed")

        with work_root_lease(work_root, timeout_s=0) as leased:
            assert leased == work_root.resolve()
