from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest

from booley.config.project_config import load_test_configuration_field
from booley.flows.sim.coverage_invocation import (
    CoverageInvocationRequest,
    CoverageProjectContext,
    prepare_coverage_invocation,
)
from booley.flows.sim.coverage_policy import CoverageCriterion, CoverageThreshold
from booley.flows.sim.coverage_record import DurableTargetIdentity
from booley.targets.catalog import PreparedTargetSelection
from tests.subprocess_budget import run_bounded_child


def project(root: Path, tools: tuple[str, ...] = ("verilator",)) -> CoverageProjectContext:
    if not (root / ".git").exists():
        run_bounded_child(["git", "-C", str(root), "init", "-q"], check=True)
    (root / "rtl").mkdir()
    (root / "rtl/counter.sv").write_text("module counter; endmodule\n")
    targets = "".join(
        f"  sim_{i}:\n    flow: sim\n    default_tool: {tool}\n"
        f"    flow_options: {{tool: {tool}}}\n"
        "    filesets: [rtl]\n    toplevel: counter\n"
        for i, tool in enumerate(tools)
    )
    (root / "counter.core").write_text(
        "CAPI=2:\nname: acme:demo:counter:1\nfilesets:\n  rtl:\n"
        "    files: [rtl/counter.sv]\n    file_type: systemVerilogSource\n"
        f"targets:\n{targets}"
    )
    return CoverageProjectContext(
        root, root / "project-data", {f"sim_{i}": ("reset", "wrap") for i in range(len(tools))}
    )


def _criterion(tests: tuple[str, ...] | None) -> CoverageCriterion:
    return CoverageCriterion(
        DurableTargetIdentity("acme:demo:counter:1#sim_0"),
        (CoverageThreshold("line", Fraction(100)),),
        tests,
    )


def test_coverage_context_prefers_checkout_local_project_data(tmp_path, monkeypatch):
    from booley.core.booley_dir import BooleyPaths
    from booley.flows.sim import coverage_invocation

    checkout = tmp_path / "checkout"
    local_project_data = checkout / ".booley"
    local_project_data.mkdir(parents=True)
    unrelated = tmp_path / "unrelated-project-data"
    unrelated.mkdir()
    monkeypatch.setenv("BOOLEY_DIR", str(unrelated))
    assert BooleyPaths.from_ambient().checkout_dir == unrelated.resolve()
    monkeypatch.setattr(coverage_invocation, "load_test_configuration_field", lambda *_args: {})

    context = coverage_invocation.coverage_project_context(checkout)

    assert context.project_data_repository == local_project_data / "config"


def test_preflight_resolves_full_suite_without_creating_artifacts(tmp_path: Path) -> None:
    context = project(tmp_path)
    before = set(tmp_path.rglob("*"))
    result = prepare_coverage_invocation(CoverageInvocationRequest(("sim_0",)), context)
    assert result.findings == ()
    assert result.plan is not None
    assert result.plan.targets[0].selected_tests == ("reset", "wrap")
    assert result.plan.targets[0].handle.identity == "acme:demo:counter:1#sim_0"
    assert set(tmp_path.rglob("*")) == before


def test_preflight_aggregates_invalid_targets_and_rejects_mixed_tools_atomically(
    tmp_path: Path,
) -> None:
    context = project(tmp_path, ("verilator", "icarus"))
    before = set(tmp_path.rglob("*"))
    result = prepare_coverage_invocation(
        CoverageInvocationRequest(("sim_0", "sim_1", "missing")), context
    )
    assert result.plan is None
    assert {finding.code for finding in result.findings} == {
        "COV_TARGET_INVALID",
        "COV_TOOL_UNSUPPORTED",
    }
    assert set(tmp_path.rglob("*")) == before


def test_criterion_never_selects_coverage_tests(tmp_path: Path) -> None:
    context = project(tmp_path)
    criterion = _criterion(("wrap",))
    context = replace(context, criteria={"coverage_sim_0": criterion})
    prepared = prepare_coverage_invocation(CoverageInvocationRequest(("sim_0",)), context)
    assert prepared.plan.targets[0].selected_tests == ("reset", "wrap")
    assert prepared.plan.targets[0].criterion == criterion
    explicit = prepare_coverage_invocation(
        CoverageInvocationRequest(("sim_0",), ("reset",)), context
    )
    assert explicit.plan.targets[0].selected_tests == ("reset",)
    assert explicit.plan.targets[0].criterion == criterion


def test_prepared_selection_keeps_catalog_and_ordered_handles_together(tmp_path: Path) -> None:
    context = project(tmp_path, ("verilator", "verilator"))
    selection = PreparedTargetSelection.resolve(tmp_path, "sim_1,sim_0", for_flow="sim")

    prepared = prepare_coverage_invocation(
        CoverageInvocationRequest(("ignored",)), context, selection=selection
    )

    assert [target.handle.name for target in prepared.plan.targets] == ["sim_1", "sim_0"]


@pytest.mark.parametrize(
    "tests,declared",
    [((), ("reset",)), (("unknown",), ("reset",)), (("reset", "reset"), ("reset",)), (None, ())],
)
def test_preflight_rejects_empty_duplicate_or_unregistered_tests(tmp_path, tests, declared):
    context = replace(project(tmp_path), test_names={"sim_0": declared})
    result = prepare_coverage_invocation(CoverageInvocationRequest(("sim_0",), tests), context)
    assert result.plan is None
    assert any(item.code == "COV_SUITE_INVALID" for item in result.findings)


@pytest.mark.parametrize(
    "hooks,reset", [("[write_hook]", False), ("[start_hook, write_hook]", True)]
)
def test_custom_main_hook_errors_are_atomic_preflight_errors(tmp_path, hooks, reset):
    context = project(tmp_path)
    path = tmp_path / "counter.core"
    (tmp_path / "main.cpp").write_text("int main() { return 0; }\n")
    data = path.read_text().replace(
        "files: [rtl/counter.sv]", "files: [rtl/counter.sv, {main.cpp: {file_type: cppSource}}]"
    )
    coverage = f"reset_included: {str(reset).lower()}, custom_main_hooks: {hooks}"
    data = data.replace(
        "flow_options: {tool: verilator}",
        f"flow_options: {{tool: verilator, booley: {{coverage: {{{coverage}}}}}}}",
    )
    path.write_text(data)
    result = prepare_coverage_invocation(CoverageInvocationRequest(("sim_0",)), context)
    assert result.plan is None
    assert any("HOOK" in item.code for item in result.findings)


def test_suite_reads_the_qualified_section_of_its_core(tmp_path: Path) -> None:
    context = replace(project(tmp_path), test_names={"acme:demo:counter#sim_0": ("reset", "wrap")})
    prepared = prepare_coverage_invocation(CoverageInvocationRequest(("sim_0",)), context)
    assert prepared.plan is not None
    assert prepared.plan.targets[0].selected_tests == ("reset", "wrap")


def test_suite_never_mixes_the_qualified_and_bare_sections(tmp_path: Path) -> None:
    booley_dir = tmp_path / ".booley"
    (booley_dir / "config").mkdir(parents=True, exist_ok=True)
    (booley_dir / "config" / "booley.toml").write_text("[project]\n", encoding="utf-8")
    # The qualified section declares no ``tests``: the bare section's must not fill in.
    (booley_dir / "config" / "tests.toml").write_text(
        '["acme:demo:counter#sim_0"]\nenv = { A = "1" }\n[sim_0]\ntests = ["reset"]\n',
        encoding="utf-8",
    )
    tests = load_test_configuration_field(tmp_path, "tests")
    context = replace(project(tmp_path), test_names=tests)
    prepared = prepare_coverage_invocation(CoverageInvocationRequest(("sim_0",)), context)
    assert [finding.code for finding in prepared.findings] == ["COV_SUITE_INVALID"]


@pytest.mark.parametrize(
    ("requested", "criterion_tests", "expected"),
    [
        pytest.param(None, False, ("reset",), id="unfiltered"),
        pytest.param(("wrap",), False, ("wrap",), id="explicit-skipped-test"),
        pytest.param(("reset", "wrap"), False, ("reset", "wrap"), id="explicit-all"),
        pytest.param(None, ("wrap",), ("reset",), id="criterion-names-skipped-test"),
        pytest.param(None, None, ("reset",), id="all-tests-criterion"),
    ],
)
def test_configured_skips_apply_unless_the_request_names_the_test(
    tmp_path: Path, requested, criterion_tests, expected
) -> None:
    context = replace(project(tmp_path), skipped_tests={"sim_0": ("wrap",)})
    if criterion_tests is not False:
        context = replace(context, criteria={"coverage_sim_0": _criterion(criterion_tests)})
    prepared = prepare_coverage_invocation(
        CoverageInvocationRequest(("sim_0",), tests=requested), context
    )
    assert prepared.plan.targets[0].selected_tests == expected


def test_criterion_listing_unregistered_test_fails_preflight(tmp_path: Path) -> None:
    criterion = _criterion(("ghost",))
    context = replace(project(tmp_path), criteria={"coverage_sim_0": criterion})
    result = prepare_coverage_invocation(CoverageInvocationRequest(("sim_0",)), context)
    assert result.plan is None
    assert {finding.code for finding in result.findings} == {"COV_SUITE_INVALID"}


def test_coverage_selection_sorts_input_and_registry_order(tmp_path: Path) -> None:
    context = replace(project(tmp_path), test_names={"sim_0": ("gap", "full")})
    for tests in (("gap", "full"), ("full", "gap"), None):
        prepared = prepare_coverage_invocation(
            CoverageInvocationRequest(("sim_0",), tests), context
        )
        assert prepared.findings == ()
        assert prepared.plan is not None
        assert prepared.plan.targets[0].selected_tests == ("full", "gap")


def _gated_context(tmp_path: Path) -> CoverageProjectContext:
    from booley.flows.sim.coverage_waivers import CoverageWaiverConfig

    criterion = _criterion(None)
    return replace(
        project(tmp_path),
        criteria={"coverage_sim_0": criterion},
        waiver_config=CoverageWaiverConfig("rtl_repository", "waivers"),
    )


@pytest.mark.parametrize("gated", [True, False], ids=["gated", "ungated"])
def test_no_waivers_drops_waiver_config(tmp_path: Path, gated: bool) -> None:
    context = _gated_context(tmp_path)
    if not gated:
        context = replace(context, criteria={})
    result = prepare_coverage_invocation(
        CoverageInvocationRequest(("sim_0",), no_waivers=True), context
    )
    assert result.findings == ()
    target = result.plan.targets[0]
    assert (target.criterion is not None) is gated
    assert target.waiver_config is None


def test_default_request_keeps_context_waiver_config(tmp_path: Path) -> None:
    context = _gated_context(tmp_path)
    result = prepare_coverage_invocation(CoverageInvocationRequest(("sim_0",)), context)
    assert result.plan.targets[0].waiver_config == context.waiver_config


def test_coverage_preflight_digest_binds_closure_and_target_definition(tmp_path: Path) -> None:
    from booley.flows.sim.coverage_provenance import coverage_preflight_digest

    result = prepare_coverage_invocation(CoverageInvocationRequest(("sim_0",)), project(tmp_path))
    assert result.plan is not None
    plan = result.plan.targets[0]
    assert {"counter.core", "rtl/counter.sv"} <= set(plan.compile_surface)
    digest = coverage_preflight_digest(plan)
    for changed in (
        replace(plan, source_closure={"rtl": (), "testbench": ()}),
        replace(plan, target_fingerprint="sha256:" + "0" * 64),
        replace(plan, compile_surface={}),
    ):
        assert coverage_preflight_digest(changed) != digest


@pytest.mark.parametrize(
    ("break_project", "path"),
    [
        pytest.param(lambda root: (root / "rtl/counter.sv").unlink(), "rtl/counter.sv", id="gone"),
        pytest.param(
            lambda root: (root / "counter.core").write_bytes(b"\xff\xfe\x81"),
            "counter.core",
            id="undecodable-core",
        ),
    ],
)
def test_drift_names_the_changed_path(tmp_path: Path, break_project, path: str) -> None:
    from booley.flows.sim.coverage_provenance import (
        CoverageSourceDriftError,
        validate_coverage_sources,
    )

    result = prepare_coverage_invocation(CoverageInvocationRequest(("sim_0",)), project(tmp_path))
    assert result.plan is not None
    plan = result.plan.targets[0]
    validate_coverage_sources(plan)
    break_project(tmp_path)

    with pytest.raises(CoverageSourceDriftError) as refused:
        validate_coverage_sources(plan)

    assert refused.value.path == path


def test_drift_to_a_symlinked_source_names_the_source(tmp_path: Path) -> None:
    from booley.flows.sim.coverage_provenance import (
        CoverageSourceDriftError,
        validate_coverage_sources,
    )

    result = prepare_coverage_invocation(CoverageInvocationRequest(("sim_0",)), project(tmp_path))
    assert result.plan is not None
    source = tmp_path / "rtl/counter.sv"
    source.rename(tmp_path / "rtl/real.sv")
    try:
        source.symlink_to("real.sv")
    except OSError:
        pytest.skip("symlinks are unavailable")

    with pytest.raises(CoverageSourceDriftError) as refused:
        validate_coverage_sources(result.plan.targets[0])

    assert refused.value.path == "rtl/counter.sv"


def test_drift_that_leaves_the_target_unresolvable_names_its_core(tmp_path: Path) -> None:
    from booley.flows.sim.coverage_provenance import (
        CoverageSourceDriftError,
        validate_coverage_sources,
    )

    context = project(tmp_path)
    (tmp_path / "dep.core").write_bytes(b"CAPI=2:\nname: acme:demo:dep:1\n")
    core = tmp_path / "counter.core"
    core.write_text(
        core.read_text(encoding="utf-8").replace(
            "file_type: systemVerilogSource\n",
            "file_type: systemVerilogSource\n    depend: ['acme:demo:dep:1']\n",
        ),
        encoding="utf-8",
    )
    result = prepare_coverage_invocation(CoverageInvocationRequest(("sim_0",)), context)
    assert result.plan is not None
    (tmp_path / "dep.core").unlink()

    with pytest.raises(CoverageSourceDriftError) as refused:
        validate_coverage_sources(result.plan.targets[0])

    assert refused.value.path == "counter.core"
