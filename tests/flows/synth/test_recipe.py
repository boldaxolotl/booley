"""Transport changes cannot reuse older synthesis recipe evidence."""

import dataclasses
from pathlib import Path
from types import SimpleNamespace

import pytest

from booley.core.boundary import BoundaryError
from booley.flows.synth import recipe
from booley.flows.synth.backends.openroad import ppa as openroad_ppa
from booley.flows.synth.backends.yosys import discovery
from booley.flows.synth.backends.yosys import ppa as yosys_ppa
from booley.flows.synth.recipe import (
    default_recipe_args,
    synthesis_recipe_snapshot,
    synthesis_recipe_snapshot_fingerprint,
)
from booley.flows.target_parameters import ParameterValue
from booley.fusesoc.target_setup import ResolvedFile, ResolvedTarget


@pytest.mark.parametrize("datatype,value", [("int", 12), ("str", "MAC"), ("file", "a.mem")])
def test_parameter_transport_revision_only_invalidates_string_recipes(tmp_path, datatype, value):
    resolved = SimpleNamespace(
        flow_options={"synth_mode": "logical"},
        sdc_files=(),
        build_root=tmp_path,
        vlnv="proof:lib:top:1",
        toplevel="top",
        parameters={"N": {"datatype": datatype, "paramtype": "vlogparam", "default": value}},
    )
    current = synthesis_recipe_snapshot(resolved, default_recipe_args(), target="synth")
    previous = dict(current)
    previous.pop("parameter_transport_revision", None)
    assert current["recipe_args"] == previous["recipe_args"]
    changed = synthesis_recipe_snapshot_fingerprint(
        current
    ) != synthesis_recipe_snapshot_fingerprint(previous)
    assert changed is (datatype in ("str", "file"))


def _resolved(tmp_path, *, mode: str, **flow_options):
    return SimpleNamespace(
        flow_options={"synth_mode": mode, **flow_options},
        sdc_files=(),
        build_root=tmp_path,
        vlnv="proof:lib:top:1",
        toplevel="top",
        parameters={},
    )


def _fingerprint(tmp_path, *, mode: str, profile: str | None = None, **flow_options) -> str:
    options = {"ppa_profile": profile} if profile else {}
    options.update(flow_options)
    snapshot = synthesis_recipe_snapshot(
        _resolved(tmp_path, mode=mode, **options), default_recipe_args(), target="synth"
    )
    return synthesis_recipe_snapshot_fingerprint(snapshot)


# The edited profile table is the input under test, and no public API edits it.
_YOSYS_TABLE = yosys_ppa._YOSYS_PROFILES
_OPENROAD_TABLE = openroad_ppa._PROFILES


def test_profile_table_edit_invalidates_only_recipes_that_run_it(tmp_path, monkeypatch):
    rows = [
        (_YOSYS_TABLE, "abc_delay_ps", 1234, "logical", {}, True),
        (_YOSYS_TABLE, "abc_delay_ps", 1234, "physical", {}, True),
        (_OPENROAD_TABLE, "setup_margin_ns", 0.7, "physical", {}, True),
        # Logical mode never runs OpenROAD, so its repair knobs are not recipe.
        (_OPENROAD_TABLE, "setup_margin_ns", 0.7, "logical", {}, False),
        # An override that replaces the edited field hides the edit.
        (
            _OPENROAD_TABLE,
            "setup_margin_ns",
            0.7,
            "physical",
            {"advanced_settings_openroad": {"setup_margin_ns": 0.5}},
            False,
        ),
    ]
    for table, field, value, mode, options, invalidates in rows:
        before = _fingerprint(tmp_path, mode=mode, profile="max_frequency", **options)
        with monkeypatch.context() as edit:
            edit.setitem(
                table,
                "max_frequency",
                dataclasses.replace(table["max_frequency"], **{field: value}),
            )
            after = _fingerprint(tmp_path, mode=mode, profile="max_frequency", **options)
        assert (after != before) is invalidates, (field, mode, options)


@pytest.mark.parametrize(
    ("mode", "flow_options", "call", "yosys", "openroad"),
    [
        pytest.param(
            "physical",
            {"ppa_profile": "balanced", "advanced_settings_openroad": {"repair_hold": True}},
            {},
            {},
            {"repair_hold": True},
            id="balanced-target-repair-hold",
        ),
        pytest.param(
            "logical",
            {"advanced_settings_yosys": {"abc_recipe": "fast"}},
            {},
            {"abc_recipe": "fast"},
            None,
            id="target-abc-recipe-logical",
        ),
        pytest.param(
            "physical",
            {"advanced_settings_yosys": {"abc_recipe": "fast"}},
            {},
            {"abc_recipe": "fast"},
            {},
            id="target-abc-recipe-physical",
        ),
        pytest.param(
            "physical",
            {"advanced_settings_openroad": {"repair_hold": True}},
            {"repair_hold": False},
            {},
            {"repair_hold": False},
            id="call-flag-beats-target",
        ),
        pytest.param(
            "physical",
            {
                "ppa_profile": "compact",
                "advanced_settings_yosys": {"abc_recipe": "fast"},
                "advanced_settings_openroad": {"repair_hold": True},
            },
            {"ppa_profile": "max_frequency"},
            {"abc_recipe": "balanced"},
            {"repair_hold": False, "gate_cloning": True, "utilization_pct": 40.0},
            id="call-profile-skips-target",
        ),
        pytest.param(
            "physical",
            {"advanced_settings_openroad": {"repair_hold": True}},
            {"synth_mode": "logical"},
            {},
            None,
            id="physical-target-screened-logical",
        ),
    ],
)
def test_snapshot_records_the_settings_in_effect(
    tmp_path, mode, flow_options, call, yosys, openroad
):
    args = default_recipe_args()
    vars(args).update(call)

    snapshot = synthesis_recipe_snapshot(
        _resolved(tmp_path, mode=mode, **flow_options), args, target="synth"
    )

    settings = snapshot["effective_ppa_settings"]
    screened = call.get("synth_mode") == "logical"
    assert ("openroad" in settings) is (mode == "physical" and not screened)
    assert snapshot.get("synth_mode_override") == (
        {"declared": "physical", "effective": "logical"} if screened else None
    )
    if screened:
        assert "--repair-hold" not in snapshot["recipe_args"]
    assert {k: settings["yosys"][k] for k in yosys} == yosys
    if openroad is not None:
        assert {k: settings["openroad"][k] for k in openroad} == openroad


@pytest.mark.parametrize(
    ("call", "message"),
    [
        pytest.param(
            {"setup_margin_ns": float("-inf")},
            "setup_margin_ns must be a finite number",
            id="argv-parse",
        ),
        pytest.param({"utilization_pct": float("nan")}, "utilization_pct", id="range-check"),
        pytest.param({"abc_delay_ps": 0}, "abc_delay_ps", id="abc-delay"),
        pytest.param({"utilization_pct": 150.0}, "utilization_pct", id="utilization"),
        pytest.param({"placement_density": 2.0}, "placement_density", id="density"),
        pytest.param({"setup_margin_ns": -1.0}, "setup_margin_ns", id="margin"),
        pytest.param({"repair_tns_percent": 150.0}, "repair_tns_percent", id="tns"),
    ],
)
def test_snapshot_rejects_settings_the_backend_rejects(tmp_path, call, message):
    args = default_recipe_args()
    vars(args).update(call)

    with pytest.raises(BoundaryError, match=message):
        synthesis_recipe_snapshot(_resolved(tmp_path, mode="physical"), args, target="synth")


def test_default_profile_is_resolved_when_unset(tmp_path):
    """A Target without ``ppa_profile`` fingerprints as ``balanced``."""
    assert _fingerprint(tmp_path, mode="logical") == _fingerprint(
        tmp_path, mode="logical", profile="balanced"
    )


_LIBERTY = Path("cell", "lib", "NangateOpenCellLibrary_typical_ccs.lib")


def _parameter(paramtype, datatype, default):
    return {"paramtype": paramtype, "datatype": datatype, "default": default}


_PARAMETERS = {
    "BARE": _parameter("vlogdefine", "bool", True),
    "VALUED": _parameter("vlogdefine", "int", 16),
    "UNSET": _parameter("vlogdefine", "str", ""),
    "OFF": _parameter("vlogdefine", "bool", False),
    "WIDTH": _parameter("vlogparam", "int", 8),
    "ENABLED": _parameter("vlogparam", "bool", True),
    "DISABLED": _parameter("vlogparam", "bool", False),
    "R": _parameter("vlogparam", "real", 1.25),
    "NAME": _parameter("vlogparam", "str", ' a"b\\c '),
    "FILE": _parameter("vlogparam", "file", "a.mem"),
}


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A checkout holding a Target's staged files and a Liberty under ``PRJ_LIB_DIR``."""
    root = tmp_path.resolve()
    for name in (
        "build/rtl/dut.sv",
        "build/rtl/include/defs.svh",
        "build/tb/tb.sv",
        "build/tb/tb.sdc",
        "build/constraints/dut.sdc",
        Path("pdk", _LIBERTY).as_posix(),
    ):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\n")
    monkeypatch.setenv("PRJ_LIB_DIR", str(root / "pdk"))
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    return root


def _target(project, flow_options, *, toplevel="dut", parameters=None):
    verilog = "systemVerilogSource"
    return ResolvedTarget(
        name="synth",
        vlnv="proof:lib:top:1",
        toplevel=toplevel,
        eda_tool="yosys",
        files=(
            ResolvedFile("rtl/dut.sv", verilog),
            ResolvedFile("rtl/include/defs.svh", verilog, is_include=True),
            ResolvedFile("tb/tb.sv", verilog, tags=("tb",)),
            ResolvedFile("tb/tb.sdc", "SDC", tags=("tb",)),
            ResolvedFile("constraints/dut.sdc", "SDC"),
        ),
        parameters=parameters or {},
        build_root=project / "build",
        edam_path=project / "build" / "top.eda.yml",
        flow_options=flow_options,
    )


def _spec(project, resolved, args=None):
    return recipe.synthesis_spec(
        resolved,
        args or default_recipe_args(),
        target="synth",
        project_root=project,
        report_paths=3,
    )


@pytest.mark.parametrize("mode", ["logical", "physical"])
def test_synthesis_spec_maps_the_resolved_target(project, mode):
    options = {"synth_mode": mode, "frontend": "slang", "slang_options": ["--single-unit"]}
    (project / ".booley").mkdir()

    spec = _spec(project, _target(project, options, parameters=_PARAMETERS))

    build = project / "build"
    assert spec.design_name == "dut"
    assert spec.sources == (build / "rtl" / "dut.sv",)
    assert spec.inc_dirs == (build / "rtl" / "include",)
    assert spec.defines == ("BARE", "VALUED=16")
    assert spec.params == {
        "WIDTH": "8",
        "ENABLED": "1",
        "DISABLED": "0",
        "R": "1.25",
        "NAME": ParameterValue("str", ' a"b\\c '),
        "FILE": ParameterValue("file", "a.mem"),
    }
    assert (spec.liberty, spec.liberty_found) == (project / "pdk" / _LIBERTY, True)
    assert (spec.frontend, spec.slang_options) == ("slang", ("--single-unit",))
    assert (spec.flatten, spec.target) == (True, "synth")
    assert (spec.timing.mode, spec.timing.report_paths) == (mode, 3)
    expected_sdc = (build / "constraints" / "dut.sdc",) if mode == "physical" else ()
    assert tuple(Path(path) for path in spec.timing.sdc) == expected_sdc


@pytest.mark.parametrize(
    ("options", "call", "abc", "utilization", "density", "delay", "repair_hold"),
    [
        pytest.param({}, {}, "balanced", 50.0, 0.80, None, False, id="balanced-defaults"),
        pytest.param({"ppa_profile": "compact"}, {}, None, 40.0, 0.65, None, False, id="compact"),
        pytest.param(
            {
                "advanced_settings_openroad": {"utilization_pct": 55.1234567},
                "advanced_settings_yosys": {"abc_delay_ps": 3333},
            },
            {"placement_density": 0.72, "repair_hold": True},
            "balanced",
            55.1235,
            0.72,
            3333,
            True,
            id="overrides",
        ),
    ],
)
def test_synthesis_spec_runs_the_recorded_recipe(
    project, options, call, abc, utilization, density, delay, repair_hold
):
    resolved = _target(project, options)
    args = default_recipe_args()
    vars(args).update(call)

    spec = _spec(project, resolved, args)
    snapshot = synthesis_recipe_snapshot(resolved, args, target="synth")

    assert spec.abc_recipe == abc
    assert spec.abc_delay_ps == delay
    assert spec.timing.utilization_pct == utilization
    assert spec.timing.placement_density == density
    assert spec.timing.repair_hold is repair_hold
    recorded = snapshot["effective_ppa_settings"]
    assert recorded["yosys"]["abc_delay_ps"] == delay
    assert recorded["openroad"]["utilization_pct"] == utilization
    assert recorded["openroad"]["placement_density"] == density
    if "advanced_settings_openroad" in options:
        # The recorded recipe text and the value that runs are the same number.
        assert "55.1235" in snapshot["recipe_args"]


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("no-sources", "ERROR: --extra-rtl is required (use with -t/--top to name the design)."),
        ("no-top", "ERROR: -t/--top is required."),
        ("missing-source", "ERROR: Extra RTL file not found: {build}/rtl/dut.sv"),
        ("missing-include-dir", "ERROR: Include directory not found: {build}/rtl/include"),
        ("no-liberty", "ERROR: Liberty file not found."),
    ],
    ids=["no-sources", "no-top", "missing-source", "missing-include-dir", "no-liberty"],
)
def test_synthesis_spec_rejects_missing_inputs(project, monkeypatch, case, message):
    build = project / "build"
    resolved = _target(project, {}, toplevel="" if case == "no-top" else "dut")
    if case == "no-sources":
        resolved = dataclasses.replace(resolved, files=())
    elif case == "missing-source":
        (build / "rtl" / "dut.sv").unlink()
    elif case == "missing-include-dir":
        (build / "rtl" / "include" / "defs.svh").unlink()
        (build / "rtl" / "include").rmdir()
    elif case == "no-liberty":
        monkeypatch.delenv("PRJ_LIB_DIR")
        # boundary: the Sandbox liberty install path
        monkeypatch.setattr(discovery, "DEFAULT_LIBERTY", project / "absent.lib")

    with pytest.raises(SystemExit) as caught:
        _spec(project, resolved)

    # The paths in the messages are native, so compare with one separator.
    expected = message.format(build=build.as_posix())
    assert str(caught.value.code).replace("\\", "/").startswith(expected)
