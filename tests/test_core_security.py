"""Tests for core_security: structural ``.core`` security validation (ADR 0022 dec 21).

These tests cover the two deterministic structural rules: reject ``fpga``
implementation hooks and reject expr-params, along with ``audit_scope``
filtering and its no-seeds fallback.
"""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

import pytest
import yaml

from booley.fusesoc.core_security import CoreViolation, validate_core, validate_project_cores
from booley.targets.catalog import TargetCatalog


def _doc(text: str) -> dict:
    """Parse a CAPI2 .core body into a dict (the leading marker is a harmless key)."""
    return yaml.safe_load(textwrap.dedent(text))


def _kinds(violations: list[CoreViolation]) -> set[str]:
    return {v.kind for v in violations}


# A clean sim core: verilator, tagged TB, literal params, no imperative sections.
_CLEAN = """\
    CAPI=2:
    name: ::demo:0
    filesets:
      rtl:
        files:
          - rtl/counter.sv: {file_type: systemVerilogSource}
      tb:
        files:
          - tb/tb_counter.sv: {file_type: systemVerilogSource}
        tags: [tb]
    parameters:
      WIDTH:
        datatype: int
        paramtype: vlogparam
        default: 16
    targets:
      sim:
        flow: sim
        flow_options: {tool: verilator}
        filesets: [rtl, tb]
        toplevel: tb_counter
"""

_FPGA_HOOK_CORE = """\
    CAPI=2:
    name: ::demo:0
    targets:
      impl:
        flow: generic
        flow_options: {tool: vivado}
        filesets: [rtl]
        hooks:
          post_build: [run_bitstream]
"""


def test_clean_core_passes(tmp_path: Path):
    assert validate_core(_doc(_CLEAN), core_file=tmp_path / "d.core") == []

    imperative_doc = _doc(
        """\
        CAPI=2:
        name: ::demo:0
        generators:
          make_pkg:
            interpreter: python3
            command: rtl/gen.py
        scripts:
          seed:
            cmd: [python3, tb/seed.py]
        targets:
          sim:
            flow: sim
            flow_options: {tool: verilator}
            generate: [make_pkg]
            hooks:
              pre_run: [seed]
        """
    )
    assert validate_core(imperative_doc, core_file=tmp_path / "imperative.core") == []

    validate_core_any: Any = validate_core
    with pytest.raises(TypeError):
        validate_core_any(_doc(_CLEAN), core_file=tmp_path / "d.core", project_root=tmp_path)
    with pytest.raises(TypeError):
        validate_core_any(_doc(_CLEAN), core_file=tmp_path / "d.core", scope=["rtl/*"])
    validate_project_cores_any: Any = validate_project_cores
    with pytest.raises(TypeError):
        validate_project_cores_any(tmp_path, scope=["rtl/*"])


def _target(name: str, **fields: Any) -> dict[str, Any]:
    return {"name": "::demo:0", "targets": {name: fields}}


@pytest.mark.parametrize(
    ("name", "target", "expected"),
    [
        pytest.param(
            "impl",
            {
                "flow": "generic",
                "flow_options": {"tool": "vivado"},
                "hooks": {"post_build": ["run_bitstream"]},
            },
            {"fpga_hook"},
            id="fpga-impl-hook",
        ),
        # The axis classifies a target as fpga, whatever tool resolves it (33c664cf0).
        pytest.param(
            "fpga_core",
            {
                "flow": "generic",
                "flow_options": {"tool": "verilator"},
                "hooks": {"post_build": ["run_bitstream"]},
            },
            {"fpga_hook"},
            id="fpga-axis-with-verilator",
        ),
        pytest.param(
            "synth_core",
            {
                "flow": "generic",
                "flow_options": {"tool": "vivado"},
                "hooks": {"post_build": ["run_synthesis"]},
            },
            set(),
            id="non-fpga-axis-with-vivado",
        ),
        # Generators run at resolution time (in-sandbox), so fpga_impl may use them.
        pytest.param(
            "impl",
            {"flow": "generic", "flow_options": {"tool": "vivado"}, "generate": ["make_xdc"]},
            set(),
            id="fpga-generator",
        ),
        # Non-fpga Target hooks are allowed by the fpga_hook structural check.
        pytest.param(
            "sim",
            {
                "flow": "sim",
                "flow_options": {"tool": "verilator"},
                "hooks": {"pre_run": ["seed_rng"]},
            },
            set(),
            id="sim-hook",
        ),
        # Xcelium is no longer a supported execution path: core validation keeps no host
        # execution classification, and the Flow eligibility gate rejects the target.
        pytest.param(
            "sim_xcelium",
            {
                "flow": "sim",
                "flow_options": {"tool": "xcelium"},
                "hooks": {"pre_run": ["seed_rng"]},
            },
            set(),
            id="unsupported-sim-hook",
        ),
        pytest.param(
            "impl", {"flow_options": {"tool": "vivado"}, "hooks": {}}, set(), id="empty-hooks"
        ),
        # The EDA tool comes from default_tool when flow_options.tool is absent.
        pytest.param(
            "impl",
            {"default_tool": "vivado", "hooks": {"post_run": ["x"]}},
            {"fpga_hook"},
            id="default-tool",
        ),
    ],
)
def test_fpga_hook_rule(name: str, target: dict[str, Any], expected: set[str]):
    violations = validate_core(_target(name, **target), core_file=Path("d.core"))

    assert _kinds(violations) == expected
    for violation in violations:
        assert violation.target == name
        assert next(iter(target["hooks"])) in violation.message


_LITERAL_PARAMS = {
    "A": {"datatype": "int", "paramtype": "vlogparam", "default": 1},
    "B": {"datatype": "str", "paramtype": "vlogparam", "default": "hi"},
    "C": {"datatype": "bool", "paramtype": "vlogparam", "default": True},
    "D": {"datatype": "real", "paramtype": "vlogparam", "default": 1.5},
    "E": {"datatype": "file", "paramtype": "vlogparam", "default": "x.mem"},
}


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        (_LITERAL_PARAMS, set()),
        (
            {"MODE": {"datatype": "expr", "paramtype": "vlogparam", "default": "pkg::Fast"}},
            {"expr_param"},
        ),
        # A hand-migration that transcribed configs.toml's {kind: expr} verbatim.
        ({"MODE": {"kind": "expr", "value": "pkg::Fast"}}, {"expr_param"}),
        # Nothing to validate: no datatype and no kind marker.
        ({"P": {"paramtype": "vlogparam", "default": 1}}, set()),
    ],
    ids=["literal", "expr-datatype", "legacy-kind", "no-datatype"],
)
def test_expr_param_rule(params: dict[str, Any], expected: set[str]):
    doc = {
        "name": "::demo:0",
        "parameters": params,
        "targets": {"sim": {"flow_options": {"tool": "verilator"}}},
    }

    violations = validate_core(doc, core_file=Path("d.core"))

    assert _kinds(violations) == expected
    for violation in violations:
        assert "MODE" in violation.message
        assert violation.target is None


class TestProjectLevel:
    def test_validate_project_cores_aggregates(self, tmp_path: Path):
        (tmp_path / "a.core").write_text(textwrap.dedent(_FPGA_HOOK_CORE), encoding="utf-8")
        (tmp_path / "b.core").write_text(
            textwrap.dedent(
                """\
                CAPI=2:
                name: ::demo2:0
                parameters:
                  M: {datatype: expr, default: x}
                targets:
                  sim: {flow_options: {tool: verilator}}
            """
            ),
            encoding="utf-8",
        )
        v = validate_project_cores(tmp_path)
        assert _kinds(v) == {"fpga_hook", "expr_param"}

    def test_build_trees_skipped(self, tmp_path: Path):
        # A .core copied into a build/ tree is a resolution artifact, not a source.
        build = tmp_path / "build" / "x"
        build.mkdir(parents=True)
        (build / "stale.core").write_text(textwrap.dedent(_FPGA_HOOK_CORE), encoding="utf-8")
        assert validate_project_cores(tmp_path) == []


class TestFuseSocScopedAudit:
    """When [fusesoc] scopes the Target namespace, the audit follows only the
    selectable Targets' dependency closure — structural violations in an
    unreachable core are excluded when ``audit_scope`` is provided, and flagged
    when no seed Targets exist (SETUP-19)."""

    @staticmethod
    def _write_multicore(tmp_path: Path) -> None:
        # A selectable core (top) that depends on `dep`, plus an unreachable
        # `rogue` core carrying structural violations (`fpga_hook` and `expr_param`).
        (tmp_path / "top").mkdir()
        (tmp_path / "top" / "top.core").write_text(
            textwrap.dedent(
                """\
                CAPI=2:
                name: acme:lib:top:0
                filesets:
                  rtl:
                    files:
                      - top.sv: {file_type: systemVerilogSource}
                    depend: [acme:lib:dep]
                targets:
                  sim:
                    flow: sim
                    flow_options: {tool: verilator}
                    filesets: [rtl]
                """
            ),
            encoding="utf-8",
            newline="\n",
        )
        (tmp_path / "dep").mkdir()
        (tmp_path / "dep" / "dep.core").write_text(
            textwrap.dedent(
                """\
                CAPI=2:
                name: acme:lib:dep:0
                filesets:
                  rtl:
                    files:
                      - dep.sv: {file_type: systemVerilogSource}
                targets:
                  default:
                    filesets: [rtl]
                """
            ),
            encoding="utf-8",
            newline="\n",
        )
        (tmp_path / "rogue.core").write_text(
            textwrap.dedent(
                """\
                CAPI=2:
                name: acme:lib:rogue:0
                parameters:
                  MODE: {datatype: expr, paramtype: vlogparam, default: "pkg::Fast"}
                targets:
                  sim:
                    flow_options: {tool: verilator}
                  impl:
                    flow: generic
                    flow_options: {tool: vivado}
                    hooks:
                      post_build: [run_bitstream]
                """
            ),
            encoding="utf-8",
            newline="\n",
        )

    def test_unselectable_core_violations_not_flagged_when_scoped(self, tmp_path: Path):
        self._write_multicore(tmp_path)
        handle = TargetCatalog.build(tmp_path).select("top#sim")
        violations = validate_project_cores(
            tmp_path, audit_scope=TargetCatalog.build(tmp_path).core_closure([handle])
        )
        assert violations == []

    def test_unselectable_core_violations_flagged_without_scope(self, tmp_path: Path):
        # Same tree, no seed Targets → every core audited → rogue's structural
        # violations are both reported.
        self._write_multicore(tmp_path)
        violations = validate_project_cores(tmp_path)
        assert _kinds(violations) == {"fpga_hook", "expr_param"}
        assert all(v.core_file.name == "rogue.core" for v in violations)
