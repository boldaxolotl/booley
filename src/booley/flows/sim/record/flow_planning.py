"""Translate one resolved ordinary-HDL Target into a record plan."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

from booley.config.project_config import load_test_configuration, lookup_target_section
from booley.config.tests_toml_rules import parse_test_variants
from booley.core import booley_dir_parts
from booley.core.booley_dir import BOOLEY_DIR_NAME
from booley.core.timefmt import utc_now_rfc3339
from booley.flows.sim.config import (
    configured_run_cwd,
    own_run_cwd,
    parse_run_cwd_template,
    resolve_pre_sim_build_access,
    resolve_pre_sim_commands,
    resolve_run_cwd,
    run_view_cwd,
)
from booley.flows.sim.coverage_json import content_digest
from booley.flows.sim.execution.contract import SimulationPreview
from booley.flows.sim.record_files import document_digest
from booley.flows.test_runs import TestRun, TestRunLimitError, test_run_document
from booley.targets.domain import TargetHandle, TargetInput, TargetInspection

from .codec import MAX_OBSERVATIONS, MAX_WORK_ITEMS, SimulationRecordIntegrityError
from .model import SimulationRecordManifest, SimulationRecordPlan, create_simulation_record_plan
from .own_run_directory import probe_run_view_symlinks, run_view_fallback_warning
from .planning import derive_runtime_input_declarations, finalize_manifest
from .projection import SIMULATION_CHECKPOINT_SCHEMA

_PER_TEST_RUN = "coverage_test_run"
_COVERAGE_KINDS = frozenset({"coverage_aggregate", _PER_TEST_RUN})


def _require_ordinary_hdl_inputs(
    handle: TargetHandle, inspection: TargetInspection, preview: SimulationPreview, revision: str
) -> None:
    """Refuse Target facts the ordinary-HDL planner cannot plan from."""
    if inspection.handle != handle or preview.target_identity != handle.identity:
        raise SimulationRecordIntegrityError("record planning Target facts disagree")
    if inspection.flow_options.get("cocotb_module"):
        raise SimulationRecordIntegrityError("ordinary HDL planner cannot plan Cocotb")
    if not revision:
        raise SimulationRecordIntegrityError("record revision is required")


def plan_ordinary_hdl_simulation_record(
    *,
    handle: TargetHandle,
    inspection: TargetInspection,
    preview: SimulationPreview,
    groups: Sequence[tuple[str, ...]],
    required_suite: Sequence[str],
    revision: str,
    invocation_id: int,
    execution_id: str,
    trace: bool,
    planning_disclosures: Sequence[Mapping[str, object]] = (),
    required_suite_catalog_backed: bool | None = None,
    recorded_run_cwd: Mapping[str, object] | None = None,
) -> SimulationRecordPlan:
    """Build one strict immutable plan from already-resolved Target facts."""
    _require_ordinary_hdl_inputs(handle, inspection, preview, revision)
    root = handle.project_root.resolve()
    sources = _source_entries(root, inspection.inputs)
    if len(groups) != len(preview.commands):
        raise SimulationRecordIntegrityError("planned groups and commands disagree")
    run_groups = preview.run_groups
    _require_matching_run_groups(groups, run_groups)
    workload, sources, warnings = _workload_document(
        handle, inspection, sources, trace, coverage=False, recorded_run_cwd=recorded_run_cwd
    )
    target = _target_document(handle, root, revision)
    suite = _required_suite(
        root, required_suite, handle.identity, catalog_backed=required_suite_catalog_backed
    )
    variant = _variant_document(workload, sources, trace)
    work_items = _work_items(
        run_groups,
        target,
        variant,
        cast(Mapping[str, object], workload["run_cwd"]),
        kind="ordinary_hdl",
    )
    manifest = _manifest_document(
        invocation_id,
        execution_id,
        target,
        workload,
        suite,
        variant,
        planning_disclosures,
        work_items,
    )
    return create_simulation_record_plan(manifest, diagnostics=warnings)


def _item_runs(
    kind: str, run_groups: Sequence[tuple[TestRun, ...]]
) -> tuple[str, Sequence[tuple[TestRun, ...]]]:
    """Split one coverage group into per-Test-Run items plus an empty merge item."""
    if kind != _PER_TEST_RUN:
        return kind, run_groups
    if len(run_groups[0]) + 1 > MAX_WORK_ITEMS:
        return "coverage_aggregate", run_groups
    return kind, (*((run,) for run in run_groups[0]), ())


def _coarse_manifest(
    *,
    handle: TargetHandle,
    root: Path,
    revision: str,
    required_suite: Sequence[str],
    catalog_backed: bool | None,
    workload: Mapping[str, object],
    sources: list[dict[str, object]],
    trace: bool,
    runs: Sequence[tuple[TestRun, ...]],
    kind: str,
    invocation_id: int,
    execution_id: str,
    planning_disclosures: Sequence[Mapping[str, object]],
) -> SimulationRecordManifest:
    target = _target_document(handle, root, revision)
    suite = _required_suite(root, required_suite, handle.identity, catalog_backed=catalog_backed)
    variant = _variant_document(workload, sources, trace)
    work_items = _work_items(
        runs, target, variant, cast(Mapping[str, object], workload["run_cwd"]), kind=kind
    )
    return _manifest_document(
        invocation_id,
        execution_id,
        target,
        workload,
        suite,
        variant,
        planning_disclosures,
        work_items,
    )


def plan_coarse_simulation_record(
    *,
    handle: TargetHandle,
    inspection: TargetInspection,
    preview: SimulationPreview,
    selected_tests: Sequence[str],
    required_suite: Sequence[str],
    revision: str,
    invocation_id: int,
    execution_id: str,
    trace: bool,
    kind: str,
    planning_disclosures: Sequence[Mapping[str, object]] = (),
    required_suite_catalog_backed: bool | None = None,
    no_waivers: bool = False,
    evaluation_sha256: str | None = None,
    recorded_run_cwd: Mapping[str, object] | None = None,
) -> SimulationRecordPlan:
    """Plan honest coarse work: Cocotb batches, or one Target's native coverage.

    ``preview.run_groups`` holds each work item's Test Runs: one group per Cocotb
    batch (shared environment and seed), or the one group a coverage run
    collects. ``coverage_test_run`` (Feature Flag ``coverage-resume``) plans that
    group as one item per Test Run plus a ``coverage_merge`` item, or as today's
    ``coverage_aggregate`` when those would exceed the record's work-item
    ceiling. Only coverage may freeze ``no_waivers`` or ``evaluation_sha256``.
    """
    _validate_coarse_inputs(
        handle, inspection, preview, selected_tests, kind, no_waivers, evaluation_sha256
    )
    kind, runs = _item_runs(kind, preview.run_groups)
    root = handle.project_root.resolve()
    workload, sources, warnings = _workload_document(
        handle,
        inspection,
        _source_entries(root, inspection.inputs),
        trace,
        coverage=kind in _COVERAGE_KINDS,
        no_waivers=no_waivers,
        evaluation_sha256=evaluation_sha256 if kind == _PER_TEST_RUN else None,
        recorded_run_cwd=recorded_run_cwd,
    )
    manifest = _coarse_manifest(
        handle=handle,
        root=root,
        revision=revision,
        required_suite=required_suite,
        catalog_backed=required_suite_catalog_backed,
        workload=workload,
        sources=sources,
        trace=trace,
        runs=runs,
        kind=kind,
        invocation_id=invocation_id,
        execution_id=execution_id,
        planning_disclosures=planning_disclosures,
    )
    return create_simulation_record_plan(manifest, diagnostics=warnings)


def _validate_coarse_inputs(
    handle: TargetHandle,
    inspection: TargetInspection,
    preview: SimulationPreview,
    selected_tests: Sequence[str],
    kind: str,
    no_waivers: bool,
    evaluation_sha256: str | None = None,
) -> None:
    run_groups = preview.run_groups
    if kind not in {"cocotb_batch", *_COVERAGE_KINDS}:
        raise SimulationRecordIntegrityError("coarse record kind is invalid")
    if no_waivers and kind not in _COVERAGE_KINDS:
        raise SimulationRecordIntegrityError("no_waivers requires a coverage aggregate")
    if evaluation_sha256 is not None and kind not in _COVERAGE_KINDS:
        raise SimulationRecordIntegrityError("evaluation_sha256 requires a coverage record")
    if inspection.handle != handle or preview.target_identity != handle.identity:
        raise SimulationRecordIntegrityError("record planning Target facts disagree")
    is_cocotb = bool(inspection.flow_options.get("cocotb_module"))
    if kind == "cocotb_batch" and not is_cocotb:
        raise SimulationRecordIntegrityError("coarse record kind disagrees with Target")
    names = tuple(selected_tests)
    planned = tuple(_selection_names(group) for group in run_groups)
    if kind in _COVERAGE_KINDS:
        # One coverage run collects every selected Test Run, however many of one Test.
        if len(run_groups) != 1 or planned != (names,) or not names:
            raise SimulationRecordIntegrityError(
                "coverage aggregate requires one group of named Test Runs"
            )
    elif preview.groups != planned or tuple(name for group in planned for name in group) != names:
        raise SimulationRecordIntegrityError(
            "coarse record selection disagrees with execution preview"
        )
    run_names = [run.name for group in run_groups for run in group]
    if len(set(run_names)) != len(run_names):
        raise SimulationRecordIntegrityError("coarse record Test Runs must be unique")


def _manifest_document(
    invocation_id, execution_id, target, workload, suite, variant, planning_disclosures, work_items
):
    # Every work item records its concrete Test Runs (ADR 0072).
    return finalize_manifest(
        {
            "$schema": SIMULATION_CHECKPOINT_SCHEMA,
            "simulation_record_id": str(uuid.uuid4()),
            "created_at": utc_now_rfc3339(),
            "origin": {"execution_id": execution_id, "invocation_id": invocation_id},
            "target": target,
            "workload": workload,
            "required_suite": suite,
            "build_variants": [variant],
            "planning_disclosures": list(planning_disclosures),
            "prerequisites": [],
            "work_items": work_items,
        }
    )


def _recipes(
    handle: TargetHandle,
    inspection: TargetInspection,
    sources: list[dict[str, object]],
    trace: bool,
) -> tuple[dict[str, object], dict[str, object]]:
    """Build the frozen source and build recipes of a Target workload."""
    if not inspection.toplevel:
        raise SimulationRecordIntegrityError(
            f"Target {handle.identity!r} has an empty toplevel; set toplevel to the "
            "simulation top module in its .core target"
        )
    root = handle.project_root.resolve()
    parameters = [
        {"name": name, "value": value} for name, value in sorted(inspection.parameters.items())
    ]
    source_recipe = {
        "sources": sources,
        "parameters": parameters,
        # Kept for the stored schema. Target `flow_options.defines` is
        # unsupported (Doctor FAILs it); defines travel as `vlogdefine` parameters.
        "defines": [],
        "pre_sim_commands": list(resolve_pre_sim_commands(root)),
    }
    command_model = {
        "target_identity": handle.identity,
        "toplevel": inspection.toplevel,
        "eda_tool": inspection.eda_tool or "",
        "parameters": parameters,
        "flow_options": dict(inspection.flow_options),
        "trace": trace,
    }
    build_recipe = {
        "eda_tool": inspection.eda_tool or "",
        "toplevel": inspection.toplevel,
        "arguments": [],
        "command_model_sha256": document_digest(command_model),
    }
    return source_recipe, build_recipe


def _planned_run_cwd(
    root: Path, recorded: Mapping[str, object] | None
) -> tuple[str, str, str | None, str | None]:
    """The run directory setting, its kind, in-directory ``cwd``, and any fallback warning.

    A resume with ``run_cwd`` unset keeps its record's setting: the default
    may change between releases, and each work item identity hashes it. So does a resume
    of a record planned as a literal directory while ``run_cwd`` still names it, so
    changing defaults or falling back on symlink failure never refuses a running record.
    """
    set_cwd = configured_run_cwd(root)
    if recorded is not None and (
        set_cwd is None or (recorded["kind"] == "literal" and recorded["configured"] == set_cwd)
    ):
        return (
            cast(str, recorded["configured"]),
            cast(str, recorded["kind"]),
            cast("str | None", recorded.get("cwd")),
            None,
        )
    own = own_run_cwd(root)
    if own is not None:
        reason = probe_run_view_symlinks(root)
        if reason is None:
            return own, "own", run_view_cwd(root), None
        shared = set_cwd or "."
        return shared, "literal", None, run_view_fallback_warning(shared, reason)
    configured = resolve_run_cwd(root)
    return (
        configured,
        "templated" if parse_run_cwd_template(configured) else "literal",
        None,
        None,
    )


def _workload_document(
    handle: TargetHandle,
    inspection: TargetInspection,
    sources: list[dict[str, object]],
    trace: bool,
    *,
    coverage: bool,
    no_waivers: bool = False,
    evaluation_sha256: str | None = None,
    recorded_run_cwd: Mapping[str, object] | None = None,
) -> tuple[dict[str, object], list[dict[str, object]], tuple[str, ...]]:
    root = handle.project_root.resolve()
    source_recipe, build_recipe = _recipes(handle, inspection, sources, trace)
    configured_cwd, run_kind, view_cwd, warning = _planned_run_cwd(root, recorded_run_cwd)
    placeholders = parse_run_cwd_template(configured_cwd)
    workload = {
        "mode": "simulate",
        "trace": trace,
        "coverage": coverage,
        "eda": {"kind": inspection.eda_tool or "", "version": _eda_identity(inspection.eda_tool)},
        "planner_contract_version": "1",
        "adapter_contract_version": "1",
        "pre_sim_build_access": resolve_pre_sim_build_access(root),
        "run_cwd": {
            "configured": configured_cwd,
            "kind": run_kind,
            "placeholders": list(placeholders),
            **({} if view_cwd is None else {"cwd": view_cwd}),
        },
        "runtime_inputs": list(derive_runtime_input_declarations(inspection.inputs)),
        "source_recipe": source_recipe,
        "build_recipe": build_recipe,
    }
    if no_waivers:
        # Written only when requested and never as ``false``: absence means waivers apply.
        workload["no_waivers"] = True
    if evaluation_sha256 is not None:
        workload["evaluation_sha256"] = evaluation_sha256
    return workload, sources, (warning,) if warning is not None else ()


def _target_document(handle: TargetHandle, root: Path, revision: str) -> dict[str, object]:
    return {
        "vlnv": handle.vlnv,
        "name": handle.name,
        "selector": handle.selector,
        "project_identity": document_digest(str(root)),
        "revision": revision,
        "role": "candidate",
        "display_name": handle.selector,
    }


def _variant_document(
    workload: Mapping[str, object], sources: list[dict[str, object]], trace: bool
) -> dict[str, object]:
    kind = "coverage" if workload["coverage"] is True else "trace" if trace else "candidate"
    recipe = {
        "kind": kind,
        "source_closure": sources,
        "source_recipe": workload["source_recipe"],
        "build_recipe": workload["build_recipe"],
        "eda": workload["eda"],
        "trace": trace,
        "coverage": workload["coverage"],
    }
    digest = document_digest(recipe)
    return {
        "build_variant_id": "variant:" + digest.removeprefix("sha256:"),
        "kind": recipe["kind"],
        "sharing_eligible": True,
        "source_closure": sources,
        "recipe_sha256": digest,
    }


def _source_entries(root: Path, inputs: Sequence[TargetInput]) -> list[dict[str, object]]:
    entries = []
    for item in inputs:
        path = Path(item.path)
        resolved = (path if path.is_absolute() else root / path).resolve()
        try:
            relative = resolved.relative_to(root).as_posix()
            raw = resolved.read_bytes()
        except ValueError as exc:
            raise SimulationRecordIntegrityError(
                f"Target source escapes Project Root: {item.path}"
            ) from exc
        except OSError as exc:
            raise SimulationRecordIntegrityError(
                f"Target source is unavailable: {item.path}: {exc}"
            ) from exc
        kind = (
            "user"
            if item.file_type.lower() == "user"
            else "constraint"
            if item.file_type.lower() == "sdc"
            else "testbench"
            if "tb" in item.tags
            else "rtl"
        )
        entries.append(
            {"path": relative, "bytes": len(raw), "sha256": content_digest(raw), "kind": kind}
        )
    return entries


def _eda_identity(kind: str | None) -> str:
    import shutil

    executable = shutil.which("iverilog" if kind in {"icarus", "iverilog"} else kind or "")
    if executable is None:
        return "unavailable"
    try:
        path = Path(executable).resolve(strict=True)
        raw = path.read_bytes()
    except OSError:
        return "unavailable"
    return content_digest(raw)


def _required_suite(
    root: Path, names: Sequence[str], identity: str, *, catalog_backed: bool | None = None
) -> dict[str, object]:
    ordered = list(dict.fromkeys(names))
    backed = bool(ordered) if catalog_backed is None else catalog_backed
    if not backed:
        raw = b""
        relative = ""
    else:
        try:
            raw = booley_dir_parts.TESTS_TOML.under(root / BOOLEY_DIR_NAME).read_bytes()
        except OSError as exc:
            raise SimulationRecordIntegrityError(
                "registered Required Simulation Suite has no readable tests.toml"
            ) from exc
        relative = f"{BOOLEY_DIR_NAME}/{booley_dir_parts.TESTS_TOML.pattern}"
    return {
        "names": ordered,
        "default_invocation": not backed,
        "source_path": relative,
        "source_bytes": len(raw),
        "source_sha256": content_digest(raw),
        "target_tests": _target_tests(root, identity),
    }


def _target_tests(root: Path, identity: str) -> dict[str, object]:
    """Fingerprint the Target's own ``tests.toml`` section, as the Flow applies it.

    Comments, formatting, other Targets and unused shared lists never reach it.
    """
    try:
        section = lookup_target_section(load_test_configuration(root), identity) or {}
        skipped = set(section.get("skip") or ())
        variants = section.get("variants") or {}
        tests = [
            {
                "name": name,
                "sha256": document_digest(
                    {
                        "skipped": name in skipped,
                        "variants": _test_variants_document(name, variants.get(name)),
                    }
                ),
            }
            for name in section.get("tests") or ()
        ]
    except (OSError, ValueError) as exc:
        raise SimulationRecordIntegrityError(
            f"cannot read the Target's Tests from tests.toml: {exc}"
        ) from exc
    settings = {key: section.get(key) for key in ("select", "env", "seed", "default_seed")}
    return {"tests": tests, "settings": settings}


def _test_variants_document(test: str, raw: object) -> dict[str, object] | None:
    """One Test's Variants in canonical form: sorted by name, arguments in order."""
    if raw is None:
        return None
    table = parse_test_variants(test, raw)
    return {
        "default": table.default,
        "variants": [
            {"name": item.name, "args": list(item.args), "env": dict(item.env)}
            for item in sorted(table.variants, key=lambda item: item.name)
        ],
    }


def _require_matching_run_groups(
    groups: Sequence[tuple[str, ...]], run_groups: Sequence[tuple[TestRun, ...]]
) -> None:
    """The Test Runs of each group must be the group's Tests, in order."""
    if tuple(groups) != tuple(_selection_names(runs) for runs in run_groups):
        raise SimulationRecordIntegrityError("planned groups and Test Runs disagree")


def _selection_names(runs: Sequence[TestRun]) -> tuple[str, ...]:
    """Bare Test names of a work item, each once, in first-run order."""
    return tuple(dict.fromkeys(run.test for run in runs if run.test is not None))


def _require_simulation_record_fits(
    run_groups: Sequence[tuple[TestRun, ...]], selector: str
) -> None:
    """Refuse a plan beyond the record ceilings, whichever planner path built it."""
    test_runs = sum(len(group) for group in run_groups)
    if len(run_groups) > MAX_WORK_ITEMS or test_runs > MAX_OBSERVATIONS:
        raise TestRunLimitError(
            f"Target {selector} plans {len(run_groups)} work items and {test_runs} Test Runs; "
            f"a record holds at most {MAX_WORK_ITEMS} work items and "
            f"{MAX_OBSERVATIONS} Test Runs. Select fewer Tests or seeds"
        )


def _work_items(
    run_groups: Sequence[tuple[TestRun, ...]],
    target: Mapping[str, object],
    variant: Mapping[str, object],
    run_cwd: Mapping[str, object],
    *,
    kind: str,
) -> list[dict[str, object]]:
    _require_simulation_record_fits(run_groups, str(target["selector"]))
    items = []
    collision = _collision_template(cast(str, run_cwd["configured"]))
    for ordinal, runs in enumerate(run_groups):
        names = _selection_names(runs)
        if kind == "ordinary_hdl" and len(runs) != 1:
            raise SimulationRecordIntegrityError(
                "ordinary HDL work item requires exactly one Test Run"
            )
        selection_kind = "named" if names else "default"
        if kind == "cocotb_batch" and not names:
            selection_kind = "unfiltered"
        identity = {
            "ordinal": ordinal,
            "kind": "coverage_merge" if kind == _PER_TEST_RUN and not runs else kind,
            "role": target["role"],
            "revision": target["revision"],
            "target": target,
            "selection": {"kind": selection_kind, "names": list(names)},
            "arguments": list(names),
            "test_runs": [test_run_document(run) for run in runs],
            "build_variant_id": variant["build_variant_id"],
            "run_directory": {
                "configured": run_cwd["configured"],
                "kind": run_cwd["kind"],
                **({"cwd": run_cwd["cwd"]} if "cwd" in run_cwd else {}),
                "collision_template": collision,
            },
        }
        fingerprint = document_digest(identity)
        items.append(
            {
                "work_item_id": (
                    f"item:{ordinal:04d}:" + fingerprint.removeprefix("sha256:")[:16]
                ),
                **identity,
                "fingerprint_sha256": fingerprint,
            }
        )
    return items


def _collision_template(configured: str) -> str:
    rendered = configured
    for field in ("record", "target", "test", "attempt"):
        rendered = rendered.replace("{" + field + "}", field)
    return str(Path(rendered).absolute()) if Path(rendered).is_absolute() else rendered


__all__ = ["plan_coarse_simulation_record", "plan_ordinary_hdl_simulation_record"]
