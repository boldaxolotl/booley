"""Cases from ``test_target_catalog.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from booley.fusesoc import fusesoc_registry
from booley.harness import doctor
from booley.targets.catalog import TargetCatalog
from tests.conftest import require_symlinks, symlink_or_skip


def _author_alias_core(root: Path, layout: str) -> tuple[str, str]:
    core_root = root / "nested" if layout == "nested" else root
    core_root.mkdir(exist_ok=True)
    for directory, module in (("rtl", "dut"), ("tb", "tb")):
        (core_root / directory).mkdir()
        (core_root / directory / f"{module}.sv").write_text(f"module {module}; endmodule\n")
    tb_decl = "tb/tb.sv"
    prefix = "nested/" if layout == "nested" else ""
    if layout in {"recursive", "declared"}:
        require_symlinks(root)
        if layout == "recursive":
            (root / "lib").mkdir()
            symlink_or_skip(root / "lib/self", Path(".."), target_is_directory=True)
            assert (root / "lib/self").is_dir()
            assert (root / "lib/self").resolve() == root.resolve()
            prefix = "lib/self/"
        else:
            symlink_or_skip(root / "rtl/tblink", "../tb", target_is_directory=True)
            tb_decl = "rtl/tblink/tb.sv"
    (core_root / "design.core").write_text(
        "CAPI=2:\nname: ::alias_dut:0\nfilesets:\n"
        "  rtl:\n    files: [rtl/dut.sv]\n    file_type: systemVerilogSource\n"
        f"  tb:\n    files: [{tb_decl}: {{copyto: copied/tb.sv}}]\n    tags: [tb]\n"
        "    file_type: systemVerilogSource\ntargets:\n"
        "  sim_dut:\n    flow: sim\n    flow_options: {tool: icarus}\n"
        "    filesets: [rtl, tb]\n    toplevel: tb\n"
    )
    return prefix, tb_decl


@pytest.mark.parametrize("layout", ["control", "recursive", "declared", "nested"])
@pytest.mark.parametrize("strip_tags", [False, True])
def test_catalog_restores_tb_tags_across_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str, strip_tags: bool
) -> None:
    root = tmp_path
    prefix, tb_decl = _author_alias_core(root, layout)
    if layout == "recursive":
        original_plan = fusesoc_registry.prepare_core_library_plan

        def with_alias_library(project_root):
            plan = original_plan(project_root)
            return replace(
                plan,
                roots=(*plan.roots, root / "lib/self"),
                ignored_dirs=(*plan.ignored_dirs, frozenset({str((root / "lib").resolve())})),
            )

        # Real duplicate-core discovery, independent of platform traversal order.
        monkeypatch.setattr(fusesoc_registry, "prepare_core_library_plan", with_alias_library)
    stripped_calls = []
    if strip_tags:
        from fusesoc.capi2.core import CoreInterface as Core

        original = Core.get_files

        def other_tags_only(self, flags):
            stripped_calls.append(self)
            return [{**item, "tags": ["other"]} for item in original(self, flags)]

        # FuseSoC drops the tb tag; inspection restores it beside the kept tags.
        monkeypatch.setattr(Core, "get_files", other_tags_only)
    catalog = TargetCatalog.build(root)
    inspection = catalog.inspect(catalog.select("sim_dut"))
    if strip_tags:
        assert stripped_calls
    assert tuple(item.path for item in inspection.inputs) == (
        prefix + "rtl/dut.sv",
        prefix + tb_decl,
    )
    assert inspection.rtl_files == (prefix + "rtl/dut.sv",)
    assert inspection.tb_files == (prefix + tb_decl,)
    assert inspection.inputs[1].tags == (("other", "tb") if strip_tags else ("tb",))
    assert inspection.inputs[1].attributes["copyto"] == "copied/tb.sv"
    assert all(item.file_type == "systemVerilogSource" for item in inspection.inputs)
    passed, failed = [], []
    # private: Doctor runs this check only inside a whole run_doctor_result, whose
    # host checks need the Doctor tests' environment patches (tests/harness).
    doctor._check_sim_target_tb_staging(  # pyright: ignore[reportPrivateUsage]
        "sim_dut", inspection.sources, passed.append, lambda *args: failed.append(args)
    )
    assert passed == ["sim Target 'sim_dut' TB fileset tagged"]
    assert failed == []
