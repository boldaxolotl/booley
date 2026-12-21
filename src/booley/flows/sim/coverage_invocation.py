"""Read-only all-Target preparation for an explicit Coverage Record invocation."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from booley.config.coverage_waiver_inputs import parse_coverage_waiver_config
from booley.config.project_config import (
    TargetFieldMap,
    load_test_configuration_field,
    lookup_target_section,
)
from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.core.boundary import require_dict
from booley.core.config_paths import resolve_toml
from booley.core.timefmt import utc_now_rfc3339
from booley.flows.test_runs import TestRun
from booley.targets.catalog import PreparedTargetSelection, TargetCatalog
from booley.targets.domain import FuseSocError, TargetHandle, immutable_mapping

from .build_session import SimulationBuildSlotError, project_compile_surface
from .coverage_json import FrozenJson, freeze_coverage_mapping
from .coverage_policy import CoverageCriterion
from .coverage_provenance import coverage_digest, coverage_source_closure
from .coverage_record import CoverageFinding, DurableTargetIdentity
from .coverage_source_gaps import rtl_module_candidates
from .coverage_waivers import CoverageRepositoryRoots, CoverageWaiverConfig, WaiverSet
from .verilator_coverage import CoverageCollectionRequest, coverage_request_finding
from .verilator_coverage_execution import prepare_coverage_collection


@dataclass(frozen=True)
class CoverageInvocationRequest:
    """Explicit coverage selection; absent test names mean the registered suite minus skips.

    ``test_runs`` holds the concrete Test Runs already resolved for a Target
    (ADR 0072), keyed by Target selector; they replace ``tests`` for that
    Target, and several may be runs of one Test. A Target without an entry
    runs each selected Test as its default Test Variant at the Default Seed.
    """

    targets: tuple[str, ...]
    tests: tuple[str, ...] | None = None
    test_runs: Mapping[str, tuple[TestRun, ...]] = field(default_factory=dict)
    trace: bool = False
    # Raw coverage: evaluate with no approved waivers.
    no_waivers: bool = False


def _keep_keys(fields, copy):
    """*copy* of a tests.toml field map that keeps its section keys (one section per Target)."""
    kept = TargetFieldMap(copy(fields))
    kept.section_keys = getattr(fields, "section_keys", frozenset(fields))
    return kept


@dataclass(frozen=True)
class CoverageProjectContext:
    """Explicit repository roots and snapshotted registered test declarations."""

    rtl_repository: Path
    project_data_repository: Path
    test_names: Mapping[str, tuple[str, ...]]
    criteria: Mapping[str, CoverageCriterion] = field(default_factory=dict)
    waiver_config: CoverageWaiverConfig | None = None

    skipped_tests: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "test_names", _keep_keys(self.test_names, immutable_mapping))
        object.__setattr__(self, "criteria", MappingProxyType(dict(self.criteria)))
        object.__setattr__(
            self,
            "skipped_tests",
            _keep_keys(self.skipped_tests, lambda f: {key: tuple(v) for key, v in f.items()}),
        )


def coverage_project_context(root: Path) -> CoverageProjectContext:
    data = BooleyPaths.for_checkout(root).checkout_dir
    config_path = resolve_toml(data)
    config = tomllib.loads(config_path.read_text()) if config_path.exists() else {}
    flows = require_dict(config.get("flows", {}), field="flows")
    sim = require_dict(flows.get("sim", {}), field="flows.sim")
    if "coverage" in sim or "reset_included" in sim or "custom_main_hooks" in sim:
        raise ValueError(
            "Coverage Window/hook controls belong to Target flow_options.booley.coverage"
        )
    require_dict(config.get("coverage", {}), field="coverage")
    waivers = parse_coverage_waiver_config(config)
    return CoverageProjectContext(
        root,
        booley_dir_parts.CONFIG_FOLDER.under(data),
        load_test_configuration_field(root, "tests"),
        waiver_config=waivers,
        skipped_tests=load_test_configuration_field(root, "skip"),
    )


@dataclass(frozen=True)
class CoverageTargetPlan:
    """One resolved Target, before invocation paths or execution are allocated."""

    handle: TargetHandle
    declared_tests: tuple[str, ...]
    selected_tests: tuple[str, ...]
    trace: bool
    #: Every Test Run the Coverage Record collects, grouped in ``selected_tests`` order.
    test_runs: tuple[TestRun, ...] = ()
    criterion: CoverageCriterion | None = None
    criterion_key: str = ""
    collection_request: CoverageCollectionRequest | None = None
    source_closure: Mapping[str, FrozenJson] = field(default_factory=dict)
    #: Preflight hashes of every compile input, including dependency ``.core`` files.
    compile_surface: Mapping[str, str] = field(default_factory=dict)
    recipe_fingerprint: str = ""
    target_fingerprint: str = ""
    invocation_dir: Path | None = None
    started_at: str = field(default_factory=utc_now_rfc3339)
    waiver_config: CoverageWaiverConfig | None = None
    roots: CoverageRepositoryRoots | None = None
    known_targets: tuple[DurableTargetIdentity, ...] = ()
    #: Sorted module-bearing RTL paths from the Preflight lexical scan.
    rtl_candidates: tuple[str, ...] = ()
    #: Snapshotted Waiver Set (or validation findings) bound to ``workload["evaluation_sha256"]``.
    frozen_waivers: WaiverSet | tuple[CoverageFinding, ...] | None = None


@dataclass(frozen=True)
class CoverageInvocationPlan:
    targets: tuple[CoverageTargetPlan, ...]


@dataclass(frozen=True)
class CoveragePreflightResult:
    plan: CoverageInvocationPlan | None
    findings: tuple[CoverageFinding, ...] = ()


def _finding(code: str, message: str, pointer: str = "/targets") -> CoverageFinding:
    return CoverageFinding("error", code, pointer, message)


def _suite(
    handle: TargetHandle,
    request: CoverageInvocationRequest,
    context: CoverageProjectContext,
    runs: tuple[TestRun, ...] | None = None,
):
    declared = tuple(lookup_target_section(context.test_names, handle.identity) or ())
    matched = [
        (key, policy)
        for key, policy in context.criteria.items()
        if policy.target == handle.identity
    ]
    if len(matched) > 1:
        raise ValueError("Target binds more than one Coverage Criterion")
    key, criterion = matched[0] if matched else ("", None)
    required = criterion.tests if criterion and criterion.tests is not None else declared
    skipped = set(lookup_target_section(context.skipped_tests, handle.identity) or ())
    # Selection never consults the Coverage Criterion: its test list is required
    # evidence, compared with what ran by evaluate_coverage_record (suite mismatch).
    if runs is not None:
        selected = tuple(dict.fromkeys(str(run.test) for run in runs))
    elif request.tests is not None:
        selected = request.tests
    else:
        selected = tuple(name for name in declared if name not in skipped)
    # Declared comes last so a registry emptied of the recorded Tests still
    # names them instead of reporting an empty suite.
    for names in (selected, required, declared):
        if any(not isinstance(name, str) or not name.strip() for name in names):
            raise ValueError("Coverage requires an exact non-empty registered test suite")
        unregistered = [name for name in dict.fromkeys(names) if name not in declared]
        if unregistered:
            raise ValueError(
                "Coverage suite names Tests tests.toml does not register for the Target: "
                + ", ".join(unregistered)
            )
        if not names:
            raise ValueError("Coverage requires an exact non-empty registered test suite")
        if len(set(names)) != len(names):
            raise ValueError("Coverage suite contains duplicate tests")
    return tuple(sorted(declared)), tuple(sorted(selected)), key, criterion


def _collection_recipe(
    handle: TargetHandle, inspection, closure, trace: bool
) -> dict[str, object]:
    """What decides a Target's coverage collection, for its recipe fingerprint."""
    return {
        "identity": handle.identity,
        "options": inspection.flow_options,
        "parameters": inspection.parameters,
        "sources": closure,
        "trace": trace,
    }


def _prepare_target(
    handle: TargetHandle,
    catalog: TargetCatalog,
    request: CoverageInvocationRequest,
    context: CoverageProjectContext,
):
    runs = request.test_runs.get(handle.selector)
    try:
        declared, selected, key, criterion = _suite(handle, request, context, runs)
    except ValueError as exc:
        return None, _finding("COV_SUITE_INVALID", f"{handle.selector}: {exc}")
    inspection = catalog.inspect(handle)
    collection = prepare_coverage_collection(
        handle,
        selected_tests=selected,
        artifact_root=Path(),
        trace=request.trace,
        # Grouped by Test in ``selected`` order; a Test's runs keep request order.
        test_runs=None if runs is None else tuple(sorted(runs, key=lambda run: str(run.test))),
    )
    finding = coverage_request_finding(collection)
    if finding is not None:
        return None, finding
    closure = coverage_source_closure(inspection)
    recipe = _collection_recipe(handle, inspection, closure, request.trace)
    plan = CoverageTargetPlan(
        handle,
        declared,
        selected,
        request.trace,
        test_runs=tuple(item.run for item in collection.selected_tests if item.run is not None),
        criterion=criterion,
        criterion_key=key,
        waiver_config=None if request.no_waivers else context.waiver_config,
        roots=CoverageRepositoryRoots(context.rtl_repository, context.project_data_repository),
        known_targets=tuple(DurableTargetIdentity(item.identity) for item in catalog.list()),
        collection_request=collection,
        source_closure=freeze_coverage_mapping(closure),
        compile_surface=MappingProxyType(project_compile_surface(catalog.compile_inputs(handle))),
        rtl_candidates=rtl_module_candidates(inspection),
        recipe_fingerprint=coverage_digest(recipe),
        target_fingerprint=coverage_digest(
            {"core": handle.core_file.read_text(), "identity": handle.identity}
        ),
    )
    return plan, None


def prepare_coverage_invocation(
    request: CoverageInvocationRequest,
    project_context: CoverageProjectContext,
    *,
    selection: PreparedTargetSelection | None = None,
) -> CoveragePreflightResult:
    """Resolve the complete invocation without EDA or artifact/build mutations.

    Every selected Target resolves before any EDA work, so a bad selection fails
    as one aggregated error. Collection is on only when the caller asks (a
    Coverage Criterion never turns it on: a Criterion says what evidence must
    show, not what a run collects). A Criterion's ``tests`` list is required
    evidence, not a selector: a run whose suite differs, including by configured
    skips, is a suite mismatch at evaluation.
    """
    if selection is None:
        try:
            catalog = TargetCatalog.build(project_context.rtl_repository)
        except (FuseSocError, ValueError, OSError) as exc:
            return CoveragePreflightResult(None, (_finding("COV_TARGET_INVALID", str(exc)),))
        handles = None
    else:
        catalog = selection.catalog
        handles = selection.handles
    targets, findings, seen = [], [], set()
    selections = (
        tuple((handle.selector, handle) for handle in handles)
        if handles is not None
        else tuple((token, None) for token in request.targets)
    )
    if not selections:
        findings.append(_finding("COV_TARGET_INVALID", "Select at least one Target"))
    for token, prepared_handle in selections:
        try:
            handle = prepared_handle or catalog.select(token, for_flow="sim")
            if handle.eda_tool != "verilator":
                findings.append(
                    _finding("COV_TOOL_UNSUPPORTED", f"{token}: coverage requires Verilator")
                )
                continue
            if handle.identity in seen:
                findings.append(
                    _finding("COV_TARGET_DUPLICATE", f"{token}: Target selected twice")
                )
                continue
            seen.add(handle.identity)
            plan, finding = _prepare_target(handle, catalog, request, project_context)
            if finding is not None:
                findings.append(finding)
            else:
                targets.append(plan)
        except (FuseSocError, SimulationBuildSlotError, ValueError, OSError) as exc:
            findings.append(_finding("COV_TARGET_INVALID", f"{token}: {exc}"))
    return CoveragePreflightResult(
        None if findings else CoverageInvocationPlan(tuple(targets)), tuple(findings)
    )
