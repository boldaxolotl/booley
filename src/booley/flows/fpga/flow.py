"""FpgaImplFlow - run FPGA implementation for the selected Targets.

This module holds what every FPGA build shares: ``fusesoc run --setup``
resolves the design description, the build command runs in the Sandbox via
``BooleyFlow._execute_boundary``, and Booley judges and reports the outcome,
including baseline comparison. What differs per EDA tool (project generation,
reports, failure classes, the build-reuse key) sits behind
:class:`~booley.flows.fpga.tool_set.FpgaToolSet`, selected by the Target's
``flow_options.tool``.

There is one builder (the built-in Flow) and no execution-location knob.

``--baseline <ref>`` re-implements the design at a past commit in a throwaway
commit export (see :mod:`booley.flows.baseline_worktree`) rather than checking the ref
out in place, so it never disturbs the caller's tree.
"""

from __future__ import annotations

import logging
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from fusesoc.vlnv import Vlnv

from booley.config import synth_waivers as waiver_config
from booley.config.feature_flags import readable_features
from booley.core.boundary import require_bool
from booley.core.build_paths import work_root_for
from booley.core.timefmt import format_duration
from booley.evidence.timing import worst_clock
from booley.flows import synth_waivers
from booley.flows.cli_help import CliHelp
from booley.flows.edam import EdamFile
from booley.flows.fpga.cli import FpgaArguments
from booley.flows.fpga.request import FpgaRequest
from booley.flows.job_resources import (
    judged_commands,
    resolved_source_bytes,
    resource_phase,
    unjudged_commands,
)
from booley.flows.plan import (
    CommandPlan,
    FlowPlan,
    WorkUnitPlan,
    WorkUnitRole,
    normalize_plan_path,
    stable_unit_id,
)
from booley.flows.reservation_phases import report_phase_end
from booley.flows.result_table import MISSING, TARGET_WIDTH, note_line, status_cell
from booley.flows.run_log import RUN_LOG_NAME, persist_run_log
from booley.flows.source_paths import ProjectSourcePaths
from booley.flows.target_parameters import vlogdefine_args, vlogparam_specs
from booley.flows.terminal_progress import ProgressText, observe_source_names
from booley.flows.tool_runs import setup_runner
from booley.fusesoc import target_setup
from booley.presentation import colors
from booley.presentation.terminal_table import render_table
from booley.targets.domain import FuseSocError
from booley.targets.parameter_integrity import validate_top_parameter_intent

from .. import artifacts, run_evidence
from ..base import SubprocessResult
from ..baseline_worktree import BaselineWorktreeError, baseline_worktree
from ..implementation_comparison import (
    ImplementationComparisonError,
    TargetPairPlan,
    baseline_execution_context,
    resolve_target_execution_ref,
)
from ..implementation_flow import ImplementationFlow
from ..implementation_publication import target_report_slug
from ..implementation_report import (
    ImplementationAggregate,
    ImplementationContext,
    ImplementationReport,
)
from ..invocation import resolve_timeout_ms
from ..run_evidence import git_full_sha
from .implementation_report import (
    build_fpga_implementation_report,
    fpga_metrics_from_baseline_payload,
)
from .metrics import FpgaMetrics, delta_pct, first_valid_display, resolved_sources, unique_strings
from .recipe import ResolvedFpgaRecipe, fpga_recipe_snapshot, fpga_recipe_snapshot_fingerprint
from .tool_set import FpgaBuild, FpgaToolSet
from .tool_set_selection import DEFAULT_TOOL_SET, is_supported, same_tool_set, select_tool_set

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _PreparedFpgaCommand:
    """A generated build plus what the Flow records about it."""

    tool_set: FpgaToolSet
    build: FpgaBuild
    # Size of the Target's resolved source files; ``None`` when unknown.
    source_bytes: int | None
    recipe_snapshot: dict[str, Any] = field(default_factory=dict)
    recipe_fingerprint: str = ""
    run_evidence: dict[str, Any] = field(default_factory=dict)
    project_paths: ProjectSourcePaths = field(default_factory=ProjectSourcePaths)
    # The checkout's Synth Waivers.
    synth_waivers: tuple[waiver_config.SynthWaiver, ...] = ()


def _resolve_fpga_timeout_ms(work_dir: Path | None, requested: Any = None) -> int:
    """Resolve the per-target FPGA implementation budget for MCP and Flow callers."""
    return resolve_timeout_ms("fpga", work_dir, requested)


class FpgaImplFlow(ImplementationFlow[FpgaRequest, FpgaMetrics]):
    """Run FPGA implementation for one or more Targets with optional baseline comparison.

    The description deliberately does not name an EDA tool: which EDA Flow backs a
    Booley Flow is the Target's and booley.toml's business, not part of the Booley Flow's
    identity, and the supported set moves (SUPPORTED-EDA-TOOLS.md owns that list).
    ``asic_synthesize`` reads the same way.
    """

    request_type = FpgaRequest
    argument_adapter = FpgaArguments

    name: str = "fpga"
    description: str = (
        "Run FPGA implementation for one or more Targets with optional baseline comparison"
    )
    cli_help: ClassVar[CliHelp | None] = CliHelp(
        summary=(
            "Run FPGA implementation for one or more Targets and report the results. "
            "Use it to see how the design implements on the Target's FPGA device. "
            "Add --baseline to compare the results with another git revision."
        ),
        example="booley flow fpga --target fpga_soc --baseline main",
    )
    default_timeout: ClassVar[int] = 7200
    # F-14: a passing route otherwise prints nothing on the CLI (its verdict
    # lives in display_lines, which a bare CLI run drops). Surface the RESULT:
    # summary on stdout so PASS is never indistinguishable from a no-op.
    announce_success_report: bool = True
    conventional_families: ClassVar[frozenset[str]] = frozenset({"fpga_impl_ok"})

    def _features(self) -> frozenset[str]:
        """The Feature Flags of the checkout that runs the Flow, for its baseline too."""
        return readable_features(getattr(self, "_project_root", None) or Path(self.args.work_dir))

    def _tool_set(self, target: str) -> FpgaToolSet:
        """The tool set the Target's ``flow_options.tool`` selects."""
        handle = self._target_handle(target)
        return select_tool_set(handle.flow_options_tool, self._features(), target=target)

    def _licensed_tools(self) -> tuple[str, ...]:
        """One Job runs its work units in series: one seat per licensed tool.

        A disabled Flow runs no tool, and planning refuses a selection with an
        unsupported ``tool``; both reach their own refusal in ``_run`` instead
        of being refused for a missing Seat Cap.
        """
        if not self._flow_enabled():
            return ()
        selection = getattr(self, "_prepared_target_selection", None)
        if selection is None:
            return DEFAULT_TOOL_SET.licensed_tools
        handles, features = selection.handles, self._features()
        if not all(is_supported(handle.flow_options_tool, features) for handle in handles):
            return ()
        tool_sets = (
            select_tool_set(handle.flow_options_tool, features, target=handle.selector)
            for handle in handles
        )
        return tuple(dict.fromkeys(tool for item in tool_sets for tool in item.licensed_tools))

    def _baseline_reuse_tools(self) -> frozenset[str]:
        """Tools whose versions a stored baseline of the selected Targets must match."""
        features = self._features()
        return frozenset(
            tool
            for handle in getattr(self, "_target_handles", {}).values()
            if is_supported(handle.flow_options_tool, features)
            for tool in select_tool_set(
                handle.flow_options_tool, features, target=handle.selector
            ).reuse_tools
        )

    def _begin_run(self, targets: list[str], /) -> None:
        """Record each Target's EDA tool before the run."""
        for target in targets:
            self.record_eda_tool(target, self._tool_set(target).name)

    def _result_text(
        self,
        targets: list[str],
        current: dict[str, FpgaMetrics],
        baseline: dict[str, FpgaMetrics],
        reports: dict[str, ImplementationReport],
        aggregate: ImplementationAggregate,
        /,
    ) -> tuple[list[str], list[str], str]:
        """Build the FPGA table, notes and ``RESULT:`` headline."""
        notes, failures = self._baseline_error_notes(baseline, reports)
        self._append_target_notes(notes, failures, targets, current)
        if failures or aggregate.exit_code != 0:
            verdict = {0: "PASS", 1: "FAIL", 2: "ERROR"}[aggregate.exit_code]
            suffix = f" ({'; '.join(failures)})" if failures else ""
            headline = f"RESULT: {verdict}{suffix}"
        else:
            headline = "RESULT: PASS"
        table = self._summary_table_lines(targets, current, baseline, reports)
        return table, notes, headline

    def _result_detail(
        self,
        targets: list[str],
        current: dict[str, FpgaMetrics],
        baseline: dict[str, FpgaMetrics],  # noqa: ARG002 — overrides ImplementationFlow._result_detail
        short_sha: str | None,  # noqa: ARG002 — overrides ImplementationFlow._result_detail
        reports: dict[str, ImplementationReport],  # noqa: ARG002 — overrides ImplementationFlow._result_detail
        aggregate: ImplementationAggregate,
        /,
    ) -> dict[str, Any]:
        return self._aggregate_detail(targets, current, aggregate)

    def _display_lines(self, targets: list[str], current: dict[str, FpgaMetrics], /) -> list[str]:
        return first_valid_display(targets, current)

    def _fpga_work_unit(
        self, target: str, recipe: ResolvedFpgaRecipe, *, role: WorkUnitRole, revision: str | None
    ) -> WorkUnitPlan:
        """Project one resolved FPGA recipe into the shared plan contract."""
        root = Path(self.args.work_dir)
        work_root = work_root_for(root, "fpga", target)
        handle = self._target_handle(target)
        tool_set = self._tool_set(target)
        return WorkUnitPlan(
            unit_id=stable_unit_id("fpga", target, (target,), role=role, revision=revision),
            role=role,
            revision=revision,
            selector=target,
            target_identity=handle.identity,
            test_or_module_scope=(target,),
            eda_tool=tool_set.name,
            timeout_ms=self._timeout_ms(),
            sources=tuple(
                self._fpga_plan_input_path(path, recipe, root)
                for path, _file_type in recipe.sources
            ),
            constraints=tuple(
                self._fpga_plan_input_path(path, recipe, root) for path in recipe.constraint_files
            ),
            parameters=recipe.resolved.parameters,
            recipe=recipe.recipe_snapshot,
            commands=(
                CommandPlan(
                    tool_set.planned_command(normalize_plan_path(work_root, root)),
                    cwd=".",
                    template=True,
                ),
            ),
            expected_artifacts=(normalize_plan_path(work_root / "run.log", root),),
        )

    @staticmethod
    def _fpga_plan_input_path(path: Path, recipe: ResolvedFpgaRecipe, root: Path) -> str:
        """Render staged inputs by their stable Target-owned relative names."""
        try:
            return path.resolve().relative_to(recipe.resolved.build_root.resolve()).as_posix()
        except ValueError:
            return normalize_plan_path(path, root)

    def _plan_implementation(self, targets: list[str]) -> FlowPlan:
        """Resolve candidate and baseline recipes before either revision runs."""
        candidate_units: list[WorkUnitPlan] = []
        baseline_units: list[WorkUnitPlan] = []
        errors: list[str] = []
        candidate_revision = git_full_sha("HEAD", Path(self.args.work_dir))
        for target in targets:
            try:
                with self._candidate_plan_workspace(target) as build_root:
                    recipe = self._resolve_fpga_recipe(target, build_root=build_root)
                    candidate_units.append(
                        self._fpga_work_unit(
                            target, recipe, role="candidate", revision=candidate_revision
                        )
                    )
            except (FuseSocError, OSError, ValueError) as exc:
                errors.append(f"candidate {target}: {exc}")

        baseline_ref = self.args.baseline
        disclosures = [
            "FuseSoC setup may run in invocation-owned disposable scratch; "
            "EDA commands are not executed."
        ]
        if baseline_ref:
            baseline_units, baseline_errors, reuse_disclosures = self._plan_baseline_or_reuse(
                baseline_ref, self._plan_fpga_baselines
            )
            errors.extend(baseline_errors)
            disclosures.extend(reuse_disclosures)
        return FlowPlan(
            flow="fpga",
            mode="implementation",
            work_units=(*baseline_units, *candidate_units),
            aggregate_errors=tuple(errors),
            planning_disclosures=tuple(disclosures),
        )

    def _reconstruct_baseline_metrics(self, payload: Mapping[str, Any], /) -> FpgaMetrics | None:
        return fpga_metrics_from_baseline_payload(payload)

    def _baseline_payload_matches(
        self, payload: Mapping[str, Any], plan: TargetPairPlan, /
    ) -> bool:
        snapshot = payload.get("recipe", {}).get("snapshot")
        # Without a build-reuse key, an input of the stored build was unknown.
        if not isinstance(snapshot, Mapping) or not payload["cache"].get("fingerprint"):
            return False
        options = snapshot.get("flow_options")
        # A stored build of another tool set, or of one planning now refuses, is not reused.
        tool = options.get("tool") if isinstance(options, Mapping) else None
        candidate = self._target_handle(plan.candidate.selector).flow_options_tool
        return is_supported(tool, self._features()) and same_tool_set(tool, candidate)

    def _run_policy_error(self) -> str | None:
        """Refuse an invalid Synth Waiver list, or a retired count."""
        work_dir = Path(self.args.work_dir)
        try:
            synth_waivers.project_synth_waivers(work_dir)
        except waiver_config.SynthWaiverConfigError as exc:
            return f"fpga: booley.toml {exc}"
        refused = synth_waivers.project_refused_count_keys("fpga", work_dir)
        return (
            "\n".join(
                f"fpga: {waiver_config.refused_count_key_message('fpga', key)}" for key in refused
            )
            or None
        )

    def _plan_fpga_baselines(self, baseline_ref: str) -> tuple[list[WorkUnitPlan], list[str]]:
        """Resolve each unique baseline Target in a disposable commit export."""
        units: list[WorkUnitPlan] = []
        errors: list[str] = []
        project_root = Path(self.args.work_dir)
        revision = git_full_sha(baseline_ref, project_root) or baseline_ref
        candidate_handles = self._target_handles
        candidate_refs = self._target_execution_refs
        try:
            with baseline_worktree(project_root, baseline_ref) as worktree:
                self.args.work_dir = worktree
                self._target_handles, self._target_execution_refs = baseline_execution_context(
                    self._target_pairs, worktree
                )
                for pair in self._target_pairs:
                    target = pair.baseline.selector
                    try:
                        self._refuse_other_tool_set(
                            target, candidate_handles[pair.candidate.selector].flow_options_tool
                        )
                        recipe = self._resolve_fpga_recipe(target)
                        units.append(
                            self._fpga_work_unit(
                                target, recipe, role="baseline", revision=revision
                            )
                        )
                    except (FuseSocError, OSError, ValueError) as exc:
                        errors.append(f"baseline {target}: {exc}")
        except (BaselineWorktreeError, ImplementationComparisonError) as exc:
            errors.append(f"baseline: {exc}")
        finally:
            self.args.work_dir = project_root
            self._target_handles = candidate_handles
            self._target_execution_refs = candidate_refs
        return units, errors

    def _refuse_other_tool_set(self, target: str, candidate_tool: str | None) -> None:
        """Refuse a baseline revision whose Target another tool set builds (ADR 0115)."""
        baseline_tool = self._target_handle(target).flow_options_tool
        if not same_tool_set(baseline_tool, candidate_tool):
            names = [tool or DEFAULT_TOOL_SET.name for tool in (baseline_tool, candidate_tool)]
            raise ValueError(
                f"fpga: the baseline builds with {names[0]} and the current Target with "
                f"{names[1]}; their numbers are not comparable, so choose a --baseline "
                f"revision that builds with {names[1]}"
            )

    def _resolve_fpga_recipe(
        self, target: str, *, build_root: Path | None = None
    ) -> ResolvedFpgaRecipe:
        """Resolve and validate every Target input shared with a real dispatch."""
        work_dir = Path(self.args.work_dir)
        # Before FuseSoC setup, whose own error would not name the accepted values.
        tool_set = self._tool_set(target)
        resolved = self._resolve_fpga_target(
            target,
            build_root=build_root,
            setup_options=tool_set.setup_options(self._target_handle(target)),
        )
        validate_top_parameter_intent(resolved, flow="fpga")
        part, constraints = tool_set.device_inputs(resolved, target=target)
        top = str(resolved.toplevel or "")
        if not top:
            raise ValueError(
                f"fpga: top module not found for target {target!r} (set the Target toplevel)"
            )
        sources, include_dirs = resolved_sources(resolved)
        out_of_context = require_bool(
            resolved.flow_options,
            "out_of_context",
            field=f"Target {target!r} flow_options.out_of_context",
        )
        ppa_profile = tool_set.resolve_profile(
            resolved.flow_options, override=getattr(self.args, "ppa_profile", None), target=target
        )
        snapshot = fpga_recipe_snapshot(
            resolved, target=target, profile=ppa_profile, constraints=constraints
        )
        source_revision = (
            getattr(self, "_baseline_full_sha", None)
            if getattr(self, "_execution_role", "candidate") == "baseline"
            else None
        )
        return ResolvedFpgaRecipe(
            target=target,
            resolved=resolved,
            part=part,
            top=top,
            constraint_files=tuple(f.absolute(resolved.build_root) for f in constraints),
            sources=tuple(sources),
            include_dirs=tuple(include_dirs),
            defines=tuple(unique_strings(vlogdefine_args(resolved.parameters))),
            vlogparams=vlogparam_specs(resolved.parameters),
            out_of_context=out_of_context,
            ppa_profile=ppa_profile,
            recipe_snapshot=snapshot,
            recipe_fingerprint=fpga_recipe_snapshot_fingerprint(snapshot),
            source_evidence=run_evidence.capture_flow_source_evidence(
                work_dir, target, source_revision=source_revision
            ),
            reachable_dirs=self._reachable_dirs(resolved, sources, include_dirs),
        )

    @staticmethod
    def _reachable_dirs(
        resolved: Any, sources: Sequence[EdamFile], include_dirs: Sequence[Path]
    ) -> tuple[Path, ...]:
        """Folders whose files must join the cache key.

        The whole build root is included: it holds only FuseSoC output of listed
        files, so a test-only header a source reaches through ``../`` counts too.
        """
        folders = {
            Path(resolved.build_root),
            *include_dirs,
            *(source.path.parent for source in sources),
        }
        return tuple(sorted(folders))

    def _resolve_fpga_target(
        self, target: str, *, build_root: Path | None, setup_options: Mapping[str, str]
    ) -> Any:
        """Resolve one Target at the selected candidate or baseline revision."""
        work_dir = Path(self.args.work_dir)
        selected_root = build_root or work_root_for(work_dir, self.name, target, variant="fusesoc")
        handle = self._target_handle(target)
        if handle.flow != "generic":  # only Edalize's generic flow asks; ``trellis`` fixes arch
            setup_options = {}
        if build_root is None:
            core_export_root = selected_root / Vlnv(handle.vlnv).sanitized_name
            if core_export_root.exists():
                shutil.rmtree(core_export_root)
        runner = setup_runner(self.name, target, "fpga_prepare")
        ref = getattr(self, "_target_execution_refs", {}).get(target)
        # The Target's judgment covers only the build command: the setup keeps its own outcome.
        with unjudged_commands():
            if ref is not None:
                return resolve_target_execution_ref(
                    handle,
                    ref,
                    build_root=selected_root,
                    runner=runner,
                    setup_options=setup_options,
                )
            return target_setup.resolve_target_handle(
                handle, build_root=selected_root, runner=runner, setup_options=setup_options
            )

    def _prepare_fpga_command(self, target: str) -> _PreparedFpgaCommand:
        """Generate the validated recipe's build."""
        self._announce_step("configure", target)
        work_dir = Path(self.args.work_dir)
        recipe = self._resolve_fpga_recipe(target)
        work_root = work_root_for(work_dir, "fpga", target)
        waivers = synth_waivers.project_synth_waivers(work_dir)
        tool_set = self._tool_set(target)
        build = tool_set.prepare(
            recipe,
            work_dir=work_dir,
            work_root=work_root,
            synth_waiver_modules=tuple(w.module for w in waivers),
        )
        dispatch_evidence = run_evidence.build_flow_run_evidence(
            flow=self.name,
            target=target,
            recipe_sha256=recipe.recipe_fingerprint,
            work_dir=work_dir,
            source_evidence=recipe.source_evidence,
        )
        return _PreparedFpgaCommand(
            tool_set=tool_set,
            build=build,
            source_bytes=resolved_source_bytes(recipe.resolved),
            recipe_snapshot=recipe.recipe_snapshot,
            recipe_fingerprint=recipe.recipe_fingerprint,
            run_evidence=dispatch_evidence.as_dict(),
            project_paths=ProjectSourcePaths.for_target(
                self._target_handle(target), recipe.resolved
            ).spelled_from(recipe.resolved.build_root, work_root),
            synth_waivers=waivers,
        )

    def _announce_run(self, prepared: _PreparedFpgaCommand, target: str) -> None:
        from booley.flows.terminal_progress import observe_logs

        role = getattr(self, "_execution_role", "candidate")
        observe_source_names(prepared.project_paths)
        self._open_run_log(target, prepared.build.work_root)
        self._announce_step(f"{prepared.tool_set.display_name} running", target)
        observe_logs(
            list(prepared.build.console_logs), target=target, temporary=role == "baseline"
        )

    def _run_command(
        self,
        target: str,
        run_cmd: list[str],
        source_bytes: int | None,
        kill_logs: tuple[Path, ...] = (),
    ) -> SubprocessResult:
        """Run the FPGA implementation command under its resource-history label."""
        with resource_phase(target, "fpga_impl", source_bytes=source_bytes, kill_logs=kill_logs):
            return self._execute_boundary(run_cmd, timeout=self._get_timeout())

    def _execute_target(self, target: str, /) -> tuple[FpgaMetrics, str]:
        """Implement one Target under command judgement."""
        with judged_commands() as commands:
            metrics, output = self._implement_target(target)
            commands.judge(metrics.returncode == 0)
        return metrics, output

    def _infra_error_metrics(self, message: str, /) -> FpgaMetrics:
        return FpgaMetrics(returncode=2, infra_error=message)

    def _finish_target_phases(self, target: str, /) -> None:
        """Report ``fpga_impl`` ended unless this is a baseline run."""
        if getattr(self, "_execution_role", "candidate") != "baseline":
            report_phase_end(target, "fpga_impl")

    def _implement_target(self, target: str) -> tuple[FpgaMetrics, str]:
        """Configure, run, and interpret one build inside the Sandbox."""
        try:
            prepared = self._prepare_fpga_command(target)
        except Exception as exc:  # isolate arbitrary adapter/configure failures
            logger.debug("fpga_impl EDAM/configure failed for %s", target, exc_info=True)
            msg = f"fpga setup failed: {exc}"
            return FpgaMetrics(returncode=2, infra_error=msg), msg

        build = prepared.build
        if build.fingerprint and not getattr(self.args, "no_cache", False):
            cached = self._load_cached_metrics(target, prepared)
            if cached is not None:
                return self._attach_recipe_evidence(cached, prepared), ""

        # F-26: the full log only lands at the END of a long P&R run, so
        # claim the log now — a tail during the wait must not read the
        # previous run's utilization/timing tail as this run's progress.
        # The command is not path-remapped: ``make -C <rel>`` resolves from the
        # shared Sandbox workspace.
        self._announce_run(prepared, target)
        result = prepared.tool_set.run(
            build,
            lambda command: self._run_command(
                target, command, prepared.source_bytes, build.kill_logs
            ),
        )
        metrics, combined = prepared.tool_set.read_run(build, result, prepared.project_paths)
        metrics.synth_waivers = prepared.synth_waivers
        if Path(self.args.work_dir) == getattr(self, "_project_root", None):
            persist_run_log(build.work_root / RUN_LOG_NAME, combined, root=self.args.work_dir)
            metrics.log_path = self._publish_numbered_fpga_log(target, combined)
        self._finish_fresh_run(metrics, prepared, result.dispatched_unix)
        return self._attach_recipe_evidence(metrics, prepared), combined

    def _finish_fresh_run(
        self, metrics: FpgaMetrics, prepared: _PreparedFpgaCommand, dispatched_unix: float | None
    ) -> None:
        """Attach this run's structural trace, then cache a passing run's artifacts."""
        metrics.structural_findings = prepared.tool_set.read_findings(
            prepared.build, min_mtime=dispatched_unix
        )
        if metrics.passed and prepared.build.fingerprint:
            prepared.tool_set.store(
                prepared.build, min_mtime=dispatched_unix, producer_evidence=prepared.run_evidence
            )

    @staticmethod
    def _attach_recipe_evidence(metrics: FpgaMetrics, prepared: Any) -> FpgaMetrics:
        """Attach the recipe materialized for this run to its metrics."""
        metrics.recipe_snapshot = getattr(prepared, "recipe_snapshot", {})
        metrics.recipe_fingerprint = getattr(prepared, "recipe_fingerprint", "")
        current_evidence = getattr(prepared, "run_evidence", {})
        if metrics.cached:
            metrics.cache_consumer_run_id = str(current_evidence.get("run_id", ""))
        else:
            metrics.run_evidence = {**current_evidence, **metrics.run_evidence}
        return metrics

    def _load_cached_metrics(
        self, target: str, prepared: _PreparedFpgaCommand
    ) -> FpgaMetrics | None:
        """A stored build, reused only while it passes under the current Synth Waivers."""
        metrics = prepared.tool_set.load_stored(prepared.build)
        if metrics is None:
            return None
        metrics.synth_waivers = prepared.synth_waivers
        if not metrics.passed:
            return None
        self._announce_step("verified build reuse", target)
        return metrics

    def _publish_numbered_fpga_log(self, target: str, text: str) -> str:
        """Publish captured output as best-effort invocation evidence."""
        invocation_dir = self.reserve_invocation_dir()
        if invocation_dir is None:
            return ""
        try:
            return artifacts.publish_bytes(
                invocation_dir,
                ("artifacts", f"fpga_{target_report_slug(target)}", "run.log"),
                text.encode(),
                work_dir=Path(self.args.work_dir),
            )
        except OSError:
            logger.warning("could not publish numbered FPGA log for %s", target, exc_info=True)
            return ""

    def _append_target_notes(
        self,
        lines: list[str],
        failures: list[str],
        configs: list[str],
        current_results: dict[str, FpgaMetrics],
    ) -> None:
        """Append every Target's notes to *lines* and its failure summary to *failures*."""
        for cfg in configs:
            cur = current_results[cfg]
            lines.extend(self._structural_note_lines(cfg, cur))
            lines.extend(
                note_line(cfg, "NOTE", f"clock {clock} is unconstrained, so it has no setup slack")
                for clock, timing in cur.per_clock.items()
                if timing.period_ns is None and timing.fmax_mhz is not None
            )
            lines.extend(note_line(cfg, "NOTE", note) for note in cur.timing_notes)
            if cur.failure_output:
                lines.append(self._format_failure_output(cfg, cur))
            if cur.log_path:
                lines.append(f"  {cfg}: log: {cur.log_path}")
            if not cur.passed:
                failures.append(self._format_failure_summary(cfg, cur))

    def _summary_table_lines(
        self,
        configs: list[str],
        current_results: dict[str, FpgaMetrics],
        baseline_results: dict[str, FpgaMetrics],
        reports: dict[str, ImplementationReport],
    ) -> list[str]:
        """The per-Target table; baseline deltas sit on a dimmed row under their Target."""
        headers = ["Target", "LUT", "FF", "BRAM", "DSP", "WNS", "WHS", "Fmax", "Time", "Status"]
        rows: list[list[str]] = []
        for cfg in configs:
            cur = current_results[cfg]
            rows.append(
                self._summary_row(cfg, cur, comparison_error=reports[cfg].grade == "error")
            )
            delta_row = self._delta_row(cur, baseline_results.get(cfg))
            if delta_row:
                rows.append(delta_row)
        return render_table(headers, rows, max_widths={0: TARGET_WIDTH})

    @staticmethod
    def _summary_row(cfg: str, cur: FpgaMetrics, *, comparison_error: bool) -> list[str]:
        """Cells of one Target's table row (``—`` for a metric the run lacks)."""
        # Timing-worst clock, named only for multi-clock designs.
        worst = worst_clock(cur.per_clock)
        fmax = MISSING
        if worst is not None and worst.fmax_mhz is not None:
            tag = f" [{worst.clock}]" if len(cur.per_clock) > 1 else ""
            fmax = f"{worst.fmax_mhz:.1f} MHz{tag}"
        if cur.infra_error:
            status = "ERROR"
        elif comparison_error:
            # The baseline could not be compared: RESULT is ERROR and names this Target,
            # even when its own run also failed.
            status = "ERROR (baseline)"
        elif not cur.passed:
            status = "FAIL"
        else:
            status = "PASS"
        return [
            cfg,
            f"{cur.lut_count:,}" if cur.lut_count is not None else MISSING,
            f"{cur.ff_count:,}" if cur.ff_count is not None else MISSING,
            str(cur.bram_count) if cur.bram_count is not None else MISSING,
            str(cur.dsp_count) if cur.dsp_count is not None else MISSING,
            f"{cur.wns_ns:.3f} ns" if cur.wns_ns is not None else MISSING,
            f"{cur.whs_ns:.3f} ns" if cur.whs_ns is not None else cur.hold_slack or MISSING,
            fmax,
            "cached" if cur.cached else f"{cur.elapsed_s:.1f}s",
            status_cell(status),
        ]

    @staticmethod
    def _delta_row(cur: FpgaMetrics, base: FpgaMetrics | None) -> list[str]:
        """Dimmed ``Δ +1.0%`` cells under LUT/FF/BRAM/DSP; empty without a baseline delta."""
        if base is None:
            return []
        deltas = [
            delta_pct(getattr(cur, field), getattr(base, field))
            for field in ("lut_count", "ff_count", "bram_count", "dsp_count")
        ]
        if all(pct is None for pct in deltas):
            return []
        return ["", *(colors.dim(f"Δ {pct:+.1f}%") if pct is not None else "" for pct in deltas)]

    @staticmethod
    def _aggregate_detail(
        configs: list[str],
        current_results: dict[str, FpgaMetrics],
        aggregate: ImplementationAggregate,
    ) -> dict[str, Any]:
        detail: dict[str, Any] = {}
        for cfg in configs:
            cur = current_results[cfg]
            block = {
                **({"log": cur.log_path} if cur.log_path else {}),
                **({"live_dirs": dict(cur.dirs)} if cur.dirs else {}),
            }
            if block:
                detail.setdefault("artifacts", {})[cfg] = block
            detail.setdefault("cache", {})[cfg] = {
                "cached": cur.cached,
                "fingerprint": cur.cache_fingerprint or None,
            }
        detail["implementation"] = aggregate.detail
        return detail

    @staticmethod
    def _format_config_line(
        cfg: str, cur: FpgaMetrics, base: FpgaMetrics | None, *, human: bool = False
    ) -> str:
        parts = [
            f"{cur.lut_count:,} LUTs" if cur.lut_count is not None else "-- LUTs",
            f"{cur.ff_count:,} FFs" if cur.ff_count is not None else "-- FFs",
        ]
        if cur.bram_count is not None:
            parts.append(f"{cur.bram_count} BRAMs")
        if cur.dsp_count is not None:
            parts.append(f"{cur.dsp_count} DSPs")
        if cur.wns_ns is not None:
            parts.append(f"WNS {cur.wns_ns:.3f} ns")
        if cur.whs_ns is not None:
            parts.append(f"WHS {cur.whs_ns:.3f} ns")
        # One representative Fmax on the summary line = the timing-worst clock
        # (lowest Fmax). The authoritative per-clock breakdown is in the report.
        worst = worst_clock(cur.per_clock)
        if worst is not None and worst.fmax_mhz is not None:
            label = f"{worst.fmax_mhz:.1f} MHz"
            if len(cur.per_clock) > 1:
                label += f" (worst: {worst.clock})"
            parts.append(label)
        parts.append(
            "cached"
            if cur.cached
            else (format_duration(cur.elapsed_s) if human else f"{cur.elapsed_s:.1f}s")
        )
        if base:
            deltas = []
            for label, cur_val, base_val in (
                ("LUTs", cur.lut_count, base.lut_count),
                ("FFs", cur.ff_count, base.ff_count),
                ("BRAMs", cur.bram_count, base.bram_count),
                ("DSPs", cur.dsp_count, base.dsp_count),
            ):
                pct = delta_pct(cur_val, base_val)
                if pct is not None:
                    sign = "+" if pct >= 0 else ""
                    deltas.append(f"{label} {sign}{pct:.1f}%")
            if deltas:
                parts.append("(" + ", ".join(deltas) + ")")
        suffix = ""
        if cur.infra_error:
            suffix = " ERROR"
        elif not cur.passed:
            suffix = " FAIL"
        line = f"[fpga] {cfg:<16}" + "   ".join(parts) + suffix
        return (
            ProgressText(line, record_text=FpgaImplFlow._format_config_line(cfg, cur, base))
            if human
            else line
        )

    @staticmethod
    def _format_critical_line(cfg: str, cur: FpgaMetrics) -> str:
        return note_line(cfg, "CRITICAL", cur.critical_summary())

    def _structural_note_lines(self, cfg: str, cur: FpgaMetrics) -> list[str]:
        """The Synth Waiver rows of a judged run with a trace, else the counts' CRITICAL line."""
        match = cur.synth_waiver_match
        if match is None:
            return [self._format_critical_line(cfg, cur)] if cur.has_critical else []
        rows = synth_waivers.report_rows(
            match, top_comb_loop_note=self._tool_set(cfg).top_comb_loop_note or None
        )
        lines = [note_line(cfg, label, text) for label, text in rows]
        if cur.multi_driven and not match.unwaived:
            lines.append(note_line(cfg, "CRITICAL", f"{cur.multi_driven} multi-driven"))
        return lines

    @staticmethod
    def _format_failure_output(cfg: str, cur: FpgaMetrics) -> str:
        """Render the captured log/stderr tail under the config line."""
        indented = "\n".join(f"    {ln}" for ln in cur.failure_output.splitlines())
        return f"  {cfg}: subprocess output:\n{indented}"

    @staticmethod
    def _format_failure_summary(cfg: str, cur: FpgaMetrics) -> str:
        """The first reason a Target failed, in the order a reader fixes them."""
        if cur.infra_error:
            return f"{cfg}: infrastructure error: {cur.infra_error}"
        reasons = (
            (cur.timed_out, "timeout"),
            (not cur.has_primary_metrics, "missing LUT/FF metrics"),
            (not cur.timing_met, "timing not met"),
            (cur.has_critical, f"critical conditions: {cur.critical_summary()}"),
            (not cur.structural_trace_complete, "Synth Waiver netlist trace did not complete"),
        )
        return f"{cfg}: " + next((text for failed, text in reasons if failed), "failed")

    def _build_implementation_report(
        self, context: ImplementationContext, current: FpgaMetrics, baseline: FpgaMetrics | None
    ) -> ImplementationReport:
        """Adapt native FPGA evidence to the shared canonical schema."""
        return build_fpga_implementation_report(context, current, baseline)


if __name__ == "__main__":
    FpgaImplFlow().cli()
