"""MutationFlow — the Booley Flow ``booley flow mutation``: deterministic, isolated mutation testing.

A run needs no model and no agent CLI:

  1. The Mutant generator selects ``--count`` Mutants of the scope files for
     ``--seed`` (default 0): the same RTL, count and seed give the same Mutants.
  2. The untouched project is built and run as the campaign baseline; every
     test of the Target must pass on it.
  3. Each Mutant is applied only to private build source copies and simulated.
     The compiler decides whether a Mutant is valid; a Mutant that does not
     build is dropped and the next candidate takes its number.
  4. A Mutant is detected when a Target test fails on it or runs past its
     baseline-scaled time limit ("detected (timeout)").

The scope defaults to the Target's own RTL.  Every run rebuilds the baseline
and every Mutant, so a result never depends on stale builds.

Exit codes:
  0 — detected Mutants >= threshold (pass)
  1 — detected Mutants < threshold (fail)
  2 — error (generator, baseline or infrastructure failure, ...)
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar, Literal
from urllib.parse import quote

from booley.config.project_config import load_test_configuration_field
from booley.core.atomic_files import Durability, atomic_write_text
from booley.core.booley_dir import BooleyPaths
from booley.core.boundary import BoundaryError
from booley.core.directories import make_directories
from booley.core.sharing_retry import replace_file
from booley.flows import artifacts as _artifacts
from booley.flows import flow_inputs, tool_runs
from booley.flows.base import BuiltinFlow, SubprocessResult
from booley.flows.cli_help import CliHelp
from booley.flows.flow_config import tb_top_for_target
from booley.flows.job_estimates import JobRequest, sim_job_request
from booley.flows.job_resources import ResourceLabel, judged_commands
from booley.flows.memory_admission import MemoryAdmissionPlan, measure_coordinator_claim
from booley.flows.metric_declarations import COUNTED_ITEM_CHARS
from booley.flows.mutation import workspace
from booley.flows.mutation.build_sources import (
    materialize_build_mutation,
    validate_mutation_closure,
)
from booley.flows.mutation.cli import MutationArguments
from booley.flows.mutation.equivalence import generated_cpp, verilator_version
from booley.flows.mutation.generator import (
    GENERATOR_VERSION,
    Mutant,
    TargetDesign,
    generate_mutants,
    parser_version,
)
from booley.flows.mutation.memory_claims import CampaignClaims, MutationInvocation
from booley.flows.mutation.metrics import mutation_metrics_detail
from booley.flows.mutation.operators import MutantGeneratorError, SourceParseError
from booley.flows.mutation.report_blocks import mutation_report_blocks
from booley.flows.mutation.request import MutationRequest
from booley.flows.mutation.score import default_min_detected
from booley.flows.mutation.snippet import detection_snippet, tail, tail_snippet
from booley.flows.mutation.variants import MutationVariantError, MutationVariantPlan
from booley.flows.plan import FlowPlan, WorkUnitPlan, normalize_plan_path, stable_unit_id
from booley.flows.prepared_invocation import PreparedInvocation
from booley.flows.run_log import persist_run_log
from booley.flows.sim.execution import (
    STATE_OK,
    TIMEOUT_ACTIVE_DETAIL,
    VERDICT_FAIL,
    VERDICT_PASS,
    CocotbResults,
    PreparedSimulationBuild,
    ProcessInvoker,
    SimulationBuildHandle,
    SimulationBuildPreparationError,
    SimulationExecution,
    SimulationLaunch,
    SimulationOptions,
    has_simulation_timeout,
    infra_error_reason,
    literal_run_cwd_problem,
    parse_results_line,
    resolve_pre_sim_build_access,
    simulation_target_slots,
    target_test_plan,
    unstaged_runtime_input_diagnostic,
)
from booley.flows.simulator_family import matching_eda_tool, normalize_eda_tool
from booley.flows.source_paths import ProjectSourcePaths
from booley.flows.target_campaign import (
    CampaignUnit,
    TargetCampaign,
    all_campaign_results_match,
    resolve_target_campaign,
)
from booley.flows.target_parameters import sv_byte_string_literal, vlogparam_specs
from booley.flows.target_test_plan import TargetTestPlan, batch_test_runs
from booley.flows.target_test_suite import (
    NoRunnableTestsError,
    TargetTestSuite,
    require_runnable_target_test_suite,
)
from booley.flows.tool_runs import oom_context_of, oom_kill_of
from booley.fusesoc import target_setup, target_sources
from booley.presentation import colors
from booley.runtime import job_slots
from booley.runtime.endpoint_execution import (
    EXIT_ERROR,
    EXIT_FAILURE,
    EXIT_SUCCESS,
    EndpointOutcome,
)
from booley.runtime.platform_paths import posix_relpath
from booley.runtime.python_artifacts import python_artifact_root, relocate_python_artifacts
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import FuseSocError, TargetHandle, TargetInspection
from booley.targets.selection import TargetSectionConflictError

logger = logging.getLogger(__name__)

# The clock that times each test run; tests replace it, never ``time.monotonic``.
_monotonic = time.monotonic

# Every tool the Mutation Flow starts is measured and recorded under its name.
run_tool = functools.partial(tool_runs.run_tool, flow="mutation")

#: Source suffixes the generator and the variant applier accept.
_MUTATION_SUFFIXES = frozenset({".v", ".vh", ".sv", ".svh"})
#: ``file_type`` prefixes of Verilog and SystemVerilog sources.
_HDL_FILE_TYPES = ("verilogSource", "systemVerilogSource")
#: ``--count`` of a run that names none.
_DEFAULT_COUNT = 10
#: What a Mutation plan cannot show before the run.
_PLANNING_DISCLOSURES = (
    "Each Mutant's build and simulation are generated when the run executes; "
    "the plan lists no commands.",
)
#: Macros a simulator defines itself, by its lower-case ``eda_tool`` name: the elaboration
#: of the Target takes the same ``ifdef`` branches as its build.
_SIMULATOR_DEFINES = {
    "verilator": {"VERILATOR": "1"},
    "icarus": {"__ICARUS__": "1"},
    "iverilog": {"__ICARUS__": "1"},
}
#: Built-in default timescales when a simulator compiles unannotated design elements.
_SIMULATOR_DEFAULT_TIMESCALES = {"verilator": "1ps/1ps", "icarus": "1s/1s", "iverilog": "1s/1s"}
_VERILATOR_TIMESCALE_FLAGS = frozenset({"timescale", "timescale-override"})
_VERILATOR_OPTION_FILE_FLAGS = frozenset({"-f", "-F", "--file"})
_VC_COMMENT = re.compile(r"(?:^|\s)//.*|^\s*#.*|/\*.*?\*/")
_TIMESCALE_VALUE = re.compile(r"^(1|10|100)(s|ms|us|ns|ps|fs)$")
_TIMESCALE_MAGNITUDE = {"1": 0, "10": 1, "100": 2}
_TIMESCALE_UNIT_EXP = {"s": 0, "ms": -3, "us": -6, "ns": -9, "ps": -12, "fs": -15}
#: Tags (besides the testbench role) that take a Target input out of the default scope.
_UNMUTATED_FILE_TAGS = frozenset({"vendored", "generated"})

# The least of a survived Mutant's source text kept on each side of its listed line.
_MIN_SNIPPET_CHARS = 20

#: Said only when the Target's own RTL was the scope, where choosing files can fix the run.
_PASS_SCOPE_HINT = "pass --scope to choose the files to mutate"
#: Baseline-scaled Mutant time limit: ``max(10 x baseline, 30 s)``, capped at 300 s.
_MUTANT_TIMEOUT_FACTOR = 10
_MUTANT_TIMEOUT_FLOOR_S = 30
_MUTANT_TIMEOUT_CAP_S = 300
#: Seconds the outer hard kill waits past the simulator's own limit, so the adapter
#: stops a hang first and prints its TIMEOUT line.
_MUTANT_HARD_KILL_MARGIN_S = 5
#: Seconds one build (FuseSoC setup excluded) may compile before it ends the campaign.
_BUILD_TIMEOUT_S = 900


#: Per-mutant sim-log cap. Deliberately small: this file is written once per
#: mutant, the mutant count has no upper bound, and a chatty testbench can emit
#: megabytes per run. What a reader needs from a
#: mutant log is the verdict and the last thing the design did, both in the
#: tail — the full transcript of a run that has already been graded is not
#: worth unbounded disk (cf. the 20 GB trace.fst incident).
_MUTANT_LOG_MAX_BYTES = 256 * 1024


#: Statuses a shell or the adapter's own handler report for a death by these signals.
_SIGNAL_EXIT_BASE = 128
# signal.SIGKILL does not exist on Windows; the number is 9 everywhere it is reported.
_SIGKILL = 9


def _adapter_signal(returncode: int) -> int:
    """The signal an adapter's exit status reports, or 0: killed, or SIGKILL/SIGTERM by shell."""
    if returncode < 0:
        return -returncode
    for number in (_SIGKILL, int(signal.SIGTERM)):
        if returncode == _SIGNAL_EXIT_BASE + number:
            return int(number)
    return 0


def _killing_signal(process: SubprocessResult, launch: SimulationLaunch) -> str:
    """The signal that killed a run from outside Booley, as its name; ``""`` for none.

    The adapter's own death by a signal counts, and so does its simulator's SIGKILL (the
    out-of-memory killer's mark) when the adapter's authenticated result says the run
    ended ``completed``, whatever verdict the adapter printed: a deadline, guard or
    timeout kill is Booley's own verdict, and a simulator that aborts itself (SIGABRT
    from ``$fatal``) is a detection. A run Booley's hard kill stopped has no signal.
    """
    if process.timed_out:
        return ""
    number = _adapter_signal(process.returncode)
    adapter = launch.adapter
    if (
        not number
        and adapter is not None
        and adapter.termination == "completed"
        and adapter.simulator_returncode == -_SIGKILL
    ):
        number = _SIGKILL
    if not number:
        return ""
    try:
        return signal.Signals(number).name
    except ValueError:
        return str(number)


def _infra_failure_reason(proc: SubprocessResult) -> str:
    """The run-half's infra-failure reason, or ``""`` when the sim really ran.

    A run-half that never started the simulator (no built binary, missing
    cocotb install) prints ``[SIM_INFRA_ERROR] <reason>`` and exits non-zero.
    That exit code says nothing about the design, so both graders here — the
    baseline run and the kill/survive sweep — must ask this
    first and treat a non-empty answer as "no observation" (SETUP-F-41).
    """
    combined = proc.stdout + proc.stderr
    if (reason := infra_error_reason(combined)) is None:
        # A declared copyto input the TB could not open is the same "no
        # observation" the Simulation Flow classifies as infrastructure.
        return unstaged_runtime_input_diagnostic(combined)
    return reason


# Marker files (under the build dir) record the edalize binary dir relative to
# the Project Root and its resolved EDA-tool family. _run_elab writes them; later
# steps (the Verilator comparison, EDA-tool lookup) read them instead of
# re-resolving the Target.
_EDALIZE_BINDIR_MARKER = ".booley_edalize_bindir"
_EDALIZE_EDA_TOOL_MARKER = ".booley_edalize_eda_tool"
# First line of ``verilator --version``, probed in the baseline build's own environment.
_VERILATOR_VERSION_MARKER = ".booley_verilator_version"


def _record_build_markers(
    build_path: Path, prepared: PreparedSimulationBuild, work_dir: Path
) -> None:
    """Write the bin-dir and EDA-tool markers of one build."""
    (build_path / _EDALIZE_BINDIR_MARKER).write_text(
        posix_relpath(prepared.build_root, work_dir), encoding="utf-8"
    )
    (build_path / _EDALIZE_EDA_TOOL_MARKER).write_text(prepared.eda_tool, encoding="utf-8")


def _unit_names(unit: CampaignUnit, batched: bool) -> tuple[str, ...]:
    """The Test names one unit's process runs; empty for the unnamed invocation."""
    if batched:
        return unit.selected_tests
    return () if unit.test_name is None else (unit.test_name,)


def _unit_run(test_name: str, launch: SimulationLaunch, batched: bool) -> MutationTestRun:
    """The campaign's evidence of one launch, which its own classification judges."""
    process = launch.process
    if process is None:
        failure = launch.outcome.infrastructure_failure
        assert failure is not None, "a launch that started nothing reports why"
        why = f"Simulation runtime input setup failed: {failure.message}"
        return MutationTestRun(test_name=test_name, error=why, requires_cocotb_results=batched)
    return MutationTestRun(
        test_name=test_name,
        process=process,
        timed_out=process.timed_out,
        output=process.stdout + process.stderr,
        requires_cocotb_results=batched,
        killed_by=_killing_signal(process, launch),
    )


def _not_run_unit(unit: CampaignUnit, *, batched: bool) -> MutationTestRun:
    """Record a remaining campaign unit skipped after an earlier unit detected the Mutant."""
    detail = f"not_run: {', '.join(unit.selected_tests)}" if unit.selected_tests else "not_run"
    return MutationTestRun(
        test_name=unit.display_name, output=detail, requires_cocotb_results=batched, not_run=True
    )


def _run_until_detected(
    units: Sequence[CampaignUnit],
    run_unit: Callable[[CampaignUnit], MutationTestRun],
    *,
    batched: bool,
) -> list[MutationTestRun]:
    """Run campaign units in order, stopping once a unit conclusively detects the Mutant."""
    runs: list[MutationTestRun] = []
    for index, unit in enumerate(units):
        run = run_unit(unit)
        runs.append(run)
        if MutationFlow._classify_mutation_run(run, timeout_is_inconclusive=False).detected:
            runs.extend(_not_run_unit(rem, batched=batched) for rem in units[index + 1 :])
            break
    return runs


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Elaboration:
    """What one build of the Target (pristine or with a replacement) settled on."""

    passed: bool
    output: str
    #: The last tool the build ran, for the out-of-memory probe; ``None`` when none ran.
    process: SubprocessResult | None


class _SourcePreparationError(Exception):
    """Preparing the sources of one build failed before its compile."""


@dataclass
class MutationSpec:
    """One generated Mutant, in the form the variant applier consumes."""

    index: int
    category: str  # the Mutation Operator's name
    file: str
    line: int
    original_code: str
    mutated_code: str
    mutant_id: str = ""  # the generator's stable ID of this Mutant
    site_original: str = ""
    site_mutated: str = ""

    def __post_init__(self) -> None:
        if not self.site_original:
            self.site_original = self.original_code
        if not self.site_mutated:
            self.site_mutated = self.mutated_code

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "id": self.mutant_id,
            "category": self.category,
            "file": self.file,
            "line": self.line,
            "original_code": self.site_original,
            "mutated_code": self.site_mutated,
        }


@dataclass
class MutationResult:
    index: int
    detected: bool = False
    #: Why this Mutant's outcome cannot be trusted; empty for every judged Mutant.
    inconclusive_reason: str = ""
    #: The failure or timeout line of the run that detected the Mutant, else the
    #: tail of a survivor's output (both capped at 200 chars), or the reason a
    #: Mutant was inconclusive.
    sim_output_snippet: str = ""
    #: Project-relative path of this mutant's full simulator output. The
    #: snippet above is short; for a mutant the testbench failed to kill
    #: there is no error text at all, so the log is the only place the run's
    #: behaviour can be inspected. Empty when the log could not be written.
    log_path: str = ""
    #: First public Target test whose verdict killed this mutant. Cocotb
    #: batches are recovered from their structured results line; classic
    #: Targets use the first failing campaign unit.
    first_killing_test: str = ""
    #: The Mutant was detected because a test ran past its time limit, not
    #: because a test failed.
    timed_out: bool = False
    #: Whether the Mutant finished building; ``False`` when an OOM kill aborted the build.
    built: bool = True


@dataclass
class MutationTestRun:
    """Outcome of one test within a Target-wide mutation campaign."""

    test_name: str
    process: SubprocessResult | None = None
    timed_out: bool = False
    error: str = ""
    output: str = ""
    requires_cocotb_results: bool = False
    #: Wall-clock seconds the test took; the baseline's scale the Mutant limits.
    duration_s: float = 0.0
    #: The signal that killed the run when nobody in Booley sent it (the out-of-memory
    #: killer's SIGKILL); such a run says nothing about the Mutant. ``""`` for none.
    killed_by: str = ""
    #: Why the out-of-memory kill that ended the run says nothing about the Mutant; ``""`` for none.
    oom_kill: str = ""
    #: Unit was not launched because an earlier unit already conclusively detected the Mutant.
    not_run: bool = False

    @functools.cached_property
    def cocotb_results(self) -> CocotbResults | None:
        """The cocotb results line of ``output``; ``None`` when absent or malformed."""
        return parse_results_line(self.output)


@dataclass(frozen=True)
class VariantSuiteVerdict:
    """One complete mutant-suite classification from trustworthy evidence."""

    detected: bool = False
    first_killing_test: str = ""
    inconclusive_reason: str = ""
    timed_out: bool = False
    #: The run whose verdict this is; set only by ``_classify_variant_suite`` on
    #: a detection, so the report snippet comes from the run that killed the Mutant.
    detecting_run: MutationTestRun | None = field(default=None, compare=False, repr=False)


@dataclass
class MutationSummary:
    specs: list[MutationSpec] = field(default_factory=list)
    results: list[MutationResult] = field(default_factory=list)

    @property
    def detected_count(self) -> int:
        return sum(1 for r in self.results if r.detected and not r.inconclusive_reason)

    @property
    def detected_timeout_count(self) -> int:
        """Detected Mutants whose detection was a timeout (a subset of ``detected_count``)."""
        return sum(
            1 for r in self.results if r.detected and r.timed_out and not r.inconclusive_reason
        )

    @property
    def not_detected_count(self) -> int:
        return sum(1 for r in self.results if not r.detected and not r.inconclusive_reason)

    def surviving_specs(self) -> list[MutationSpec]:
        """Valid mutants the testbench failed to kill — the real coverage gaps.

        The single most actionable output of a mutation run is *which* mutant
        survived and where; reporting only a count left it unrecoverable
        (QA_REPORT C2.4).
        """
        result_map = {r.index: r for r in self.results}
        return [
            spec
            for spec in self.specs
            if (r := result_map.get(spec.index)) is not None
            and not r.detected
            and not r.inconclusive_reason
        ]

    def classify(self) -> list[dict[str, Any]]:
        classified: list[dict[str, Any]] = []
        result_map = {r.index: r for r in self.results}
        for spec in self.specs:
            r = result_map.get(spec.index)
            if r is None:
                status = "untested"
            elif r.inconclusive_reason:
                status = "inconclusive"
            elif r.detected:
                status = "detected"
            else:
                status = "not_detected"
            classified.append(
                {
                    "index": spec.index,
                    "id": spec.mutant_id,
                    "category": spec.category,
                    "file": spec.file,
                    "line": spec.line,
                    "status": status,
                    "timed_out": bool(r and r.detected and r.timed_out),
                    "sim_output_snippet": r.sim_output_snippet if r else "",
                    "log": (r.log_path if r else "") or None,
                    "first_killing_test": (r.first_killing_test if r else "") or None,
                }
            )
        return classified


# ---------------------------------------------------------------------------
# Language-neutral source-size budgeting
# ---------------------------------------------------------------------------


def compute_source_size_budget(scope_files: list[str], work_dir: Path) -> dict:
    """Choose an auto budget from source size without interpreting HDL syntax."""
    MIN_COUNT = 3
    MAX_COUNT = 25
    source_bytes = 0
    source_lines = 0
    readable_files = 0
    files = []
    for rel in scope_files:
        path = Path(rel) if Path(rel).is_absolute() else work_dir / rel
        source = path.read_bytes()
        readable_files += 1
        source_bytes += len(source)
        lines = source.count(b"\n") + int(bool(source) and not source.endswith(b"\n"))
        source_lines += lines
        files.append({"path": rel, "source_lines": lines, "source_bytes": len(source)})
    formula_count = max(MIN_COUNT, min(MAX_COUNT, round(math.sqrt(source_lines or 1))))

    return {
        "files": files,
        "method": "language_neutral_source_size",
        "readable_files": readable_files,
        "source_lines": source_lines,
        "source_bytes": source_bytes,
        "formula_count": formula_count,
        "MIN": MIN_COUNT,
        "MAX": MAX_COUNT,
    }


# ---------------------------------------------------------------------------
# Artifact generation (markdown summaries)
# ---------------------------------------------------------------------------

#: Said once after the survivors: why the default threshold is not "all".
EQUIVALENT_MUTANT_NOTE = (
    "Some surviving Mutants may be equivalent (they change no observable behavior), "
    "which is why the default threshold is 80 % of the count, not all of it."
)


#: After the per-file elaboration line: why two Mutants may test one behavior.
_DUPLICATE_RISK_NOTE = (
    "[mutation_test] Parameter values were unknown to the generator, so Mutants may "
    "duplicate each other; duplicates are removed only on Verilator Targets"
)


def _elaboration_fallback_lines(identity: Mapping[str, Any]) -> list[str]:
    """The report lines saying the Mutants were generated per file, and what that risks."""
    if not (reason := identity.get("elaboration_fallback")):
        return []
    return [
        f"[mutation_test] Target elaboration failed, Mutants generated per file: {reason}",
        _DUPLICATE_RISK_NOTE,
    ]


def generate_specs_markdown(specs: list[MutationSpec]) -> str:
    lines = [
        "# Mutation Specifications",
        "",
        "| # | ID | Operator | File:Line | Original | Mutated |",
        "|---|----|----------|-----------|----------|---------|",
    ]
    for s in specs:
        lines.append(
            f"| {s.index} | {s.mutant_id} | {s.category} | "
            f"{s.file}:{s.line} | "
            f"`{_markdown_table_cell(s.site_original)}` | "
            f"`{_markdown_table_cell(s.site_mutated)}` |"
        )
    return "\n".join(lines) + "\n"


def _generate_failed_specs_markdown(failures: Sequence[_FailedBuild]) -> str:
    """Markdown table mapping failed candidate Mutant IDs to their changes and build logs."""
    lines = [
        "# Failed Candidate Build Specifications",
        "",
        "| ID | Operator | File:Line | Original | Mutated | Build Log |",
        "|----|----------|-----------|----------|---------|-----------|",
    ]
    for failure in failures:
        spec = failure.spec
        log_cell = (
            f"[{failure.log_name}]({quote(failure.log_name, safe='/:._-')})"
            if failure.log_name
            else ""
        )
        lines.append(
            f"| {spec.mutant_id} | {spec.category} | "
            f"{spec.file}:{spec.line} | "
            f"`{_markdown_table_cell(spec.site_original)}` | "
            f"`{_markdown_table_cell(spec.site_mutated)}` | "
            f"{log_cell} |"
        )
    return "\n".join(lines) + "\n"


def _empty_sweep_diagnosis(plan: MutationRunPlan, sweep: VariantSweep) -> tuple[str, str]:
    """Choose the empty-sweep ERROR reason and hint from the actual drop collections."""
    scope = ", ".join(plan.scope_files)
    failed = len(sweep.invalid_dropped)
    equivalent = len(sweep.equivalent_dropped)
    if failed and equivalent:
        reason = (
            f"no scorable Mutant remained ({failed} failed to build, "
            f"{equivalent} equivalent to baseline)"
        )
        hint = (
            f"candidates of {scope} for Target '{plan.target}' either failed to build "
            f"({failed}) or matched the baseline build ({equivalent}); inspect the failed "
            f"candidate specs and build logs or choose files whose modules "
            f"'{plan.tb_top}' elaborates"
        )
    elif failed:
        reason = f"no candidate Mutant built ({failed} failed to build)"
        hint = (
            f"candidate Mutants of {scope} failed to build for Target '{plan.target}'; "
            f"inspect the failed candidate specs and build logs"
        )
    else:
        reason = "no candidate Mutant changes what the Target builds"
        hint = (
            f"none of the Mutants of {scope} changes what Target '{plan.target}' builds; "
            f"choose files whose modules '{plan.tb_top}' elaborates"
        )
    if plan.scope_defaulted:
        hint += f"; {_PASS_SCOPE_HINT}"
    return reason, hint


def _mutation_source_link(spec: MutationSpec, variant_paths: dict[int, str]) -> str:
    label = f"{spec.file}:{spec.line}"
    path = variant_paths.get(spec.index)
    return f"[{label}]({quote(path, safe='/:._-')})" if path else label


def _markdown_table_cell(value: object) -> str:
    return " ".join(str(value).split()).replace("|", r"\|")


def _status_label(row: dict[str, Any]) -> str:
    """The human wording of a classified Mutant's status."""
    if row["timed_out"]:
        return "detected (timeout)"
    return str(row["status"]).replace("_", " ")


def _table_snippet(row: Mapping[str, Any]) -> str:
    """Format a classified Mutant's snippet for the 60-char ``Snippet`` table cell."""
    snippet = str(row["sim_output_snippet"])
    if row["status"] == "not_detected":
        non_empty = [" ".join(line.split()) for line in snippet.splitlines() if line.strip()]
        snippet = non_empty[-1] if non_empty else ""
    return _markdown_table_cell(snippet[:60])


_AttemptOutcome = Literal["kept", "unbuilt", "build_failure", "other"]


def _replaced_build_failures(outcomes: Sequence[_AttemptOutcome], requested: int) -> int:
    """How many build failures were replaced by a later built Mutant."""
    initial = outcomes[:requested]
    bf_pending: deque[int] = deque(1 for outcome in initial if outcome == "build_failure")
    other_pending = sum(outcome == "other" for outcome in initial)
    replaced = 0
    for outcome in outcomes[requested:]:
        if outcome == "kept":
            if other_pending:
                other_pending -= 1
            else:
                replaced += bf_pending.popleft()
        elif outcome == "unbuilt":
            if bf_pending:
                bf_pending.popleft()
            else:
                other_pending -= 1
        elif outcome == "build_failure":
            if bf_pending:
                bf_pending[0] += 1
            else:
                other_pending -= 1
                bf_pending.append(1)
    return replaced


def _build_failures_line(failed: int, replaced: int) -> str | None:
    """The report line summarizing candidates that did not build and how many were replaced."""
    if not failed:
        return None
    noun, verb = (
        ("candidate Mutant did", "was") if failed == 1 else ("candidate Mutants did", "were")
    )
    if replaced == failed:
        return f"[mutation_test] {failed} {noun} not build and {verb} replaced"
    if replaced:
        return f"[mutation_test] {failed} {noun} not build ({replaced} replaced)"
    return f"[mutation_test] {failed} {noun} not build and {verb} dropped"


def _time_limit_lines(time_limits: Mapping[str, MutantTimeLimit]) -> list[str]:
    """Markdown lines showing each test run's baseline duration and Mutant time limit."""
    if not time_limits:
        return []
    lines = [
        "## Time limits",
        "",
        f"A Mutant's test run is stopped after {_MUTANT_TIMEOUT_FACTOR} x its baseline "
        f"duration, at least {_MUTANT_TIMEOUT_FLOOR_S} s and at most {_MUTANT_TIMEOUT_CAP_S} s.",
        "",
        "| Test run | Baseline | Limit |",
        "|----------|----------|-------|",
    ]
    lines += [
        f"| `{_markdown_table_cell(name)}` | {limit.baseline_s:.2f} s | {limit.limit_s} s |"
        for name, limit in time_limits.items()
    ]
    return [*lines, ""]


def _identity_lines(identity: Mapping[str, Any], count_label: str | None = None) -> list[str]:
    """Markdown lines naming everything that reproduces this run's Mutants.

    ``count_label`` replaces the bare count when it was derived (``--count auto``).
    """
    lines = [
        "## Identity",
        "",
        f"- Seed: {identity['seed']}",
        f"- Count: {count_label or identity['count']}",
        f"- Generator version: {identity['generator_version']}",
        f"- pyslang version: {identity['pyslang_version']}",
    ]
    if "verilator_version" in identity:
        lines.append(f"- Verilator version: {identity['verilator_version']}")
    if identity.get("elaboration") == "target":
        lines.append("- Elaboration: Target")
    elif "elaboration" in identity:
        lines.append(f"- Elaboration: per file ({identity['elaboration_fallback']})")
    lines.append("- Scope file hashes:")
    lines += [f"  - `{name}`: {digest}" for name, digest in identity["scope_hashes"].items()]
    return [*lines, ""]


def generate_results_markdown(
    summary: MutationSummary,
    min_detected: int,
    *,
    variant_paths: dict[int, str] | None = None,
    identity: Mapping[str, Any] | None = None,
    count_label: str | None = None,
    time_limits: Mapping[str, MutantTimeLimit] | None = None,
) -> str:
    variant_paths = variant_paths or {}
    classified = summary.classify()
    specs_by_index = {spec.index: spec for spec in summary.specs}
    valid = summary.detected_count + summary.not_detected_count
    status = "PASS" if summary.detected_count >= min_detected else "FAIL"
    lines = [
        "# Mutation Test Results",
        "",
        f"Detected: {summary.detected_count}/{valid} (required: {min_detected}) -- **{status}**",
        "",
        f"- Detected: {summary.detected_count}",
        f"- Detected (timeout): {summary.detected_timeout_count} (included in Detected)",
        f"- Not detected: {summary.not_detected_count}",
        "",
    ]
    # Call out the survivors explicitly: the actionable output of the run.
    survivors = summary.surviving_specs()
    if survivors:
        # Each survivor cites its own sim log: a killed mutant leaves a failure
        # message to read, a survivor leaves a clean passing run, so the log is
        # the only way to see what the design actually did under the mutation.
        log_by_index = {r.index: r.log_path for r in summary.results}
        lines += ["## Not detected", ""]
        for s in survivors:
            log = log_by_index.get(s.index)
            where = f" — sim log: {log}" if log else ""
            lines.append(
                f"- **{_mutation_source_link(s, variant_paths)}** ({s.category}): "
                f"`{s.site_original}` -> `{s.site_mutated}`{where}"
            )
        lines += ["", EQUIVALENT_MUTANT_NOTE, ""]
    lines += [
        "| # | Mutation | Mutated RTL | Status | First killing test | Snippet |",
        "|---|----------|-------------|--------|--------------------|---------|",
    ]
    for c in classified:
        spec = specs_by_index[c["index"]]
        lines.append(
            f"| {c['index']} | {_markdown_table_cell(c['category'])}: "
            f"`{_markdown_table_cell(spec.site_original)}` → "
            f"`{_markdown_table_cell(spec.site_mutated)}` | "
            f"{_mutation_source_link(spec, variant_paths)} | "
            f"{_status_label(c)} | "
            f"{_markdown_table_cell(c['first_killing_test'] or '')} | "
            f"{_table_snippet(c)} |"
        )
    lines.append("")
    lines += _time_limit_lines(time_limits or {})
    if identity is not None:
        lines += _identity_lines(identity, count_label)
    return "\n".join(lines).rstrip("\n") + "\n"


# ---------------------------------------------------------------------------
# Run configuration
# ---------------------------------------------------------------------------


class UnsupportedSimTargetError(RuntimeError):
    """The mutation loop cannot drive this sim Target, and says why.

    Raised at ``_run`` time (before any build) so an unsupported Target costs
    one ``.core`` read. The message is surfaced verbatim as the Flow's
    ``report_text`` — it must name the Target and the concrete reason
    (SETUP-F-40).
    """


@dataclass(frozen=True)
class CocotbSimTarget:
    """The cocotb identity of a sim Target.

    ``module`` is the Target's declared ``cocotb_module``; ``eda_tool`` is the
    normalized run-half family (``icarus``/``verilator``). Absence of this
    object means the Target is a classic SV Target driven through the pinned
    ``V<top>`` binary.
    """

    module: str
    eda_tool: str


@dataclass
class MutationRunPlan:
    """Resolved run configuration.

    Bundles the scope + budget cluster computed once during planning and threaded
    unchanged down to result assembly, instead of re-listing the fields at
    every hop.
    """

    scope_files: list[str]
    scope_hashes: dict[str, str]
    work_dir: Path
    target: str
    tb_top: str
    report_dir: Path | None
    min_detected: int
    count: int
    auto_mode: bool
    formula_count: int
    source_size_budget: dict | None
    seed: int = 0
    #: ``min_detected`` came from the caller, so a generator
    #: shortfall does not recompute it.
    explicit_min_detected: bool = True
    #: The scope is the Target's own RTL because ``--scope`` was omitted,
    #: so only then does "pass --scope" fit a failure.
    scope_defaulted: bool = False

    def auto_count_fields(self, scored: int) -> dict[str, Any]:
        """The ``--count auto`` fields shared by the report detail and the manifest.

        Empty for an explicit count. ``scored`` is the number of Mutants actually
        scored, so a generator, equivalence, or duplicate shortfall alone can set ``budget_capped``.
        """
        if not self.auto_mode:
            return {}
        return {
            "auto": True,
            "formula_count": self.formula_count,
            "budget_capped": scored < self.formula_count,
        }

    def count_label(self) -> str:
        """The count as the report shows it, naming the formula and cap for ``auto``."""
        if not self.auto_mode or self.source_size_budget is None:
            return str(self.count)
        cap = self.source_size_budget["budget_cap"]
        return f"auto -> {self.count} (formula {self.formula_count}, budget cap {cap})"


@dataclass
class RunResultInputs:
    """Per-run outcome fed to ``_build_run_result``.

    The run-specific counterpart to :class:`MutationRunPlan`: values produced by
    the run (timings, the summary, the identity) that the plan config alone
    cannot supply.
    """

    summary: MutationSummary
    count: int  # mutations actually run this invocation (may be < plan.count)
    tester_elapsed: float
    variants: MutationVariantPlan
    #: What reproduces the Mutants: scope hashes, generator and pyslang
    #: versions, seed and requested count.
    identity: dict[str, Any] = field(default_factory=dict)
    #: The note when fewer Mutants were scored than requested.
    shortfall: str | None = None
    #: Nothing was killed, yet every mutation is provably live — the Target's
    #: tests simply never exercise this scope (SETUP-F-38).
    coverage_gap: bool = False
    #: Exact-replacement evidence reported so the verdict is auditable.
    evidence: dict[str, Any] = field(default_factory=dict)
    #: IDs of the Mutants dropped for building the baseline's C++, in drop order.
    #: The Record's detail lists them; the report never does.
    equivalent_dropped: list[str] = field(default_factory=list)
    #: IDs of the candidates whose build failed, in drop order.
    invalid_dropped: list[str] = field(default_factory=list)
    #: How many failed candidate builds were replaced by a later built Mutant.
    invalid_replaced: int = 0
    #: ``{"id", "duplicates"}`` of each candidate dropped for building the C++ of the kept
    #: Mutant ``duplicates``, in drop order.
    duplicate_dropped: list[dict[str, str]] = field(default_factory=list)
    #: Each test run's baseline duration and Mutant time limit, for the run artifacts.
    time_limits: Mapping[str, MutantTimeLimit] = field(default_factory=dict)
    #: Directory holding failed candidate specs and build logs, when any candidate failed to build.
    failed_builds_dir: Path | None = None

    def dropped_detail(self) -> dict[str, Any]:
        """The result detail's lists of dropped candidates."""
        return {
            "equivalent_dropped": self.equivalent_dropped,
            "invalid_dropped": self.invalid_dropped,
            "duplicate_dropped": self.duplicate_dropped,
        }


@dataclass(frozen=True)
class GeneratedMutants:
    """The run's candidate Mutants in pick order, with the plan that resolved the first ones.

    ``variants`` anchors the first ``plan.count`` candidates; ``with_proposals`` anchors a
    replacement against the same pristine source.
    """

    plan: MutationRunPlan
    variants: MutationVariantPlan
    identity: dict[str, Any]
    ranked: tuple[Mutant, ...]


@dataclass(frozen=True)
class MutantTimeLimit:
    """One test run's baseline duration and the time limit it gets on a Mutant."""

    baseline_s: float
    limit_s: int


@dataclass(frozen=True)
class Baseline:
    """What the pristine baseline run learned that the Mutant sweep needs."""

    time_limits: Mapping[str, MutantTimeLimit]  # each test run's baseline and Mutant limit
    #: Digests of the C++ Verilator generated for the baseline; ``None`` on a Target not
    #: simulated with Verilator, where no Mutant is compared.
    generated_cpp: Mapping[str, str] | None = None
    verilator_version: str | None = None
    #: Project path of each source name a baseline-built Mutant's run output prints.
    project_paths: ProjectSourcePaths = field(default_factory=ProjectSourcePaths)


#: Why ``_run_one_variant`` dropped a candidate instead of scoring it.
_Dropped = Literal["equivalent"]


@dataclass(frozen=True)
class _FailedBuild:
    """A candidate dropped because its build failed, with its persisted build log filename."""

    spec: MutationSpec
    log_name: str


@dataclass(frozen=True)
class _Duplicate:
    """A candidate dropped because its generated C++ equals a kept Mutant's."""

    of: str  # the kept Mutant's ID


@dataclass(frozen=True)
class _ScopeEntry:
    """One ``--scope`` entry: the user-typed text paired with its canonical path."""

    raw: str
    canonical: str


@dataclass(frozen=True)
class VariantSweep:
    """The Mutants a sweep kept and scored, numbered 1..n, and the ones it dropped."""

    specs: list[MutationSpec]
    results: list[MutationResult]
    equivalent_dropped: list[str]  # IDs of the Mutants whose build equals the baseline's
    invalid_dropped: list[str]  # IDs of the Mutants that did not build
    duplicate_dropped: list[dict[str, str]]  # each Mutant whose build equals a kept Mutant's
    elapsed: float
    inconclusive: str  # why a Mutant's outcome cannot be trusted; empty when all can
    invalid_replaced: int = 0
    failed_builds_dir: Path | None = None


# ---------------------------------------------------------------------------
# Flow implementation
# ---------------------------------------------------------------------------


class MutationFlow(BuiltinFlow[MutationRequest]):
    """Deterministic mutation testing of one Simulation Target; it runs no model."""

    request_type = MutationRequest
    argument_adapter = MutationArguments

    name: str = "mutation"
    description: str = (
        "Deterministic mutation testing: seeded Mutants from fixed Mutation "
        "Operators, each built and tested in isolation"
    )

    target_required: bool = True
    target_selection_flow: ClassVar[str | None] = "sim"
    target_metavar: str = "TARGET"
    target_help: str = flow_inputs.MUTATION_TARGET_HELP
    cli_help: ClassVar[CliHelp | None] = CliHelp(
        summary=(
            "Measure how well the testbench catches bugs. Small deliberate faults "
            "(Mutants) are generated deterministically from the Target's RTL (or the "
            "files in --scope), the Simulation Target's tests run against each one, "
            "and the report says how many were detected. No model is involved: the "
            "same RTL, --count and --seed give the same Mutants. Use it once the "
            "tests pass, to find checks the testbench is missing. Mutants are built "
            "in private staged copies; your sources are not changed."
        ),
        example="booley flow mutation --target sim_soc --count 10 --seed 0",
    )
    # The coordinating Job holds a zero-MiB ordinary claim; its builds and simulations
    # reserve their own memory (see ``memory_claims``).
    JOB_CLASS: ClassVar[str | None] = job_slots.CLASS_MEMORY
    uses_resource_history: ClassVar[bool] = False
    default_timeout: ClassVar[int] = 1800
    timeout_covers_whole_run: ClassVar[bool] = True

    def refresh_report_detail(self, result: EndpointOutcome) -> None:
        """Build the blocks of the finished campaign's report."""
        if blocks := mutation_report_blocks(result.detail):
            result.report_blocks = blocks.as_json()

    def own_build_trees(self) -> frozenset[Path] | None:
        """Every build slot the selected Target can lease; the Flow-start cleanup keeps them."""
        return self._selected_build_trees(simulation_target_slots)

    @classmethod
    def job_time_budget_s(cls, arguments: Mapping[str, Any], work_dir: Path | None) -> int:
        """The run's time budget in whole seconds.

        The budget also sizes ``--count auto``, so a caller who raises ``timeout_ms``
        must not be cut off at the default wait.
        """
        return -(-cls._call_timeout_ms(arguments, work_dir) // 1000)

    def _memory_admission_plan(
        self,
        project: Path | None,  # noqa: ARG002 — overrides EndpointState._memory_admission_plan
        requests: Sequence[JobRequest] | None,  # noqa: ARG002 — overrides EndpointState._memory_admission_plan
    ) -> MemoryAdmissionPlan:
        return measure_coordinator_claim()

    #: Set by ``_apply_campaign_defaults``: ``--scope`` was omitted.
    _scope_defaulted: bool = False
    #: What admits each build and simulation; unmanaged (no claims) outside a managed run.
    _claims: CampaignClaims = CampaignClaims()
    #: Each prepared build of this run, by build directory, as launches take it.
    _builds: dict[Path, SimulationBuildHandle]
    #: The Target handle and resolved Target of the baseline build this run prepared.
    _baseline_sources: tuple[TargetHandle, target_setup.ResolvedTarget] | None = None

    # ------------------------------------------------------------------
    # Scope / DUT helpers
    # ------------------------------------------------------------------

    def _scope_entries(self) -> list[_ScopeEntry]:
        """The scope's entries, deduplicated by canonical path at first position."""
        scope = self.args.scope
        assert scope is not None, "_apply_campaign_defaults sets the scope first"
        entries: dict[str, _ScopeEntry] = {}
        for value in scope.split(","):
            if raw := value.strip():
                canonical = target_sources.canonical_project_path(self.args.work_dir, raw)
                entries.setdefault(canonical, _ScopeEntry(raw=raw, canonical=canonical))
        return list(entries.values())

    def _resolve_campaign(self, scope: str) -> TargetCampaign | str:
        """Resolve this Target's campaign for *scope*, or say why it cannot."""
        try:
            return resolve_target_campaign(
                self.args.target, scope, **self._registered_tests(self.args.target)
            )
        except (
            UnsupportedSimTargetError,
            NoRunnableTestsError,
            TargetSectionConflictError,
        ) as exc:
            return str(exc)

    def _apply_campaign_defaults(self) -> str | None:
        """Default the mutation controls: ``--count`` 10, and a Target's own RTL as the scope.

        With no ``--scope``, the scope is the Target's own RTL.
        """
        self._scope_defaulted = self.args.scope is None
        scope = self.args.scope
        if scope is None:
            default_scope = self._default_scope()
            if isinstance(default_scope, str):
                return default_scope
            if not default_scope:
                return (
                    f"Target {self.args.target!r} has no mutable RTL "
                    "(only testbench, vendored, generated or non-Verilog inputs); "
                    "pass --scope."
                )
            scope = ",".join(default_scope)
        campaign = self._resolve_campaign(scope)
        if isinstance(campaign, str):
            return campaign
        self._target_campaign = campaign
        self.args.scope = campaign.scope_arg
        if self.args.count is None:
            self.args.count = _DEFAULT_COUNT
        return None

    def _default_scope(self) -> list[str] | str:
        """The Project's own mutable RTL in the Target's closure, in Target order.

        "Own RTL" spans the ``depend`` closure, not only the root core's
        filesets: in a layered Project the root fileset owns the harness while
        the DUT arrives through a dependency (see :meth:`_dut_files`).  Testbench,
        vendored and generated files, include headers, inputs outside the Project
        and non-Verilog inputs are not mutable.  A Target that cannot be selected
        or inspected returns its own error text instead.
        """
        try:
            catalog = TargetCatalog.build(self.args.work_dir)
            inspection = catalog.inspect(catalog.select(self.args.target, for_flow="sim"))
        except FuseSocError as exc:
            return str(exc)
        inputs = inspection.inputs
        unmutable = target_sources.files_tagged(self.args.work_dir, _UNMUTATED_FILE_TAGS)
        scope: dict[str, None] = {}  # ordered set
        for item in inputs:
            path = target_sources.canonical_project_path(self.args.work_dir, item.path)
            if (
                item.file_type.startswith(_HDL_FILE_TYPES)
                and not item.is_include
                and "tb" not in item.tags
                and path not in unmutable
                and not Path(path).is_absolute()
                and Path(path).suffix.lower() in _MUTATION_SUFFIXES
            ):
                scope[path] = None
        return list(scope)

    def _validate_scope_against_target(self, scope_entries: Sequence[_ScopeEntry]) -> str | None:
        """Fail fast when a ``--scope`` entry isn't a source file of ``--target``.

        A plausible-but-wrong scope (``rtl/foo.sv`` instead of the repo-relative
        ``src/rtl/foo.sv``) would otherwise be discovered only after Mutant
        generation. Resolving the scope against the Target's fileset up front (a
        subprocess-free ``.core`` read, <1s) turns that into an instant,
        self-correcting error with a "did you mean" hint.

        Every refusal is an ``ERROR`` (exit 2): the input is unusable, so no Mutant
        was generated and no test ran.  Inspection failures and empty source sets
        refuse before build work.
        """
        for entry in scope_entries:
            if problem := self._scope_entry_problem(entry.canonical):
                return f"--scope entry '{entry.raw}' {problem}"
        target = self.args.target
        raw_scope = [entry.raw for entry in scope_entries]
        try:
            catalog = TargetCatalog.build(self.args.work_dir)
            inspection = catalog.inspect(catalog.select(target))
            resolved = list(inspection.rtl_files)
            resolved_set = {
                target_sources.canonical_project_path(self.args.work_dir, path)
                for path in resolved
            }
            testbench_set = {
                target_sources.canonical_project_path(self.args.work_dir, item.path)
                for item in inspection.inputs
                if "tb" in item.tags
            }
        except Exception as exc:  # noqa: BLE001 — boundary diagnostic refuses before model/build
            return f"cannot inspect Target '{target}' for scope {raw_scope}: {exc}"
        if not resolved:
            return f"Target '{target}' has no RTL sources for scope {raw_scope}"
        by_base = {Path(r).name: r for r in resolved}
        for entry in scope_entries:
            problem = self._target_entry_problem(
                entry.canonical, target, resolved, resolved_set, testbench_set, by_base
            )
            if problem:
                return f"--scope entry '{entry.raw}' {problem}"
        return None

    def _target_entry_problem(
        self,
        entry: str,
        target: str,
        resolved: list[str],
        resolved_set: set[str],
        testbench_set: set[str],
        by_base: dict[str, str],
    ) -> str | None:
        """Why canonical *entry* is not a mutable source of *target*, or ``None``.

        The text completes ``--scope entry '<raw>' ...``. A file the Target lists
        but that is gone from disk is refused here too, so a dry run fails exactly
        where the real run's generator would.
        """
        suggestion = by_base.get(Path(entry).name)
        hint = f" Did you mean '{suggestion}'?" if suggestion and suggestion != entry else ""
        if not (self.args.work_dir / entry).exists():
            return f"does not exist.{hint}"
        if entry in resolved_set:
            return None
        if entry in testbench_set:
            return f"is a testbench file of Target '{target}'; testbench files are never mutated"
        return (
            f"does not match any source file resolved for config '{target}'.{hint} "
            f"Resolved sources: {', '.join(resolved)}"
        )

    def _scope_entry_problem(self, entry: str) -> str | None:
        """Why canonical *entry* cannot be mutated whatever the Target is, or ``None``.

        The text completes ``--scope entry '<raw>' ...``.
        """
        if Path(entry).is_absolute():  # canonicalization leaves only outside paths absolute
            return "is outside the Project"
        if (self.args.work_dir / entry).is_dir():
            return "is a directory; name the RTL files in it"
        if Path(entry).suffix.lower() not in _MUTATION_SUFFIXES:
            return "is not an HDL RTL mutation source"
        return None

    def _dut_files(self) -> list[str]:
        """Resolve the Target RTL closure, recorded in the plan's recipe.

        The read spans the ``depend`` closure, not just the root core's own
        filesets. In a layered repo the sim Target's root fileset owns the
        harness while the DUT arrives transitively — Ibex's
        ``ibex_top_tracing.sv`` is a dependency of the Target that
        instantiates it — so a root-only read finds no DUT at all and
        mutation fails before injection (F-27).
        """
        target = getattr(self.args, "target", "") or ""
        if not target:
            return []
        try:
            catalog = TargetCatalog.build(self.args.work_dir)
            return list(catalog.inspect(catalog.select(target)).rtl_files)
        except Exception:  # noqa: BLE001 — best-effort source-file lookup; degrades to an empty list
            return []

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    def _resolve_count(
        self, scope_files: list[str], work_dir: Path
    ) -> tuple[int, dict | None, int, bool]:
        """Resolve the mutation count (int | "auto").

        Returns ``(count, source_size_budget, formula_count, auto_mode)`` and emits the
        matching progress line.
        """
        if self.args.count == "auto":
            source_size_budget = compute_source_size_budget(scope_files, work_dir)
            formula_count = source_size_budget["formula_count"]
            timeout = (self._timeout_ms() + 999) // 1000
            budget_cap = max(3, timeout // 150)
            source_size_budget.update(timeout_seconds=timeout, budget_cap=budget_cap)
            count = min(formula_count, budget_cap)
            auto_mode = True
        else:
            count = self.args.count
            assert isinstance(count, int), "the parser and campaign defaults leave an int"
            source_size_budget = None
            formula_count = count
            budget_cap = count
            auto_mode = False

        if auto_mode:
            self.emit_progress(
                f"auto-scaled: {_plural(count, 'Mutant')} "
                f"(source-size formula {formula_count}, budget cap {budget_cap})"
            )
        else:
            self.emit_progress(f"target: {_plural(count, 'Mutant')}")
        return count, source_size_budget, formula_count, auto_mode

    def prepare_endpoint_invocation(self) -> PreparedInvocation | EndpointOutcome:
        """The campaign run, which borrows its admission so each tool run claims memory."""
        return MutationInvocation(self)

    def run_with_claims(self, claims: CampaignClaims) -> EndpointOutcome:
        """Run the campaign with *claims* admitting each build and simulation."""
        self._claims = claims
        try:
            # One append when the campaign ends, so no history write sits inside a timed run.
            with judged_commands():
                return self._run()
        except (job_slots.ClaimAbortedError, job_slots.ClaimLostError) as exc:
            outcome = _error_outcome(
                "cancelled",
                str(exc),
                report_text=(
                    "mutation campaign cancelled while a build or simulation waited for memory"
                ),
            )
            self._name_baseline_log(outcome)
            return outcome
        finally:
            self._claims = CampaignClaims()

    def _run(self) -> EndpointOutcome:
        handles = self._refuse_before_planning()
        if isinstance(handles, EndpointOutcome):
            return handles
        flow_plan, run_plan = self._plan_campaign(handles[0])
        refusal = self._finish_planning(
            flow_plan.aggregate_errors,
            lambda: self._dry_run_result(flow_plan),
            {"plan": flow_plan.as_dict()},
        )
        if refusal is not None:
            return refusal
        assert run_plan is not None, "a plan without errors carries the run"
        self.args.count = run_plan.count
        result = self._run_campaign(run_plan)
        self._add_residue_warning(result, run_plan.scope_hashes, run_plan.work_dir)
        return result

    def _refuse_request(self, handles: tuple[TargetHandle, ...]) -> EndpointOutcome | None:
        """Refuse options no Target could make usable."""
        if len(handles) != 1:
            message = "--target must select exactly one Target"
            return _error_outcome("options", message, report_text=f"mutation: {message}")
        try:
            resolve_pre_sim_build_access(self.args.work_dir)
        except BoundaryError as exc:
            return _error_outcome("config", str(exc), report_text=f"mutation: {exc}")
        scope = self.args.scope
        if scope is not None and not any(entry.strip() for entry in scope.split(",")):
            message = (
                "--scope is empty; name at least one RTL file, "
                "or omit --scope to mutate the Target's own RTL"
            )
            return _error_outcome("scope", message, report_text=f"mutation: {message}")
        count = _DEFAULT_COUNT if self.args.count is None else self.args.count
        min_detected = self.args.min_detected
        explicit_count = count if isinstance(count, int) else None
        if explicit_count is not None and explicit_count <= 0:
            message = "--count must be positive"
        elif self.args.seed < 0:
            message = "--seed must be a non-negative integer"
        elif min_detected is not None and (
            min_detected < 0 or (explicit_count is not None and min_detected > explicit_count)
        ):
            message = "--min-detected must be between 0 and --count"
        else:
            return None
        return _error_outcome("options", message, report_text=message)

    def _plan_campaign(self, handle: TargetHandle) -> tuple[FlowPlan, MutationRunPlan | None]:
        """Plan the campaign; the run configuration is ``None`` when planning failed."""
        run_plan = self._resolve_run_plan()
        if isinstance(run_plan, str):
            failed = FlowPlan(
                "mutation",
                "mutation",
                (),
                aggregate_errors=(run_plan.removeprefix("mutation: "),),
                planning_disclosures=_PLANNING_DISCLOSURES,
            )
            return failed, None
        unit = self._work_unit(handle, run_plan)
        plan = FlowPlan(
            "mutation", "mutation", (unit,), planning_disclosures=_PLANNING_DISCLOSURES
        )
        return plan, run_plan

    def _work_unit(self, handle: TargetHandle, plan: MutationRunPlan) -> WorkUnitPlan:
        """The whole campaign as one unit of work, under the run's one timeout."""
        return WorkUnitPlan(
            unit_id=stable_unit_id("mutation", handle.selector, tuple(plan.scope_files)),
            role="ordinary",
            revision=None,
            selector=handle.selector,
            target_identity=handle.identity,
            test_or_module_scope=tuple(
                unit.display_name for unit in self._target_campaign.execution_units()
            ),
            eda_tool=self.target_eda_tool(plan.target, plan.work_dir),
            timeout_ms=self._timeout_ms(),
            sources=tuple(normalize_plan_path(path, plan.work_dir) for path in plan.scope_files),
            recipe={
                "count": plan.count,
                "auto_mode": plan.auto_mode,
                "formula_count": plan.formula_count,
                "min_detected": plan.min_detected,
                "explicit_min_detected": plan.explicit_min_detected,
                "seed": plan.seed,
                "tb_top": plan.tb_top,
                "rtl_closure": self._dut_files(),
                "source_size_budget": plan.source_size_budget,
            },
        )

    def _resolve_run_plan(self) -> MutationRunPlan | str:
        """The run configuration, or the first reason the campaign cannot be planned."""
        if problem := self._apply_campaign_defaults():
            return problem
        work_dir = self.args.work_dir
        target = self.args.target
        scope_entries = self._scope_entries()
        if problem := self._validate_run_inputs(target, work_dir, scope_entries):
            return problem
        scope_files = [entry.canonical for entry in scope_entries]
        try:
            tb_top = tb_top_for_target(target, work_dir)
        except (OSError, FuseSocError) as exc:
            return f"could not derive Target toplevel: {exc}"
        if not tb_top:
            return "selected Target does not declare a toplevel"
        count, source_size_budget, formula_count, auto_mode = self._resolve_count(
            scope_files, work_dir
        )
        min_detected = self.args.min_detected
        explicit_min_detected = min_detected is not None
        if min_detected is None:
            min_detected = default_min_detected(count)
        if min_detected > count:
            return "--min-detected must be between 0 and --count"
        return MutationRunPlan(
            scope_files=scope_files,
            scope_hashes=workspace.compute_scope_hashes(scope_files, work_dir),
            work_dir=work_dir,
            target=target,
            tb_top=tb_top,
            report_dir=self.args.report_dir,
            min_detected=min_detected,
            count=count,
            auto_mode=auto_mode,
            formula_count=formula_count,
            source_size_budget=source_size_budget,
            seed=self.args.seed,
            explicit_min_detected=explicit_min_detected,
            scope_defaulted=self._scope_defaulted,
        )

    def _validate_run_inputs(
        self, target: str, work_dir: Path, scope_entries: Sequence[_ScopeEntry]
    ) -> str | None:
        if problem := self._validate_scope_against_target(scope_entries):
            return problem
        try:
            self._validate_target_runner(target, work_dir)
            self.cocotb_target(target, work_dir)
            self._target_test_suite(target)
        except UnsupportedSimTargetError as exc:
            return str(exc)
        return None

    # ------------------------------------------------------------------
    # Campaign
    # ------------------------------------------------------------------

    def _run_campaign(self, plan: MutationRunPlan) -> EndpointOutcome:
        """Run the campaign, keeping the staged logs of a run that does not publish."""
        staging = self._campaign_staging(plan)
        try:
            outcome = self._campaign_outcome(plan)
        finally:
            self._keep_unpublished_logs(staging)
        self._name_baseline_log(outcome)
        return outcome

    def _name_baseline_log(self, outcome: EndpointOutcome) -> None:
        """Point *outcome* at the baseline log, which only an unpublished campaign leaves here."""
        _artifacts.merge_artifacts(
            outcome.detail,
            _artifacts.artifacts_block(
                self.args.work_dir, baseline_log=workspace.baseline_log_path()
            ),
        )

    def _campaign_staging(self, plan: MutationRunPlan) -> Path | None:
        """The folder a report-directory run publishes its campaign from, else ``None``."""
        invocation_dir = self.reserve_invocation_dir() if plan.report_dir else None
        return None if invocation_dir is None else invocation_dir / ".campaign.tmp"

    def _keep_unpublished_logs(self, staging: Path | None) -> None:
        """Move an unpublished campaign's logs to the runtime workspace.

        A failed move is logged and leaves the staging folder, the only complete copy.
        """
        if staging is None or not staging.exists():
            return
        try:
            if (staging / "baseline.log").is_file():
                make_directories(workspace.baseline_log_path().parent)
                shutil.move(staging / "baseline.log", workspace.baseline_log_path())
            if (staging / "mutant-logs").is_dir():
                self._reset_mutant_logs()
                # Merge: a folder the reset could not remove must not nest this one.
                shutil.copytree(
                    staging / "mutant-logs", workspace.mutant_logs_dir(), dirs_exist_ok=True
                )
        except OSError as exc:
            logger.warning(
                "failed to move unpublished campaign logs from %s to %s: %s; keeping them in %s",
                staging,
                workspace.workspace_dir(),
                exc,
                staging,
            )
            return
        shutil.rmtree(staging, ignore_errors=True)

    def _campaign_outcome(self, plan: MutationRunPlan) -> EndpointOutcome:
        """Generate the Mutants, build and run the baseline, then sweep every Mutant."""
        # An earlier run's baseline log must not pass for this run's.
        with contextlib.suppress(OSError):
            workspace.baseline_log_path().unlink(missing_ok=True)
        # A smaller --count than the last run must not leave its extra builds behind.
        shutil.rmtree(workspace.builds_dir(), ignore_errors=True)
        self._builds = {}
        shutil.rmtree(workspace.variants_dir(), ignore_errors=True)
        shutil.rmtree(workspace.failed_builds_dir(), ignore_errors=True)
        generated = self._generate(plan)
        if isinstance(generated, EndpointOutcome):
            return generated
        plan = generated.plan
        baseline = self._run_pristine_baseline(plan)
        if isinstance(baseline, EndpointOutcome):
            return baseline
        sweep = self._run_variant_sweep(plan, generated, baseline)
        if not sweep.specs:
            return self._no_scorable_mutants(plan, sweep)
        count = len(sweep.specs)
        if not plan.explicit_min_detected:
            # Fewer Mutants than requested lower the default threshold with the count.
            plan = replace(plan, min_detected=default_min_detected(count))
        summary = MutationSummary(specs=sweep.specs, results=sweep.results)
        variants = generated.variants.with_proposals(sweep.specs)
        identity = dict(generated.identity)
        if baseline.verilator_version is not None:
            identity["verilator_version"] = baseline.verilator_version
        inputs = RunResultInputs(
            summary=summary,
            count=count,
            tester_elapsed=sweep.elapsed,
            variants=variants,
            identity=identity,
            shortfall=_shortfall_message(count, plan.count),
            coverage_gap=self._is_variant_coverage_gap(summary, plan.min_detected),
            evidence=self._variant_evidence(variants),
            equivalent_dropped=sweep.equivalent_dropped,
            invalid_dropped=sweep.invalid_dropped,
            invalid_replaced=sweep.invalid_replaced,
            duplicate_dropped=sweep.duplicate_dropped,
            time_limits=baseline.time_limits,
            failed_builds_dir=sweep.failed_builds_dir,
        )
        if sweep.inconclusive:
            return self._variant_infra_error(plan, inputs, sweep.inconclusive)
        self.emit_progress(
            f"done: {summary.detected_count}/"
            f"{summary.detected_count + summary.not_detected_count} detected"
        )
        return self._build_run_result(plan, inputs)

    def _inspect_target(self) -> TargetInspection | None:
        """The Target's declared inputs and parameters, or ``None`` when it cannot be read."""
        try:
            catalog = TargetCatalog.build(self.args.work_dir)
            return catalog.inspect(catalog.select(self.args.target))
        except FuseSocError:
            return None

    def _generator_inputs(self) -> tuple[dict[str, str], list[str], TargetDesign | None]:
        """The ``defines``, ``include_dirs`` and :class:`TargetDesign` the Target's build gives its sources.

        Include directories are those of the Project's non-testbench include
        headers, as :attr:`ResolvedTarget.rtl_include_dirs` takes them, then the
        testbench's.  The design is every HDL source of the Target in Target order
        (the testbench's too: the build compiles them, and an SV testbench is the top)
        with its top modules and ``vlogparam`` overrides; ``None`` when the Target
        cannot be inspected.
        """
        inspection = self._inspect_target()
        if inspection is None:
            return {}, [], None
        defines: dict[str, str] = {}
        for name, spec in inspection.parameters.items():
            if not isinstance(spec, Mapping) or spec.get("paramtype") != "vlogdefine":
                continue
            default = spec.get("default")
            if default is True:
                defines[name] = ""
            elif default not in (False, None, ""):
                defines[name] = str(default)
        include_dirs: dict[str, None] = {}  # ordered set
        for testbench in (False, True):  # a scope file finds its own headers first
            include_dirs.update(dict.fromkeys(self._include_dirs(inspection, testbench=testbench)))
        design = self._target_design(inspection, self._include_dirs(inspection, testbench=None))
        return defines, list(include_dirs), design

    def _include_dirs(self, inspection: TargetInspection, *, testbench: bool | None) -> list[str]:
        """The Project include directories of ``inspection``'s headers in Target order.

        ``testbench`` keeps only the testbench's headers (``True``), only the others
        (``False``), or all (``None``).
        """
        directories: list[str] = []
        for item in inspection.inputs:
            if not item.is_include or testbench not in (None, "tb" in item.tags):
                continue
            path = target_sources.canonical_project_path(self.args.work_dir, item.path)
            if not Path(path).is_absolute():
                directories.append(PurePosixPath(path).parent.as_posix())
        return directories

    def _target_design(
        self, inspection: TargetInspection, include_dirs: Sequence[str]
    ) -> TargetDesign:
        """The top modules, HDL sources, parameter overrides and macros of ``inspection``.

        ``include_dirs`` are the build's, in Target order.
        """
        files: dict[str, None] = {}  # ordered set
        for item in inspection.inputs:
            if item.file_type.startswith(_HDL_FILE_TYPES) and not item.is_include:
                files[target_sources.canonical_project_path(self.args.work_dir, item.path)] = None
        parameters = {
            name: sv_byte_string_literal(value.value) if value.is_string else value.value
            for name, value in vlogparam_specs(inspection.parameters).items()
        }
        default_timescale, timescale_override, timescale_error = _target_timescales(
            inspection, self.args.work_dir
        )
        return TargetDesign(
            tuple(inspection.toplevel.split()),
            tuple(files),
            parameters,
            tuple(dict.fromkeys(include_dirs)),
            _SIMULATOR_DEFINES.get(str(inspection.eda_tool).lower(), {}),
            default_timescale=default_timescale,
            timescale_override=timescale_override,
            timescale_error=timescale_error,
        )

    def _generate(self, plan: MutationRunPlan) -> GeneratedMutants | EndpointOutcome:
        """Select the run's Mutants with the deterministic generator and resolve their variants."""
        defines, include_dirs, design = self._generator_inputs()
        try:
            identity = {
                "scope_hashes": plan.scope_hashes,
                "generator_version": GENERATOR_VERSION,
                "pyslang_version": parser_version(),
                "seed": plan.seed,
                "count": plan.count,
            }
            selection = generate_mutants(
                plan.work_dir,
                plan.scope_files,
                plan.count,
                plan.seed,
                defines=defines,
                include_dirs=include_dirs,
                design=design,
            )
            identity.update(self._elaboration_identity(design, selection.fallback))
            if not selection.mutants:
                outcome = self._generation_failure(
                    plan,
                    "generation",
                    "no Mutation Operator site in the scope files",
                    _no_site_hint(plan),
                )
                outcome.detail["metrics"] = mutation_metrics_detail(plan.target, 0, ())
                return outcome
            specs = [
                _spec_of(index, mutant) for index, mutant in enumerate(selection.mutants, start=1)
            ]
            variants = MutationVariantPlan.resolve(specs, plan.work_dir, plan.scope_files)
        except SourceParseError as exc:
            files = ", ".join(name for name, _ in exc.failures)
            hint = _parse_failure_hint(len(exc.failures), files, defines, include_dirs)
            return self._generation_failure(
                plan, "parse", str(exc), hint, verdict=f"cannot parse {files}"
            )
        except (MutantGeneratorError, BoundaryError, MutationVariantError) as exc:
            return self._generation_failure(plan, "generation", str(exc), None)
        return GeneratedMutants(plan, variants, identity, selection.ranked)

    def _elaboration_identity(
        self, design: TargetDesign | None, fallback: str | None
    ) -> dict[str, str]:
        """The identity keys for how the Mutants' facts were elaborated; progress on a fallback."""
        reason = "the Target cannot be inspected" if design is None else fallback
        if reason is None:
            return {"elaboration": "target"}
        self.emit_progress(f"Mutant generation: per-file elaboration ({reason})")
        return {"elaboration": "per-file", "elaboration_fallback": reason}

    @staticmethod
    def _generation_failure(
        plan: MutationRunPlan,
        phase: str,
        reason: str,
        hint: str | None,
        *,
        verdict: str | None = None,
    ) -> EndpointOutcome:
        """The ``ERROR`` for Mutants that cannot be generated: *reason*, then the fitting *hint*.

        *phase* is ``parse`` when the scope sources do not parse, else ``generation``.  The
        ``RESULT:`` line carries *verdict* when given (a one-line summary of a multi-line
        *reason*), else *reason*.
        """
        shown = reason if hint is None else f"{reason}\n{hint}"
        return _error_outcome(
            phase,
            verdict or reason,
            report_text=f"mutation: cannot generate Mutants: {shown}",
            detail=_failure_detail(
                phase="mutant_generation", reason=shown, specs=[], work_dir=plan.work_dir
            ),
        )

    def _run_pristine_baseline(self, plan: MutationRunPlan) -> Baseline | EndpointOutcome:
        """Build and run the byte-identical project before any Mutant is applied.

        Returns each test's Mutant time limit, scaled from its baseline duration, and, on a
        Verilator Target, the C++ Verilator generated and its version.
        """
        if (run_cwd_error := self._baseline_run_cwd_error(plan)) is not None:
            return run_cwd_error
        build_path = workspace.baseline_build_dir()
        self._baseline_sources = None
        elab, oom_kill = self._run_elab(plan.target, plan.work_dir, build_path)
        if not elab.passed:
            return self._baseline_build_error(plan, elab, oom_kill)

        cpp, version = self._baseline_verilator_build(plan.work_dir, build_path)
        runs = self._run_target_test_suite(plan.target, plan.work_dir, build_path)
        output = self._suite_output(runs)
        staging = self._campaign_staging(plan)
        persist_run_log(
            workspace.baseline_log_path() if staging is None else staging / "baseline.log",
            output,
            root=self.args.work_dir,
            max_bytes=_MUTANT_LOG_MAX_BYTES,
        )
        paths = self._baseline_project_paths()
        output = paths.project_text(output)
        verdicts = [self._classify_mutation_run(run, timeout_is_inconclusive=True) for run in runs]
        inconclusive = next((v.inconclusive_reason for v in verdicts if v.inconclusive_reason), "")
        if inconclusive:
            return _error_outcome(
                "baseline",
                "; ".join(self._baseline_problems(runs, verdicts)),
                report_text=f"mutation baseline was inconclusive: {paths.project_text(inconclusive)}\n"
                + tail(output, 50),
            )
        if not all_campaign_results_match(
            runs, lambda run: run.process is not None and run.process.returncode == 0
        ):
            return _error_outcome(
                "baseline",
                "; ".join(self._baseline_problems(runs, verdicts)),
                report_text="mutation baseline failed on pristine source\n" + tail(output, 50),
            )
        time_limits = {
            run.test_name: MutantTimeLimit(run.duration_s, _mutant_timeout(run.duration_s))
            for run in runs
        }
        return Baseline(time_limits, cpp, version, paths)

    @staticmethod
    def _baseline_run_cwd_error(plan: MutationRunPlan) -> EndpointOutcome | None:
        """The error that ends the run when the Target's literal run directory is unusable."""
        run_cwd_problem = literal_run_cwd_problem(plan.work_dir)
        if run_cwd_problem is None:
            return None
        return _error_outcome(
            "baseline",
            run_cwd_problem,
            report_text=f"mutation baseline cannot run: {run_cwd_problem}",
            detail=_failure_detail(
                phase="baseline_run_cwd",
                reason=run_cwd_problem,
                specs=[],
                work_dir=plan.work_dir,
                log_tail="",
            ),
        )

    @staticmethod
    def _baseline_verilator_build(
        work_dir: Path, build_path: Path
    ) -> tuple[dict[str, str] | None, str | None]:
        """The baseline's generated C++ digests and Verilator version, or ``(None, None)``.

        Only a Target simulated with Verilator has either; a Target that is not leaves
        every Mutant to be simulated.
        """
        tool_marker = build_path / _EDALIZE_EDA_TOOL_MARKER
        if (
            not tool_marker.is_file()
            or tool_marker.read_text(encoding="utf-8").strip() != "verilator"
        ):
            return None, None
        generated = work_dir / (build_path / _EDALIZE_BINDIR_MARKER).read_text(encoding="utf-8")
        version = (build_path / _VERILATOR_VERSION_MARKER).read_text(encoding="utf-8")
        return generated_cpp(generated, build_path, work_dir), version

    def _variant_infra_error(
        self, plan: MutationRunPlan, inputs: RunResultInputs, reason: str
    ) -> EndpointOutcome:
        """The run has no trustworthy verdict: ``inputs`` holds only the Mutants it kept."""
        detail = _failure_detail(
            phase="variant_infrastructure",
            reason=reason,
            specs=inputs.summary.specs,
            work_dir=plan.work_dir,
            summary=inputs.summary,
            min_detected=plan.min_detected,
            requested=plan.count,
        )
        detail.update(inputs.dropped_detail())
        detail.update(plan.auto_count_fields(inputs.count))
        self._attach_campaign_artifacts(plan, inputs, detail)
        report_text = f"mutation campaign produced no trustworthy verdict: {reason}"
        if line := _build_failures_line(len(inputs.invalid_dropped), inputs.invalid_replaced):
            report_text = f"{line}\n{report_text}"
        report_text = "\n".join([report_text, *_elaboration_fallback_lines(inputs.identity)])
        artifact_lines = self._artifact_display_lines(detail)
        if artifact_lines:
            report_text += "\n\nArtifacts:\n" + "\n".join(f"  {line}" for line in artifact_lines)
        return _error_outcome(
            "sweep", reason, report_text=report_text, detail=detail, display_lines=artifact_lines
        )

    def _no_scorable_mutants(self, plan: MutationRunPlan, sweep: VariantSweep) -> EndpointOutcome:
        """Every candidate built the baseline's C++ or did not build: nothing to report."""
        reason, hint = _empty_sweep_diagnosis(plan, sweep)
        detail = _failure_detail(
            phase="mutant_selection", reason=reason, specs=[], work_dir=plan.work_dir
        )
        detail["equivalent_dropped"] = sweep.equivalent_dropped
        detail["invalid_dropped"] = sweep.invalid_dropped
        detail["metrics"] = mutation_metrics_detail(plan.target, 0, ())
        self._attach_failed_build_artifacts(plan, sweep.failed_builds_dir, detail)
        lines = [f"mutation: {reason}", hint]
        if line := _build_failures_line(len(sweep.invalid_dropped), sweep.invalid_replaced):
            lines.append(line)
        report_text = "\n".join(lines)
        artifact_lines = self._artifact_display_lines(detail)
        if artifact_lines:
            report_text += "\n\nArtifacts:\n" + "\n".join(f"  {line}" for line in artifact_lines)
        return _error_outcome(
            "selection",
            reason,
            report_text=report_text,
            detail=detail,
            display_lines=artifact_lines,
        )

    @staticmethod
    def _variant_evidence(variants: MutationVariantPlan) -> dict[str, Any]:
        return {
            "mode": "isolated_exact_replacement",
            "mutations_applied": True,
            "source_fingerprint": variants.source_fingerprint(),
            "resolved": [
                {
                    "index": mutation.index,
                    "file": mutation.file,
                    "line": mutation.line,
                    "start_byte": mutation.start,
                    "end_byte": mutation.end,
                }
                for mutation in variants.mutations
            ],
        }

    @staticmethod
    def _is_variant_coverage_gap(summary: MutationSummary, min_detected: int) -> bool:
        valid = summary.detected_count + summary.not_detected_count
        return min_detected > 0 and valid > 0 and summary.detected_count == 0

    def _run_elab(
        self,
        target: str,
        work_dir: Path,
        build_path: Path,
        mutation: tuple[MutationVariantPlan, int] | None = None,
    ) -> tuple[_Elaboration, str]:
        """Build pristine source or one replacement in a fresh *build_path*; why a kill ended it.

        The build holds a Memory Reservation sized from the Target's history.
        """

        def build() -> _Elaboration:
            shutil.rmtree(build_path, ignore_errors=True)
            make_directories(build_path)
            with self._claims.hold(
                lambda: self._build_job_request(target, work_dir), build=True, target=target
            ):
                return self._build_elab(target, work_dir, build_path, mutation)

        return self._claims.run_once(build, lambda elab: elab.process)

    @staticmethod
    def _build_job_request(target: str, work_dir: Path) -> JobRequest | None:
        """What one build runs (FuseSoC setup and ``make``); ``None`` when the Target is unknown."""
        try:
            handle = TargetCatalog.build(work_dir).select(target, for_flow="sim")
        except (FuseSocError, OSError, ValueError):
            return None
        return JobRequest("sim", handle.selector, test_runs=())

    def _baseline_project_paths(self) -> ProjectSourcePaths:
        """Project path of each build-tree source name the baseline's build prints.

        Built after the baseline's build, not before it: it reads every core of
        the Target's closure.
        """
        if self._baseline_sources is None:
            return ProjectSourcePaths()
        return ProjectSourcePaths.for_target(*self._baseline_sources)

    def _baseline_build_error(
        self, plan: MutationRunPlan, elab: _Elaboration, oom_kill: str
    ) -> EndpointOutcome:
        """The error that ends the run when the pristine source's build failed or was OOM-killed.

        The tail names each source by Project path; the raw output is kept in a log.
        """
        output = elab.output
        log = persist_run_log(
            workspace.baseline_build_log_path(),
            output,
            root=self.args.work_dir,
            max_bytes=_MUTANT_LOG_MAX_BYTES,
        )
        log_tail = tail(self._baseline_project_paths().project_text(output), 50)
        if oom_kill:
            # A killed build says nothing about the source.
            reason = f"pristine source build was {oom_kill}"
            headline = f"mutation baseline: {reason}"
        else:
            reason = "pristine source did not elaborate"
            headline = "mutation baseline did not elaborate from pristine source"
        detail = _failure_detail(
            phase="baseline_elaboration",
            reason=reason,
            specs=[],
            work_dir=plan.work_dir,
            log_tail=log_tail,
        )
        if log:
            _artifacts.merge_artifacts(detail, {"baseline_build_log": log})
        return _error_outcome(
            "elaboration", reason, report_text=f"{headline}\n{log_tail}", detail=detail
        )

    def _build_elab(
        self,
        target: str,
        work_dir: Path,
        build_path: Path,
        mutation: tuple[MutationVariantPlan, int] | None,
    ) -> _Elaboration:
        """Build *target* into *build_path* through the Simulation execution build operation."""
        try:
            catalog = TargetCatalog.build(work_dir)
            handle = catalog.select(target, for_flow="sim")
            if mutation is not None:
                validate_mutation_closure(catalog.core_closure((handle,)) or frozenset())
        except Exception as exc:  # noqa: BLE001 — a resolution failure is a failed build
            return _Elaboration(False, f"FuseSoC target resolution failed: {exc}", None)
        runs: list[SubprocessResult] = []
        label = ResourceLabel(handle.selector, "sim_build")
        execution = SimulationExecution(
            invoke=self._tool_invoker(work_dir, build_path, label, phase="build", runs=runs),
            options=SimulationOptions(build_timeout_ms=_BUILD_TIMEOUT_S * 1000),
        )
        try:
            result = execution.build(
                handle,
                build_root=build_path,
                prepare_sources=functools.partial(
                    self._prepare_build_sources, target, handle, work_dir, build_path, mutation
                ),
            )
        except _SourcePreparationError as exc:
            return _Elaboration(False, f"FuseSoC target resolution failed: {exc}", None)
        if result.handle is not None:
            self._builds[build_path] = result.handle
        build = result.build
        return _Elaboration(build.passed, build.output or build.reason, runs[-1] if runs else None)

    def _prepare_build_sources(
        self,
        target: str,
        handle: TargetHandle,
        work_dir: Path,
        build_path: Path,
        mutation: tuple[MutationVariantPlan, int] | None,
        prepared: PreparedSimulationBuild,
    ) -> None:
        """Record the build's markers, then apply the replacement to its private sources."""
        try:
            if mutation is None:
                self._baseline_sources = (handle, prepared.resolved)
            self.record_eda_tool(target, prepared.eda_tool)
            _record_build_markers(build_path, prepared, work_dir)
            if mutation is None:
                if prepared.eda_tool == "verilator":
                    # Only the baseline's version is recorded: a Mutant builds with the same tool.
                    (build_path / _VERILATOR_VERSION_MARKER).write_text(
                        verilator_version({**os.environ, **prepared.environment}), encoding="utf-8"
                    )
            else:
                self._materialize_mutant(mutation, work_dir, prepared)
        except Exception as exc:
            raise _SourcePreparationError(str(exc)) from exc

    @staticmethod
    def _materialize_mutant(
        mutation: tuple[MutationVariantPlan, int],
        work_dir: Path,
        prepared: PreparedSimulationBuild,
    ) -> None:
        """Apply one replacement to the private copies of the sources *prepared* names."""
        materialize_build_mutation(mutation[0], mutation[1], work_dir, prepared.resolved)

    def cocotb_target(self, target: str, work_dir: Path) -> CocotbSimTarget | None:
        """Resolve *target*'s cocotb identity, or ``None`` for a classic Target.

        Cocotb-ness lives in the Target's ``.core`` flow options, so this is a
        subprocess-free YAML read — cheap enough to run before any build, which
        is exactly where the mutation loop needs it (a Cocotb Target must never
        reach the ``V<top>`` run-half).

        Raises :class:`UnsupportedSimTargetError` for a Cocotb Target the mutation
        loop cannot drive, so the caller fails fast with the reason named
        rather than producing a meaningless score.
        """
        try:
            handle = TargetCatalog.build(work_dir).select(target, for_flow="sim")
        except FuseSocError as exc:
            raise UnsupportedSimTargetError(
                f"mutation: cannot select Simulation Target {target!r}: {exc}"
            ) from exc
        module = handle.cocotb_module
        if not module:
            return None
        eda_tool = self.target_eda_tool(target, work_dir)
        if eda_tool not in ("icarus", "verilator"):
            raise UnsupportedSimTargetError(
                f"mutation: Target {target!r} is a Cocotb Target "
                f"(cocotb_module={module!r}) that resolves to {eda_tool!r}. "
                "The cocotb run-half supports icarus and verilator only — "
                "point --target at an icarus or verilator Target."
            )
        return CocotbSimTarget(module=module, eda_tool=eda_tool)

    def target_eda_tool(self, target: str, work_dir: Path, build_path: Path | None = None) -> str:
        """Return the run-half family for *target*, preferring resolved build metadata."""
        declared = self._declared_sim_tool(target, work_dir)
        marker = build_path / _EDALIZE_EDA_TOOL_MARKER if build_path is not None else None
        if marker is not None and marker.exists():
            configured = self._supported_sim_tool(
                marker.read_text(encoding="utf-8").strip(), target
            )
            if configured != declared:
                raise UnsupportedSimTargetError(
                    f"mutation: Target {target!r} declared {declared!r} but cached "
                    f"build metadata names {configured!r}"
                )
            return configured
        return declared

    def _declared_sim_tool(self, target: str, work_dir: Path) -> str:
        """Return the selected Target's supported declared simulator."""
        try:
            declared = TargetCatalog.build(work_dir).select(target, for_flow="sim").eda_tool
        except FuseSocError as exc:
            raise UnsupportedSimTargetError(
                f"mutation: cannot select Simulation Target {target!r}: {exc}"
            ) from exc
        return self._supported_sim_tool(declared, target)

    @classmethod
    def _matching_sim_tool(cls, declared: str | None, configured: str | None, target: str) -> str:
        """Authenticate configured simulator metadata against the Target declaration."""
        try:
            family = matching_eda_tool(declared, configured, target=target)
        except ValueError as exc:
            raise UnsupportedSimTargetError(f"mutation: {exc}") from exc
        return cls._supported_sim_tool(family, target)

    @staticmethod
    def _supported_sim_tool(eda_tool: str | None, target: str) -> str:
        """Normalize one mutation-capable simulator without choosing a default."""
        try:
            family = normalize_eda_tool(eda_tool)
        except ValueError as exc:
            raise UnsupportedSimTargetError(
                f"mutation: Target {target!r} has unsupported simulator metadata {eda_tool!r}"
            ) from exc
        if family not in {"icarus", "verilator"}:
            raise UnsupportedSimTargetError(
                f"mutation: Target {target!r} resolves to {family!r}; "
                "the mutation run-many loop supports icarus and verilator only"
            )
        return family

    def _validate_target_runner(self, target: str, work_dir: Path) -> None:
        """Reject Target toolchains whose prebuilt image this loop cannot drive."""
        eda_tool = self.target_eda_tool(target, work_dir)
        if eda_tool not in ("icarus", "verilator"):
            raise UnsupportedSimTargetError(
                f"mutation: Target {target!r} resolves to {eda_tool!r}. "
                "The mutation run-many loop supports Icarus and Verilator only — "
                "point --target at an icarus or verilator Target."
            )

    def _target_identity(self, target: str) -> str:
        """The identity (``vlnv#name``) of *target* in the checkout this run mutates."""
        try:
            return TargetCatalog.build(self.args.work_dir).select(target, for_flow="sim").identity
        except FuseSocError as exc:
            raise UnsupportedSimTargetError(f"mutation: {exc}") from exc

    def _registered_tests(self, target: str) -> dict[str, Any]:
        """*target*'s identity plus the Test registry and skips of the mutated checkout.

        Read from that checkout's ``tests.toml``, the same file the launch of
        each Test Run reads, so the suite and its arguments cannot disagree.
        """
        work_dir = self.args.work_dir
        return {
            "identity": self._target_identity(target),
            "test_names": load_test_configuration_field(work_dir, "tests"),
            "test_skips": load_test_configuration_field(work_dir, "skip"),
        }

    def _target_test_suite(self, target: str) -> TargetTestSuite:
        """Return every runnable test declared for *target*."""
        try:
            return require_runnable_target_test_suite(target, **self._registered_tests(target))
        except (NoRunnableTestsError, TargetSectionConflictError) as exc:
            raise UnsupportedSimTargetError(f"mutation: {exc}") from exc

    def _default_test_plan(
        self, target: str, work_dir: Path, adapter: str
    ) -> tuple[TargetTestPlan, Mapping[str, Any]]:
        """The Test Run plan of *target* and the parameters its ``.core`` declares.

        Built the way the Simulation Flow builds it, against the resolved
        Target, so a Test Variant argument that overrides a Target plusarg is
        refused here too.
        """
        try:
            catalog = TargetCatalog.build(work_dir)
            handle = catalog.select(target, for_flow="sim")
            inspection = catalog.inspect(handle)
            parameters = inspection.parameters
            return target_test_plan(
                handle, adapter, parameters, eda_tool=inspection.eda_tool
            ), parameters
        except (FuseSocError, ValueError) as exc:
            raise UnsupportedSimTargetError(f"mutation: {exc}") from exc

    def _cocotb_suite_batches(
        self, target: str, work_dir: Path, campaign: TargetCampaign
    ) -> tuple[tuple[str, ...], ...]:
        """The Cocotb processes that run *campaign*'s suite, as the Simulation Flow batches it.

        Default Test Variants that differ in environment never share a
        process, so such a suite takes several.
        """
        tests = tuple(test for test in campaign.suite.tests if test is not None)
        plan, _parameters = self._default_test_plan(target, work_dir, "cocotb")
        batches = batch_test_runs(plan.default_runs_for(tests), one_process_per_run=False)
        return tuple(tuple(run.test for run in batch if run.test is not None) for batch in batches)

    def _classic_eda_tool(self, target: str, work_dir: Path, build_path: Path) -> str:
        """The simulator of a classic (non-Cocotb) Target the mutation loop can drive."""
        eda_tool = self.target_eda_tool(target, work_dir, build_path)
        if eda_tool not in {"icarus", "verilator"}:
            raise UnsupportedSimTargetError(
                f"mutation: cached Target {target!r} resolves to unsupported "
                f"EDA toolchain {eda_tool!r}"
            )
        return eda_tool

    def _launch_unit(
        self,
        target: str,
        work_dir: Path,
        build_path: Path,
        unit: CampaignUnit,
        label: ResourceLabel,
        *,
        timeout: int,
        batched: bool,
    ) -> MutationTestRun:
        """Launch one campaign unit on the image built in *build_path*.

        *timeout* is the simulator's own limit; the hard kill comes
        ``_MUTANT_HARD_KILL_MARGIN_S`` later.
        """
        adapter = "cocotb" if batched else self._classic_eda_tool(target, work_dir, build_path)
        plan, _parameters = self._default_test_plan(target, work_dir, adapter)
        execution = SimulationExecution(
            invoke=self._tool_invoker(work_dir, build_path, label, phase="run"),
            options=SimulationOptions(timeout_ms=timeout * 1000),
        )
        try:
            runs = plan.default_runs_for(_unit_names(unit, batched))
            launch = execution.launch(self._builds[build_path], runs)
        except (SimulationBuildPreparationError, ValueError) as exc:
            # A Test Variant the Target cannot apply: nothing may launch.
            raise UnsupportedSimTargetError(f"mutation: {exc}") from exc
        return _unit_run(unit.display_name, launch, batched)

    @staticmethod
    def _tool_invoker(
        work_dir: Path,
        build_path: Path,
        label: ResourceLabel,
        *,
        phase: Literal["build", "run"],
        runs: list[SubprocessResult] | None = None,
    ) -> ProcessInvoker:
        """Start a build or launch as a measured Mutation tool run.

        A launch is hard-killed ``_MUTANT_HARD_KILL_MARGIN_S`` past its own limit, and a
        timeout is its result. A build's timeout is raised: it ends the campaign. Each
        settled run is appended to *runs*.
        """
        launch = phase == "run"
        environment = dict(os.environ)
        if not launch:
            # The FuseSoC setup reads this checkout's inputs, not the ambient checkout's (ADR 0082).
            with contextlib.suppress(OSError, RuntimeError, ValueError):
                environment["BOOLEY_DIR"] = str(BooleyPaths.for_checkout(work_dir).checkout_dir)

        def invoke(
            command: list[str], *, timeout: int, cwd: Path | None = None
        ) -> SubprocessResult:
            try:
                run = run_tool(
                    command,
                    label=label,
                    phase_label=not launch,
                    cwd=work_dir if cwd is None else cwd,
                    env=relocate_python_artifacts(
                        environment,
                        python_artifact_root(environment, build_path / "python-artifacts"),
                        pytest_scope=f"mutation-{phase}:{build_path.resolve()}",
                    ),
                    timeout=timeout + (_MUTANT_HARD_KILL_MARGIN_S if launch else 0),
                    timed_out=has_simulation_timeout if launch else None,
                )
            except subprocess.TimeoutExpired as exc:
                if not launch:
                    raise
                return SubprocessResult(stdout=_timeout_output(exc), timed_out=True)
            oom_kill = oom_kill_of(run)
            result = SubprocessResult(
                returncode=run.returncode,
                stdout=run.stdout or "",
                stderr=run.stderr or "",
                oom_killed=oom_kill is not None,
                host_oom_kill=oom_kill == "host",
                oom_context=oom_context_of(run),
            )
            if runs is not None:
                runs.append(result)
            return result

        return invoke

    def _run_target_test_suite(
        self,
        target: str,
        work_dir: Path,
        build_path: Path,
        *,
        timeouts: Mapping[str, int] | None = None,
        stop_on_detection: bool = False,
    ) -> list[MutationTestRun]:
        """Run one built source variant against the Target's complete test suite.

        ``timeouts`` maps a test's display name to its wall-clock limit in
        seconds; the baseline passes none and gets the cap for every test.
        When ``stop_on_detection`` is true, remaining units are recorded as
        ``not_run`` once an earlier unit conclusively detects the Mutant.
        """
        campaign = self._target_campaign
        batched = self.cocotb_target(target, work_dir) is not None
        batches = self._cocotb_suite_batches(target, work_dir, campaign) if batched else None

        def _launch(unit: CampaignUnit, label: ResourceLabel) -> MutationTestRun:
            try:
                return self._launch_unit(
                    target,
                    work_dir,
                    build_path,
                    unit,
                    label,
                    timeout=(timeouts or {}).get(unit.display_name, _MUTANT_TIMEOUT_CAP_S),
                    batched=batched,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return MutationTestRun(
                    test_name=unit.display_name, error=str(exc), requires_cocotb_results=batched
                )

        def _run_unit(unit: CampaignUnit) -> MutationTestRun:
            request = self._unit_job_request(target, work_dir, build_path, unit, batched)
            return self._run_claimed_unit(target, unit, request, _launch)

        if stop_on_detection:
            return _run_until_detected(
                campaign.execution_units(batched=batched, batches=batches),
                _run_unit,
                batched=batched,
            )
        return list(campaign.execute(_run_unit, batched=batched, batches=batches).values)

    def _run_claimed_unit(
        self,
        target: str,
        unit: CampaignUnit,
        request: JobRequest | None,
        launch: Callable[[CampaignUnit, ResourceLabel], MutationTestRun],
    ) -> MutationTestRun:
        """Run one campaign unit on its own claim; a kill ends it, naming the kill."""

        def attempt() -> MutationTestRun:
            # The wait for memory comes first, so it never counts in a duration or time limit.
            with self._claims.hold(lambda: request, build=False, target=target, tests=unit.tests):
                started = _monotonic()
                run = launch(unit, _sim_run_label(target, request))
                run.duration_s = _monotonic() - started
                return run

        run, oom_kill = self._claims.run_once(attempt, lambda run: run.process)
        return replace(run, oom_kill=oom_kill)

    def _unit_job_request(
        self, target: str, work_dir: Path, build_path: Path, unit: CampaignUnit, batched: bool
    ) -> JobRequest | None:
        """What one campaign unit simulates, to size its claim; ``None`` when unknown."""
        try:
            adapter = "cocotb" if batched else self._classic_eda_tool(target, work_dir, build_path)
            plan, _parameters = self._default_test_plan(target, work_dir, adapter)
            return sim_job_request(plan, plan.default_runs_for(_unit_names(unit, batched)))
        except (UnsupportedSimTargetError, OSError, ValueError):
            return None

    @staticmethod
    def _suite_output(runs: list[MutationTestRun]) -> str:
        """Render per-test output without losing which test produced it."""
        return "\n".join(f"===== {run.test_name} =====\n{run.output or run.error}" for run in runs)

    @staticmethod
    def _classify_mutation_run(
        run: MutationTestRun, *, timeout_is_inconclusive: bool
    ) -> VariantSuiteVerdict:
        early = MutationFlow._preclassify_mutation_run(
            run, timeout_is_inconclusive=timeout_is_inconclusive
        )
        if early is not None:
            return early
        assert run.process is not None
        parsed = run.cocotb_results
        if parsed is not None:
            return MutationFlow._classify_cocotb_run(run.test_name, run.process.returncode, parsed)
        if run.requires_cocotb_results:
            return VariantSuiteVerdict(
                inconclusive_reason=f"{run.test_name}: cocotb result line is missing or malformed"
            )
        return VariantSuiteVerdict(
            detected=run.process.returncode != 0,
            first_killing_test=run.test_name if run.process.returncode != 0 else "",
        )

    @staticmethod
    def _timed_out_test_name(run: MutationTestRun) -> str:
        """Name the cocotb test running at the timeout, else the campaign unit."""
        parsed = run.cocotb_results if run.requires_cocotb_results else None
        return next(
            (
                test.name
                for test in (parsed.tests if parsed is not None else ())
                if test.status == VERDICT_FAIL and test.failure_text == TIMEOUT_ACTIVE_DETAIL
            ),
            run.test_name,
        )

    @staticmethod
    def _preclassify_mutation_run(
        run: MutationTestRun, *, timeout_is_inconclusive: bool
    ) -> VariantSuiteVerdict | None:
        prefix = f"{run.test_name}: "
        if run.not_run and not timeout_is_inconclusive:
            return VariantSuiteVerdict()
        if run.error:
            return VariantSuiteVerdict(inconclusive_reason=prefix + run.error)
        if run.timed_out or has_simulation_timeout(run.output):
            return (
                VariantSuiteVerdict(inconclusive_reason=prefix + "simulation timed out")
                if timeout_is_inconclusive
                else VariantSuiteVerdict(
                    detected=True,
                    first_killing_test=MutationFlow._timed_out_test_name(run),
                    timed_out=True,
                )
            )
        if run.process is None:
            return VariantSuiteVerdict(
                inconclusive_reason=prefix + "runner produced no process result"
            )
        killed = run.oom_kill or (f"killed by signal {run.killed_by}" if run.killed_by else "")
        if reason := killed or _infra_failure_reason(run.process):
            return VariantSuiteVerdict(inconclusive_reason=prefix + reason)
        return None

    @staticmethod
    def _classify_cocotb_run(
        test_name: str, returncode: int, parsed: CocotbResults
    ) -> VariantSuiteVerdict:
        prefix = f"{test_name}: "
        if parsed.state != STATE_OK:
            return VariantSuiteVerdict(
                inconclusive_reason=prefix + f"cocotb result state is {parsed.state}"
            )
        unresolved = [
            test.name for test in parsed.tests if test.status not in (VERDICT_PASS, VERDICT_FAIL)
        ]
        if unresolved:
            return VariantSuiteVerdict(
                inconclusive_reason=prefix + f"no verdict for {', '.join(unresolved)}"
            )
        failed = next((test.name for test in parsed.tests if test.status == VERDICT_FAIL), "")
        if failed:
            return VariantSuiteVerdict(detected=True, first_killing_test=failed)
        if returncode != 0:
            return VariantSuiteVerdict(
                inconclusive_reason=prefix + "runner exited non-zero without a failing test"
            )
        return VariantSuiteVerdict()

    @staticmethod
    def _classify_variant_suite(runs: list[MutationTestRun]) -> VariantSuiteVerdict:
        """Classify one mutant once so status and first-kill evidence cannot drift."""
        verdicts = [
            MutationFlow._classify_mutation_run(run, timeout_is_inconclusive=False) for run in runs
        ]
        reasons = [
            verdict.inconclusive_reason for verdict in verdicts if verdict.inconclusive_reason
        ]
        if reasons:
            return VariantSuiteVerdict(inconclusive_reason="; ".join(reasons))
        detected = [
            (verdict, run) for verdict, run in zip(verdicts, runs, strict=True) if verdict.detected
        ]
        if not detected:
            return VariantSuiteVerdict()
        # Among the units that ran, a test that failed outright outranks one that merely timed out.
        verdict, run = min(detected, key=lambda pair: pair[0].timed_out)
        return replace(verdict, detecting_run=run)

    @staticmethod
    def _baseline_problems(
        runs: list[MutationTestRun], verdicts: list[VariantSuiteVerdict]
    ) -> list[str]:
        """Each failing or inconclusive baseline test, in run order, for the ``RESULT:`` line.

        *verdicts* holds each run's classification.  A cocotb run is a batch of tests, so its
        failing tests come from the parsed results line; any other run is one test.
        """
        problems: list[str] = []
        for run, verdict in zip(runs, verdicts, strict=True):
            if inconclusive := verdict.inconclusive_reason:
                why = " ".join(inconclusive.removeprefix(f"{run.test_name}: ").split())
                problems.append(f"test '{run.test_name}' inconclusive: {why}")
            elif run.process is not None and run.process.returncode != 0:
                parsed = run.cocotb_results
                failed = [
                    test.name
                    for test in (parsed.tests if parsed is not None else ())
                    if test.status == VERDICT_FAIL
                ] or [run.test_name]
                problems.extend(f"test '{name}' failed on pristine source" for name in failed)
        return problems

    def _persist_mutant_log(self, plan: MutationRunPlan, index: int, output: str) -> str:
        """Write one Mutant's simulator output; return the log path the report cites.

        A report-directory run writes into the campaign staging folder and cites where
        publication puts the log.
        """
        name = f"mutant_{index}.log"
        staging = self._campaign_staging(plan)
        folder = workspace.mutant_logs_dir() if staging is None else staging / "mutant-logs"
        written = persist_run_log(
            folder / name, output, root=self.args.work_dir, max_bytes=_MUTANT_LOG_MAX_BYTES
        )
        if staging is None:
            return written
        if not (folder / name).is_file():
            return ""
        published = staging.with_name("campaign") / "mutant-logs" / name
        return posix_relpath(published, plan.work_dir)

    def _reset_mutant_logs(self) -> None:
        """Drop the previous sweep's mutant logs before this one writes any.

        Without this a run with a smaller ``--count`` leaves the earlier
        run's ``mutant_7.log … mutant_25.log`` in place, physically
        indistinguishable from this run's — and the ``mutant_logs`` artifact
        key advertises the whole directory, which would make it a "present but
        wrong" pointer under a contract that says pointers are never wrong.

        Best-effort, like every other log operation here.
        """
        with contextlib.suppress(OSError):
            shutil.rmtree(workspace.mutant_logs_dir(), ignore_errors=True)

    def _failed_builds_dir(self, plan: MutationRunPlan) -> Path:
        """Directory holding failed candidate specs and compiler error logs."""
        invocation_dir = self.reserve_invocation_dir() if plan.report_dir else None
        return (
            invocation_dir / "failed-builds"
            if invocation_dir is not None
            else workspace.failed_builds_dir()
        )

    def _persist_failed_build_log(self, plan: MutationRunPlan, mutant_id: str, output: str) -> str:
        """Persist one failed candidate's compiler output and return its log filename."""
        log_name = f"{_artifacts.path_component(mutant_id)}.log"
        log_path = self._failed_builds_dir(plan) / log_name
        persist_run_log(log_path, output, root=plan.work_dir, max_bytes=_MUTANT_LOG_MAX_BYTES)
        return log_name if log_path.is_file() else ""

    def _write_failed_build_specs(
        self, plan: MutationRunPlan, failed_builds: Sequence[_FailedBuild]
    ) -> None:
        """Atomically publish the failed-candidate spec table alongside their build logs."""
        specs_path = self._failed_builds_dir(plan) / "failed-specs.md"
        try:
            atomic_write_text(
                specs_path,
                _generate_failed_specs_markdown(failed_builds),
                mode=None,
                durability=Durability.NONE,
            )
        except OSError:
            logger.debug("failed to write failed candidate specs to %s", specs_path, exc_info=True)

    def _attach_failed_build_artifacts(
        self, plan: MutationRunPlan, failed_dir: Path | None, detail: dict[str, Any]
    ) -> None:
        """Attach failed-build specs and log directory pointers when any candidate failed to build."""
        if failed_dir is None:
            return
        _artifacts.merge_artifacts(
            detail,
            _artifacts.artifacts_block(
                plan.work_dir,
                dirs={"failed_builds": failed_dir},
                failed_build_specs=failed_dir / "failed-specs.md",
            ),
        )

    def _run_variant_sweep(
        self, plan: MutationRunPlan, generated: GeneratedMutants, baseline: Baseline
    ) -> VariantSweep:
        """Build and run candidates in pick order until ``plan.count`` Mutants are kept.

        Each candidate takes the next free number and build directory.  One whose build
        equals the baseline's or a kept Mutant's, or that does not build at all, is dropped and
        its number goes to the next candidate; all drop kinds share the one pick order.
        Reaching ``plan.count`` candidates that did not build, or running out of candidates,
        leaves fewer Mutants than requested.  Equivalent and duplicate drops do not count
        toward that cap.
        """
        start = time.monotonic()
        self._reset_mutant_logs()
        specs: list[MutationSpec] = []
        results: list[MutationResult] = []
        equivalent_dropped: list[str] = []
        failed_builds: list[_FailedBuild] = []
        duplicate_dropped: list[dict[str, str]] = []
        outcomes: list[_AttemptOutcome] = []
        kept_cpp: list[tuple[Mapping[str, str], str]] = []
        inconclusive: list[str] = []
        planned = min(plan.count, len(generated.ranked))
        for mutant in generated.ranked:
            if len(specs) == plan.count or len(failed_builds) == plan.count:
                break
            spec = _spec_of(len(specs) + 1, mutant)
            self.emit_progress(f"build and test Mutant {spec.index}/{planned}")
            result = self._run_one_variant(
                plan, spec, generated.variants.with_proposals([spec]), baseline, kept_cpp
            )
            if isinstance(result, _Duplicate):
                duplicate_dropped.append({"id": spec.mutant_id, "duplicates": result.of})
                outcomes.append("other")
            elif isinstance(result, _FailedBuild):
                failed_builds.append(result)
                self._write_failed_build_specs(plan, failed_builds)
                outcomes.append("build_failure")
            elif isinstance(result, str):
                equivalent_dropped.append(spec.mutant_id)
                outcomes.append("other")
            else:
                specs.append(spec)
                results.append(result)
                outcomes.append("kept" if result.built else "unbuilt")
                if result.inconclusive_reason:
                    inconclusive.append(f"mutation #{spec.index}: {result.inconclusive_reason}")
        return VariantSweep(
            specs,
            results,
            equivalent_dropped,
            [failure.spec.mutant_id for failure in failed_builds],
            duplicate_dropped,
            time.monotonic() - start,
            "; ".join(inconclusive),
            _replaced_build_failures(outcomes, plan.count),
            self._failed_builds_dir(plan) if failed_builds else None,
        )

    def _run_one_variant(
        self,
        plan: MutationRunPlan,
        spec: MutationSpec,
        variants: MutationVariantPlan,
        baseline: Baseline,
        kept_cpp: list[tuple[Mapping[str, str], str]],
    ) -> MutationResult | _Dropped | _Duplicate | _FailedBuild:
        """Build and test one Mutant, or say why the candidate is dropped.

        ``"equivalent"``: the Mutant builds the baseline's C++.  A ``_Duplicate``: it builds
        the C++ of a Mutant already kept.  A ``_FailedBuild``: it does not build (its build
        error output is persisted before the reusable build directory is deleted).
        """
        build_path = workspace.variant_build_dir(spec.index)
        elab, oom_kill = self._run_elab(
            plan.target, plan.work_dir, build_path, (variants, spec.index)
        )
        if oom_kill:
            # A killed build says nothing about whether the Mutant builds.
            shutil.rmtree(build_path, ignore_errors=True)
            return MutationResult(
                index=spec.index,
                inconclusive_reason=f"build: {oom_kill}",
                sim_output_snippet=f"sim outcome inconclusive: build: {oom_kill}",
                log_path=self._persist_mutant_log(plan, spec.index, elab.output),
                built=False,
            )
        if not elab.passed:
            log_name = self._persist_failed_build_log(plan, spec.mutant_id, elab.output)
            shutil.rmtree(build_path, ignore_errors=True)
            return _FailedBuild(spec, log_name)
        mutant_id = spec.mutant_id
        if drop := self._compare_build(plan.work_dir, build_path, baseline, mutant_id, kept_cpp):
            shutil.rmtree(build_path, ignore_errors=True)
            return drop
        runs = self._run_target_test_suite(
            plan.target,
            plan.work_dir,
            build_path,
            timeouts={name: limit.limit_s for name, limit in baseline.time_limits.items()},
            stop_on_detection=True,
        )
        combined = self._suite_output(runs)
        verdict = self._classify_variant_suite(runs)
        snippet = self._variant_snippet(verdict, combined, baseline.project_paths)
        return MutationResult(
            index=spec.index,
            inconclusive_reason=verdict.inconclusive_reason,
            detected=verdict.detected,
            sim_output_snippet=snippet,
            log_path=self._persist_mutant_log(plan, spec.index, combined),
            first_killing_test=verdict.first_killing_test,
            timed_out=verdict.timed_out,
        )

    @staticmethod
    def _variant_snippet(
        verdict: VariantSuiteVerdict, combined: str, paths: ProjectSourcePaths
    ) -> str:
        """The report snippet of a scored Mutant: its detecting run's failure, else the tail."""
        if verdict.inconclusive_reason:
            return f"sim outcome inconclusive: {paths.project_text(verdict.inconclusive_reason)}"
        if verdict.detecting_run is not None:
            run = verdict.detecting_run
            return detection_snippet(
                run.test_name,
                paths.project_text(run.output),
                timed_out=verdict.timed_out,
                killing_test=verdict.first_killing_test,
            )
        return tail_snippet(paths.project_text(combined))

    @staticmethod
    def _compare_build(
        work_dir: Path,
        build_path: Path,
        baseline: Baseline,
        mutant_id: str,
        kept_cpp: list[tuple[Mapping[str, str], str]],
    ) -> Literal["equivalent"] | _Duplicate | None:
        """Say whether the Mutant's generated C++ makes it untestable apart from another build.

        ``"equivalent"`` when it equals the baseline's, a ``_Duplicate`` when it equals a kept
        Mutant's; otherwise the Mutant is recorded in ``kept_cpp`` and the answer is ``None``.
        Always ``None`` without a baseline to compare with (a Target not simulated with
        Verilator) or when the build has no recognizable Verilator layout.
        """
        if baseline.generated_cpp is None:
            return None
        generated = work_dir / (build_path / _EDALIZE_BINDIR_MARKER).read_text(encoding="utf-8")
        digests = generated_cpp(generated, build_path, work_dir)
        if digests is None:
            return None
        if digests == baseline.generated_cpp:
            return "equivalent"
        for kept_digests, kept_id in kept_cpp:
            if digests == kept_digests:
                return _Duplicate(kept_id)
        kept_cpp.append((digests, mutant_id))
        return None

    @staticmethod
    def _scope_residue(baseline: Mapping[str, str], work_dir: Path) -> list[str]:
        """Return the scope files whose content the run changed, sorted.

        ``baseline`` maps each scope file to its content hash captured before
        the run (``MutationRunPlan.scope_hashes``). Residue is a difference
        from that snapshot, not from git's index: an uncommitted edit that
        predates the run and survives it untouched is not residue. A file that
        disappeared counts, and no git repository is needed.
        """
        current = workspace.compute_scope_hashes(list(baseline), work_dir)
        return sorted(rel for rel, digest in baseline.items() if current[rel] != digest)

    def _add_residue_warning(
        self, result: EndpointOutcome, baseline: Mapping[str, str], work_dir: Path
    ) -> None:
        """Warn, naming the files, when the run left scope content changed."""
        residue = self._scope_residue(baseline, work_dir)
        if not residue:
            return
        warning_prefix = "  WARNING: worktree not clean after sim sweep"
        lines = result.report_text.splitlines()
        # The last ``RESULT: `` line is the verdict; an earlier one can sit in a log tail.
        result_index = next(
            (
                index
                for index in range(len(lines) - 1, -1, -1)
                if lines[index].startswith("RESULT: ")
            ),
            len(lines),
        )
        lines.insert(result_index, f"{warning_prefix}: {', '.join(residue)}")
        result.report_text = "\n".join(lines)

    # ------------------------------------------------------------------
    # Result assembly
    # ------------------------------------------------------------------

    def _build_run_result(self, plan: MutationRunPlan, inputs: RunResultInputs) -> EndpointOutcome:
        # Unpack the plan config + run outcome the assembly below reads.
        min_detected, target = plan.min_detected, plan.target
        auto_mode, source_size_budget = plan.auto_mode, plan.source_size_budget
        summary, count = inputs.summary, inputs.count

        detail = _mutation_detail(summary, min_detected, plan.count)
        detail.update(
            {
                "target": target,
                "tests": list(self._target_campaign.suite.display_names),
                "seed": plan.seed,
                "identity": inputs.identity,
                "detected_timeout": summary.detected_timeout_count,
                "metrics": _summary_metrics(target, summary),
            }
        )
        if inputs.shortfall:
            detail["shortfall"] = inputs.shortfall
        detail.update(inputs.dropped_detail())
        detail.update(plan.auto_count_fields(count))
        if auto_mode:
            detail["source_size_budget"] = source_size_budget
        if inputs.evidence:
            detail["evidence"] = inputs.evidence
        if inputs.coverage_gap:
            # Machine-readable twin of the report_text diagnosis, so a triage
            # reader can tell this apart from a broken harness (SETUP-F-38).
            detail["coverage_gap"] = True
            detail["diagnosis"] = "scope_not_covered_by_target_tests"

        # Per-mutant status + sim-log pointer. Only the failure path used to
        # carry this; on a PASS the surviving mutants (there can be survivors
        # in a run that still clears min_detected) were reported as a bare
        # tally with no way back to what they did.
        detail["classified"] = summary.classify()

        self._attach_campaign_artifacts(plan, inputs, detail)

        # Display lines. Both formatters read straight off (plan, inputs) and
        # recompute valid_count internally, so the explicit arg fan-out is gone.
        display = self._format_display_line(plan, inputs)
        report_text = self._format_report_text(plan, inputs)
        verdict_line = report_text.rpartition("\n")[2]
        artifact_lines = self._artifact_display_lines(detail)
        if artifact_lines:
            report_text += "\n\nArtifacts:\n" + "\n".join(f"  {line}" for line in artifact_lines)

        return EndpointOutcome(
            exit_code=EXIT_SUCCESS if summary.detected_count >= min_detected else EXIT_FAILURE,
            detail=detail,
            report_text=report_text,
            console_report_text=colors.result_line(verdict_line),
            display_lines=[display, *artifact_lines],
        )

    def _attach_campaign_artifacts(
        self, plan: MutationRunPlan, inputs: RunResultInputs, detail: dict[str, Any]
    ) -> None:
        staging_dir = self._campaign_staging(plan)
        if staging_dir is None:
            variant_root = workspace.variants_dir()
            shutil.rmtree(variant_root, ignore_errors=True)
            variants = inputs.variants.write_variants(variant_root)
            detail["variant_files"] = self._variant_detail(variants, variant_root, variant_root)
            self._attach_campaign_directories(detail, None)
            self._attach_failed_build_artifacts(plan, inputs.failed_builds_dir, detail)
            return

        campaign_dir = staging_dir.with_name("campaign")
        make_directories(staging_dir)
        variants = inputs.variants.write_variants(staging_dir / "variants")
        specs_path = staging_dir / "mutation-specs.md"
        specs_path.write_text(generate_specs_markdown(inputs.summary.specs), encoding="utf-8")
        files = self._stage_campaign_files(plan, inputs, staging_dir, variants)
        self._write_campaign_manifest(plan, inputs, staging_dir, **files)
        replace_file(staging_dir, campaign_dir)
        detail["variant_files"] = self._variant_detail(variants, staging_dir, campaign_dir)
        self._attach_campaign_directories(detail, campaign_dir)
        _artifacts.merge_artifacts(
            detail,
            _artifacts.artifacts_block(
                self.args.work_dir,
                manifest=campaign_dir / "manifest.json",
                specs=campaign_dir / "mutation-specs.md",
                results=campaign_dir / "mutation-results.md",
            ),
        )
        self._attach_failed_build_artifacts(plan, inputs.failed_builds_dir, detail)

    def _stage_campaign_files(
        self,
        plan: MutationRunPlan,
        inputs: RunResultInputs,
        staging_dir: Path,
        variants: dict[int, Path],
    ) -> dict[str, Path | None]:
        if plan.source_size_budget:
            (staging_dir / "source-size-budget.json").write_text(
                json.dumps(plan.source_size_budget, indent=2), encoding="utf-8"
            )
        links = {index: posix_relpath(path, staging_dir) for index, path in variants.items()}
        (staging_dir / "mutation-results.md").write_text(
            generate_results_markdown(
                inputs.summary,
                plan.min_detected,
                variant_paths=links,
                identity=inputs.identity,
                count_label=plan.count_label(),
                time_limits=inputs.time_limits,
            ),
            encoding="utf-8",
        )
        baseline_log = staging_dir / "baseline.log"
        mutant_logs = staging_dir / "mutant-logs"
        return {
            "baseline_log": baseline_log if baseline_log.is_file() else None,
            "mutant_log_dir": mutant_logs if mutant_logs.is_dir() else None,
        }

    def _write_campaign_manifest(
        self,
        plan: MutationRunPlan,
        inputs: RunResultInputs,
        staging_dir: Path,
        **files: Path | None,
    ) -> None:
        manifest = self._campaign_manifest(plan, inputs, **files)
        temporary = staging_dir / ".manifest.json.tmp"
        temporary.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        replace_file(temporary, staging_dir / "manifest.json")

    def _campaign_manifest(
        self,
        plan: MutationRunPlan,
        inputs: RunResultInputs,
        *,
        baseline_log: Path | None,
        mutant_log_dir: Path | None,
    ) -> dict[str, Any]:
        mutants = inputs.summary.classify()
        for row in mutants:
            if mutant_log_dir is not None and row.get("log"):
                row["log"] = f"mutant-logs/{Path(str(row['log'])).name}"
            spec = next(spec for spec in inputs.summary.specs if spec.index == row["index"])
            row["variant"] = f"variants/mutant_{spec.index}/{spec.file}"
        return {
            "schema_version": 2,
            "run_id": os.environ.get("BOOLEY_RUN_ID", ""),
            "target": plan.target,
            "eda_tool": self.target_eda_tool(
                plan.target, plan.work_dir, workspace.baseline_build_dir()
            ),
            "source_fingerprint": inputs.variants.source_fingerprint(),
            "scope_hashes": plan.scope_hashes,
            "identity": inputs.identity,
            **plan.auto_count_fields(inputs.count),
            "baseline": {
                "status": "passed",
                "log": baseline_log.name if baseline_log is not None else None,
                "test_runs": [
                    {
                        "run": name,
                        "duration_s": round(limit.baseline_s, 3),
                        "time_limit_s": limit.limit_s,
                    }
                    for name, limit in inputs.time_limits.items()
                ],
            },
            "mutants": mutants,
            "artifacts": {
                "specs": "mutation-specs.md",
                "results": "mutation-results.md",
                "variants": "variants",
            },
        }

    def _attach_campaign_directories(
        self, detail: dict[str, Any], artifact_dir: Path | None
    ) -> None:
        variants_dir = artifact_dir / "variants" if artifact_dir else workspace.variants_dir()
        mutant_logs = artifact_dir / "mutant-logs" if artifact_dir else workspace.mutant_logs_dir()
        _artifacts.merge_artifacts(
            detail,
            _artifacts.artifacts_block(
                self.args.work_dir, dirs={"variants": variants_dir, "mutant_logs": mutant_logs}
            ),
        )

    def _variant_detail(
        self, variants: dict[int, Path], staging_dir: Path, campaign_dir: Path
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for index, path in variants.items():
            final_path = campaign_dir / path.relative_to(staging_dir)
            relative = _artifacts.relative(final_path, self.args.work_dir)
            if relative is not None:
                rows.append({"index": index, "path": relative})
        return rows

    @staticmethod
    def _artifact_display_lines(detail: dict[str, Any]) -> list[str]:
        lines = [
            f"mutation variant: {row['path']}"
            for row in detail.get("variant_files", [])
            if isinstance(row, dict) and isinstance(row.get("path"), str)
        ]
        artifacts = detail.get("artifacts")
        if isinstance(artifacts, dict):
            if isinstance(artifacts.get("results"), str):
                lines.append(f"mutation report: {artifacts['results']}")
            if isinstance(artifacts.get("failed_build_specs"), str):
                lines.append(f"failed candidate specs: {artifacts['failed_build_specs']}")
            dirs = artifacts.get("dirs")
            if isinstance(dirs, dict) and isinstance(dirs.get("failed_builds"), str):
                lines.append(f"failed build logs: {dirs['failed_builds']}")
        return lines

    @staticmethod
    def _format_display_line(plan: MutationRunPlan, inputs: RunResultInputs) -> str:
        summary = inputs.summary
        valid_count = summary.detected_count + summary.not_detected_count
        base = f"{summary.detected_count}/{valid_count} detected (need {plan.min_detected})"
        if inputs.coverage_gap:
            base += " [coverage gap: Target's tests never exercise this scope]"
        suffix = f" [seed {plan.seed}]"
        if plan.auto_count_fields(inputs.count).get("budget_capped"):
            suffix += f" [auto: {plan.formula_count} requested, {inputs.count} budget-capped]"
        return base + suffix

    @staticmethod
    def _identity_header(plan: MutationRunPlan, inputs: RunResultInputs) -> str:
        """The first report line: how many Mutants ran and what reproduces them."""
        identity = inputs.identity
        verilator = f", {identity['verilator_version']}" if "verilator_version" in identity else ""
        return (
            f"[mutation_test] {_plural(len(inputs.summary.specs), 'Mutant')} "
            f"(seed {identity['seed']}, count {plan.count_label()}, "
            f"generator {identity['generator_version']}, pyslang {identity['pyslang_version']}"
            f"{verilator})"
        )

    def _format_report_text(self, plan: MutationRunPlan, inputs: RunResultInputs) -> str:
        summary = inputs.summary
        min_detected = plan.min_detected
        valid_count = summary.detected_count + summary.not_detected_count
        passed = summary.detected_count >= min_detected
        gate = "PASS" if passed else "FAIL"
        source = _threshold_source(plan, inputs.count)
        lines: list[str] = [self._identity_header(plan, inputs)]
        lines += _elaboration_fallback_lines(inputs.identity)
        if inputs.shortfall:
            lines.append(f"[mutation_test] {inputs.shortfall}")
        if line := _build_failures_line(len(inputs.invalid_dropped), inputs.invalid_replaced):
            lines.append(line)
        lines.append(
            f"[mutation_test] sim sweep: {len(summary.results)}/{len(summary.specs)} "
            f"tested              {inputs.tester_elapsed / 60:.0f}m"
        )
        lines.append(
            f"  {summary.detected_count} detected ({summary.detected_timeout_count} timeout), "
            f"{summary.not_detected_count} not detected"
        )
        lines.append(
            f"  detected: {summary.detected_count}/{valid_count} "
            f"(required: {min_detected}, {source})"
        )
        if inputs.coverage_gap:
            # Name the diagnosis instead of leaving a bare 0/N to be misread as
            # a broken mutation harness (SETUP-F-38).
            lines.extend(
                [
                    "  DIAGNOSIS: this scope is not covered by the Target's tests.",
                    f"    Evidence: {_describe_evidence(inputs.evidence)} — every "
                    "mutation was applied and reached the design, and the tests "
                    "still passed.",
                    "    Nothing here is a mutation-harness defect. "
                    "Either extend the Target's stimulus to exercise the scope, "
                    "run --scope against a Target whose tests drive it, or lower "
                    "--min-detected if a partial score is acceptable.",
                ]
            )
        # Name every survivor (file:line + the code change): the one datum the
        # run exists to produce (QA_REPORT C2.4).
        for spec in summary.surviving_specs():
            orig = " ".join(spec.site_original.split())
            mut = " ".join(spec.site_mutated.split())
            lines.append(
                f"  NOT DETECTED [{spec.category}] {spec.file}:{spec.line}: {orig!r} -> {mut!r}"
            )
        if summary.surviving_specs():
            lines.append(f"  {EQUIVALENT_MUTANT_NOTE}")
        reason = f"{summary.detected_count}/{valid_count} detected" + (
            "" if passed else f", need {min_detected}"
        )
        if inputs.coverage_gap:
            reason += "; scope not covered by this Target's tests"
        lines.extend(["", f"RESULT: {gate} ({reason})"])
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Module helpers
# ---------------------------------------------------------------------------


def _plural(count: int, noun: str) -> str:
    """Return ``"<count> <noun>"`` for 1 and ``"<count> <noun>s"`` otherwise."""
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _parse_failure_hint(
    file_count: int, files: str, defines: Mapping[str, str], include_dirs: Sequence[str]
) -> str:
    """Suggest checking the Target's defines and include directories for failing files."""
    verb, pronoun = ("parses", "it") if file_count == 1 else ("parse", "them")
    define_list = _names_or_none([f"{k}={v}" if v else k for k, v in defines.items()])
    return (
        f"check that {files} {verb} with the defines ({define_list}) and "
        f"include directories ({_names_or_none(include_dirs)}) the Target gives {pronoun}"
    )


def _describe_evidence(evidence: dict[str, Any]) -> str:
    """One-line summary of exact-replacement evidence."""
    if not evidence:
        return "no variant evidence collected"
    resolved = evidence.get("resolved") or []
    fingerprint = evidence.get("source_fingerprint", "unknown source")
    return f"{_plural(len(resolved), 'isolated exact replacement')} from {fingerprint}"


def _no_site_hint(plan: MutationRunPlan) -> str:
    """What to do when the scope files hold no spot a Mutation Operator changes."""
    if plan.scope_defaulted:
        return _PASS_SCOPE_HINT
    return (
        "the scope files hold no spot a Mutation Operator changes; name RTL files that hold logic"
    )


def _names_or_none(names: Sequence[str]) -> str:
    """*names* comma-joined, or ``none``."""
    return ", ".join(names) or "none"


def _error_outcome(
    phase: str,
    reason: str,
    *,
    report_text: str,
    detail: dict[str, Any] | None = None,
    display_lines: list[str] | None = None,
) -> EndpointOutcome:
    """An ``ERROR`` outcome whose report ends with ``RESULT: ERROR (<phase>: <reason>)``.

    *report_text* is the run's explanation (hints, log tail, artifacts); the verdict
    line follows it.  Only the first line of *reason* is used, without a leading
    ``mutation: ``, since many reasons are exception texts the Flow does not shape;
    an exception raised without a message gives ``no detail``.
    """
    first_line = (reason.strip().splitlines() or ["no detail"])[0].removeprefix("mutation: ")
    verdict_line = f"RESULT: ERROR ({phase}: {first_line})"
    return EndpointOutcome(
        exit_code=EXIT_ERROR,
        report_text=f"{report_text}\n\n{verdict_line}",
        console_report_text=colors.result_line(verdict_line),
        detail=detail or {},
        display_lines=display_lines or [],
    )


def _failure_detail(
    *,
    phase: str,
    reason: str,
    specs: list[MutationSpec],
    work_dir: Path,
    summary: MutationSummary | None = None,
    min_detected: int = 0,
    requested: int = 0,
    log_tail: str = "",
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Structured detail for a run that never reached a verdict.

    A failed run used to write a report with ``detail: {}``,
    stranding the tally and the mutation list in the transcripts where no
    downstream reader looks (SETUP-F-39).  Everything the run did learn goes
    here, whatever the exit code.
    """
    detail: dict[str, Any] = {
        "failed": True,
        "phase": phase,
        "reason": reason,
        "mutations": [s.to_dict() for s in specs],
    }
    if summary is not None:
        detail.update(_mutation_detail(summary, min_detected, requested))
        detail["classified"] = summary.classify()
    if evidence:
        detail["evidence"] = evidence
    if log_tail:
        detail["log_tail"] = log_tail
    # Pointers on the failure path too. ``classified`` above cites a log per
    # mutant, and a failed run is where a reader most needs the entry points to
    # them — a block that appears only on success is worse than none, because
    # its absence reads as "this run produced nothing".
    _artifacts.merge_artifacts(
        detail,
        _artifacts.artifacts_block(
            work_dir,
            dirs={
                "variants": workspace.variants_dir(),
                "mutant_logs": workspace.mutant_logs_dir(),
            },
        ),
    )
    return detail


def _threshold_source(plan: MutationRunPlan, scored: int) -> str:
    """Name what the pass threshold was computed from.

    An unset ``--min-detected`` is 80 % of ``--count``, re-based on the Mutants scored
    when fewer than ``--count`` ran (ADR 0088); the label says which base applied.
    ``scored`` counts every Mutant kept: each one built.
    """
    if plan.explicit_min_detected:
        return "explicit"
    if scored == plan.count:
        return "default 80% of --count"
    return f"default 80% of {scored} scored, {plan.count} requested"


def _spec_of(index: int, mutant: Mutant) -> MutationSpec:
    """The generator's ``mutant`` as the Mutant numbered ``index`` in the run."""
    return MutationSpec(
        index,
        mutant.operator,
        mutant.file,
        mutant.line,
        mutant.original_code,
        mutant.mutated_code,
        mutant.id,
        mutant.site_original,
        mutant.site_mutated,
    )


def _summary_metrics(target: str, summary: MutationSummary) -> dict[str, dict[str, object]]:
    """The report's ``detail.metrics`` of a scored run: its valid Mutants, detected or not."""
    survivors = [_survivor_line(spec) for spec in summary.surviving_specs()]
    return mutation_metrics_detail(target, summary.detected_count, survivors)


def _survivor_line(spec: MutationSpec) -> str:
    """One survived Mutant as ``ID category file:line: 'original' -> 'mutated'``.

    Each snippet is shortened to share what the line may hold, so a long source line keeps
    both sides of the change instead of losing the mutated one to the line's cut.
    """
    prefix = f"{spec.mutant_id} " if spec.mutant_id else ""
    head = f"{prefix}{spec.category} {spec.file}:{spec.line}: "
    room = max((COUNTED_ITEM_CHARS - len(head) - len("'' -> ''")) // 2, _MIN_SNIPPET_CHARS)
    orig = _snippet(spec.site_original, room)
    mut = _snippet(spec.site_mutated, room)
    return f"{head}{orig!r} -> {mut!r}"


def _snippet(code: str, room: int) -> str:
    """*code* on one line, cut with ``...`` to at most *room* characters shown."""
    text = " ".join(code.split())
    return text if len(text) <= room else text[: room - 3] + "..."


def _mutation_detail(
    summary: MutationSummary, min_detected: int, requested: int
) -> dict[str, Any]:
    """The tally fields.

    ``total_requested`` is the ``--count``; ``total_scored`` and ``total_valid`` the Mutants
    kept, each of which built (a candidate that did not build is replaced, never kept).
    """
    return {
        "detected": summary.detected_count,
        "not_detected": summary.not_detected_count,
        "min_detected": min_detected,
        "total_requested": requested,
        "total_scored": len(summary.specs),
        "total_valid": len(summary.specs),
    }


def _shortfall_message(scored: int, requested: int) -> str | None:
    """The note when ``scored`` Mutants fall short of ``requested``, else None.

    One text for every cause (a generator shortfall or an equivalent or duplicate drop), and it
    claims nothing about how many candidates exist.
    """
    if scored >= requested:
        return None
    return f"only {_plural(scored, 'Mutant')} could be scored ({requested} requested)"


def _mutant_timeout(baseline_s: float) -> int:
    """The wall-clock limit of one test on a Mutant, in whole seconds.

    ``max(10 x the test's baseline duration, 30 s)``, capped at 300 s: a Mutant
    that makes the design loop forever is cut off long before the cap, while a
    slow test still gets room.
    """
    scaled = math.ceil(_MUTANT_TIMEOUT_FACTOR * baseline_s)
    return min(_MUTANT_TIMEOUT_CAP_S, max(_MUTANT_TIMEOUT_FLOOR_S, scaled))


def _sim_run_label(target: str, request: JobRequest | None) -> ResourceLabel:
    """The history key of one unit's simulation: its claim's Target and Test Run name."""
    if request is None:
        return ResourceLabel(target, "sim_run")
    return ResourceLabel(request.target, "sim_run", request.test_runs)


def _timeout_output(exc: subprocess.TimeoutExpired) -> str:
    """Whatever the killed process had written before the timeout fired.

    ``TimeoutExpired`` carries the partial streams, but typed as ``bytes |
    str | None`` depending on how the run was launched — normalize both, and
    tolerate a run that produced nothing at all.
    """
    parts: list[str] = []
    for stream in (exc.stdout, exc.stderr):
        if not stream:
            continue
        parts.append(stream.decode("utf-8", "replace") if isinstance(stream, bytes) else stream)
    return "".join(parts)


def _active_options(inspection: TargetInspection) -> Mapping[str, object]:
    """Return the option mapping the Target's Edalize API actually reads."""
    flow = getattr(inspection, "flow", None)
    flow_options: Mapping[str, object] = getattr(inspection, "flow_options", None) or {}
    tool_options: Mapping[str, object] = getattr(inspection, "tool_options", None) or {}
    if flow:
        return flow_options
    return tool_options or flow_options


def _tokenize_vc_entries(entries: Sequence[object]) -> list[str]:
    """Strip Verilator ``.vc`` comments and shell-split each entry."""
    words: list[str] = []
    for entry in entries:
        text = _VC_COMMENT.sub(" ", str(entry)).strip()
        if not text:
            continue
        try:
            words.extend(shlex.split(text))
        except ValueError:
            words.append(text)
    return words


def _expand_verilator_option_files(
    words: Sequence[str], base_dir: Path, work_dir: Path, seen: set[Path]
) -> tuple[list[str], str | None]:
    """Expand Verilator ``-f`` / ``-F`` option files in simulator order."""
    expanded: list[str] = []
    index = 0
    while index < len(words):
        word = words[index]
        index += 1
        flag, has_eq, arg = word.partition("=")
        if flag not in _VERILATOR_OPTION_FILE_FLAGS:
            expanded.append(word)
            continue
        if not has_eq:
            if index >= len(words):
                return [], f"missing path for Verilator option file flag {flag!r}"
            arg = words[index]
            index += 1
        anchor = base_dir if flag == "-F" else work_dir
        candidate = Path(arg) if Path(arg).is_absolute() else anchor / arg
        resolved = candidate.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        try:
            lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            return [], f"cannot read Verilator option file {arg!r}: {exc.strerror or exc}"
        nested, error = _expand_verilator_option_files(
            _tokenize_vc_entries(lines), resolved.parent, work_dir, seen
        )
        if error is not None:
            return [], error
        expanded.extend(nested)
    return expanded, None


def _verilator_option_words(
    inspection: TargetInspection, work_dir: Path
) -> tuple[list[str], str | None]:
    """Tokenize and expand ``verilator_options`` from the Target's active option mapping."""
    raw = _active_options(inspection).get("verilator_options")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return [], None
    return _expand_verilator_option_files(_tokenize_vc_entries(raw), work_dir, work_dir, set())


def _timescale_exp(value: str) -> int | None:
    """Return the log10-seconds exponent of a SystemVerilog timescale value, or ``None``."""
    match = _TIMESCALE_VALUE.match(value)
    if match is None:
        return None
    return _TIMESCALE_MAGNITUDE[match.group(1)] + _TIMESCALE_UNIT_EXP[match.group(2)]


def _split_timescale_parts(value: str) -> tuple[str | None, str | None]:
    """Split ``<unit>/<prec>``, ``/<prec>``, ``<unit>/``, or ``<unit>`` into stripped halves."""
    unit, _, prec = value.strip().partition("/")
    return (unit.strip() or None, prec.strip() or None)


def _complete_verilator_default(raw: str) -> tuple[str, str] | None:
    """Complete a valid full or partial Verilator ``--timescale`` with ``1ps`` defaults."""
    unit_text, _, prec_text = raw.strip().partition("/")
    unit_str, prec_str = unit_text.strip(), prec_text.strip()
    if "/" in prec_text or (not unit_str and not prec_str):
        return None
    if (unit_str and _timescale_exp(unit_str) is None) or (
        prec_str and _timescale_exp(prec_str) is None
    ):
        return None
    return unit_str or "1ps", prec_str or "1ps"


def _scan_verilator_timescale_flags(
    words: Sequence[str],
) -> tuple[str | None, str | None, str | None, str | None]:
    """Extract the last ``--timescale`` and accumulated ``--timescale-override`` values."""
    default_raw: str | None = None
    override_raw: str | None = None
    override_unit: str | None = None
    override_prec: str | None = None
    index = 0
    while index < len(words):
        word = words[index]
        index += 1
        flag, has_eq, value = word.lstrip("-").partition("=")
        if not word.startswith("-") or flag not in _VERILATOR_TIMESCALE_FLAGS:
            continue
        if not has_eq:
            value = words[index] if index < len(words) else ""
            index += 1
        cleaned = value.strip()
        if flag == "timescale":
            default_raw = cleaned
        else:
            override_raw = cleaned
            unit, prec = _split_timescale_parts(cleaned)
            override_unit = unit or override_unit
            override_prec = prec or override_prec
    return default_raw, override_raw, override_unit, override_prec


def _verilator_timescales(
    inspection: TargetInspection, work_dir: Path
) -> tuple[str | None, str | None, str | None]:
    """Resolve Verilator's ``(default_timescale, timescale_override, error)``."""
    words, error = _verilator_option_words(inspection, work_dir)
    if error is not None:
        return None, None, error
    default_raw, override_raw, override_unit, override_prec = _scan_verilator_timescale_flags(
        words
    )
    completed_default = (
        ("1ps", "1ps") if default_raw is None else _complete_verilator_default(default_raw)
    )
    if override_raw is None:
        if completed_default is None:
            return default_raw, None, None
        return f"{completed_default[0]}/{completed_default[1]}", None, None
    override_str = (
        f"{override_unit}/{override_prec}"
        if override_unit and override_prec
        else f"{override_unit}/"
        if override_unit
        else f"/{override_prec}"
        if override_prec
        else override_raw
    )
    if completed_default is None:
        return default_raw, override_str, None
    unit = override_unit or completed_default[0]
    prec = override_prec or completed_default[1]
    unit_exp, prec_exp = _timescale_exp(unit), _timescale_exp(prec)
    if (
        default_raw is None
        and override_unit is None
        and unit_exp is not None
        and prec_exp is not None
        and unit_exp < prec_exp
    ):
        # Synthesized 1ps/<coarser> is invalid for unannotated units, but annotated units remain valid.
        return None, override_str, None
    return f"{unit}/{prec}", override_str, None


def _target_timescales(
    inspection: TargetInspection, work_dir: Path
) -> tuple[str | None, str | None, str | None]:
    """Resolve ``(default_timescale, timescale_override, error)`` matching the Target's simulator."""
    eda_tool = str(inspection.eda_tool).lower() if inspection.eda_tool else ""
    if eda_tool == "verilator":
        # Edalize omits flow_options.timescale for Verilator; only verilator_options reach it.
        return _verilator_timescales(inspection, work_dir)
    raw = _active_options(inspection).get("timescale")
    if isinstance(raw, str) and raw.strip():
        return raw.strip(), None, None
    return _SIMULATOR_DEFAULT_TIMESCALES.get(eda_tool), None, None


if __name__ == "__main__":
    MutationFlow().cli()
