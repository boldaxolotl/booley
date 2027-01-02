"""Input models of the utility MCP tools that have no module of their own.

``booley.mcp.registry.UTILITY_TOOLS`` names each model; its schema and
``tool_description`` are the tool's exposed definition.
"""

from __future__ import annotations

from typing import Annotated, ClassVar

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from booley.flows.sim.coverage_evidence import COVERAGE_POINT_REFERENCE_PATTERN
from booley.flows.sim.coverage_point_query_contract import COVERAGE_POINT_QUERY_CONTRACT
from booley.mcp.catalog import DEFAULT_JOB_POLL_WAIT_SECONDS
from booley.mcp.schema_extractor import WAIT_SECONDS_MAX
from booley.targets.domain import TargetAwareFlow

_CONTRACT = COVERAGE_POINT_QUERY_CONTRACT
_CLOSED = ConfigDict(extra="forbid")
# Pydantic omits an empty ``required`` list; ``booley_poll`` has always exposed it.
_NONE_REQUIRED = ConfigDict(extra="forbid", json_schema_extra={"required": []})


class BwaveInput(BaseModel):
    """Inputs of ``bwave``."""

    tool_description: ClassVar[str] = (
        "RTL debug helper for simulation traces: investigate with it, not just confirm "
        "fixes. If the sim report does not localize a failure, or a reproducer "
        "unexpectedly passes, query a current trace (or rerun `sim` with `trace: true`) "
        "before acting on an RTL hypothesis. Walk the wrong value backwards cycle by "
        "cycle through its data, valid, select, and handshake drivers to the first "
        "divergent signal; for a passing reproducer, verify the suspected trigger "
        "actually occurred. Confirm the mechanism in the trace before editing RTL. "
        "Prefer B-Wave over $display prints; use prints only if B-Wave cannot capture "
        "the evidence, and say why. Diagnose compile errors from compiler output. "
        "Queries need no GUI; for humans, compose a scoped, grouped view and relay "
        "omitted-signal warnings. To show a bus's waveform, adapt: "
        'extra_args=["@sim_soc", "list", "-s", "*mem_*", "--format", "json"] '
        "lists names (full: scope_prefix.name, no bit range); "
        'extra_args=["@sim_soc", "find", "tb.dut.mem_valid", "rising", "--limit", "5"] '
        'finds where valid rises, or extra_args=["@sim_soc", "find", "hsk", "\'h1", '
        '"--virtual", "hsk = *tb.dut.mem_valid & *tb.dut.mem_ready", "--limit", "5"] the '
        'first accepted transfers; extra_args=["gui", "@sim_soc", "-g", '
        '"Handshake=tb.dut.mem_valid", "-g", "Handshake=tb.dut.mem_ready", "-g", '
        '"Address=tb.dut.mem_addr%h", "-g", "Data=tb.dut.mem_rdata%h", "-t", "0:12"] '
        "shows them. If @<target> is not registered, rerun `sim` for "
        "that Target with `trace: true`. `bwave gui` prints a Waveform Viewer URL served "
        "by the Sandbox's Dashboard. Open that URL with T3 Code's `preview_open` when "
        "that MCP tool is offered. Otherwise, give the engineer the link and say it "
        "opens only in T3 Code's preview panel, because the server listens on the "
        "Sandbox's loopback and the host's browser cannot reach it. Once the view is "
        "open, report it; do not take a snapshot to check it. To change a view, "
        'repeat the full selection. For debugging work, first read extra_args=["skill"]. '
        'Call --help, as in extra_args=["find", "--help"], only for options not shown here.'
    )

    extra_args: list[str] = Field(
        description="Arguments after `bwave`, as documented by CLI help."
    )


class StatusInput(BaseModel):
    """Inputs of ``booley_status``."""

    model_config = _CLOSED

    tool_description: ClassVar[str] = (
        "Show whether Booley is ready, and the branch and checkout (main checkout or "
        "worktree) this caller's calls run in."
    )


class ReportInput(BaseModel):
    """Inputs of ``booley_report``."""

    model_config = _CLOSED

    tool_description: ClassVar[str] = (
        "Fetch the most recent completed run report for a Booley endpoint (e.g. sim) from disk —"
        " including after a client-side timeout, when the inline MCP result was lost but the run"
        " finished server-side. Pass the optional 'endpoint' argument to target a specific "
        "endpoint's latest report; omit it for the most recent report across all endpoints."
    )

    work_dir: str | None = Field(
        None, description="Worktree whose reports to fetch. Omit to use the session workspace."
    )
    endpoint: str | None = Field(
        None,
        description=(
            "Endpoint name to fetch the latest report for (e.g. 'sim'). Omit for"
            " the most recent report across all endpoints."
        ),
    )


class PollInput(BaseModel):
    """Inputs of ``booley_poll``."""

    model_config = _NONE_REQUIRED

    tool_description: ClassVar[str] = (
        "Wait for long-running endpoints (sim / fpga / synth / lint / reviewer / mutation / "
        "coverage_analyst / measure / Custom Flows) that were started in the background. When such an endpoint takes "
        "longer than the inline wait, its call returns a 'run_id' instead of the result. With "
        "several Jobs running, call with no run_id: it returns the full result of the first of "
        "your Jobs to finish (or one that finished but whose result you have not read), lists "
        "your other still-running Jobs, and answers at once when there is nothing to wait for. Pass a run_id "
        "only to wait for one specific Job. Pass 'wait_seconds' (0-270) to long-poll: the call "
        "blocks up to that long, turning a poll-loop into one blocking call; if nothing has "
        "finished afterwards it returns 'RUNNING' — call again to keep waiting. Claude and "
        "Codex: omit 'wait_seconds' to use the Sandbox's configured poll window. Codex: if its "
        "programmatic exec yields while this MCP call is still running, keep waiting on the same "
        "running cell in short slices; do not start another booley_poll call. A finished Job "
        "returns the full result (EXIT_CODE + report), exactly as the original call would have. "
        "Make one booley_poll call per message: calls you make back to back share one wait (240s "
        "by default, the inline wait), so parallel calls do not wait longer, whatever "
        "'wait_seconds' or the poll window say. Never wait with 'sleep': it delays seeing "
        "finished Jobs. "
        "Wait on several Jobs with one call without a run_id, not one call per run_id. "
        "Safe to call across a server restart: Jobs are tracked on disk, so a poll always "
        "returns a definite answer."
    )

    run_id: str | None = Field(
        None,
        description=(
            "Optional. The run_id returned by an endpoint that reported RUNNING, "
            "to wait for that one Job. Omit to wait for the first of your Jobs "
            "to finish."
        ),
    )
    wait_seconds: int | None = Field(
        None,
        ge=0,
        le=WAIT_SECONDS_MAX,
        description=(
            "Long-poll: block up to this many seconds for the run to finish "
            "before answering (clamped to 0-270; longer would die at the HTTP "
            "layer's ~300s cap). 0 answers with the current status immediately. "
            "Omit to use the server default wait "
            f"(BOOLEY_MCP_JOB_POLL_WAIT_SECONDS, "
            f"{DEFAULT_JOB_POLL_WAIT_SECONDS:g}s)."
        ),
    )


class CancelInput(BaseModel):
    """Inputs of ``booley_cancel``."""

    model_config = _CLOSED

    tool_description: ClassVar[str] = (
        "Cancel a QUEUED or RUNNING background job (pass the run_id a submit or poll reported). "
        "Running process groups receive SIGTERM, then SIGKILL after a bounded grace period. "
        "Polling the run_id afterwards reports the distinct CANCELLED terminal outcome."
    )

    run_id: str = Field(description="The run_id of the queued or running job to cancel.")


class TargetsInput(BaseModel):
    """Inputs of ``booley_targets``."""

    model_config = _CLOSED

    tool_description: ClassVar[str] = (
        "List the project's FuseSoC .core Targets — the values a Booley Flow's 'target' argument"
        " accepts. Cheap .core-YAML enumeration, no fusesoc run: per Target it "
        "reports the copy-pasteable selector (vlnv#name when the bare name is ambiguous), flow "
        "(sim/lint/generic), declared EDA tool, the EDA tools it runs in order (eda_tools), for synth "
        "Targets the effective synth_mode and RTL frontend, cocotb module, declared toplevel, which Doctor "
        "Flows the Target selects via flow_options.booley.doctor, and which Booley Flows could "
        "drive it. Optional filters: 'for_flow' (one of synth, fpga, sim, lint) keeps only "
        "Targets that Flow could drive; 'glob' matches the bare name or "
        "vendor:library:name#target (e.g. 'soc*', '*#lint'). Returns JSON."
    )

    for_flow: TargetAwareFlow | None = Field(
        None, description="Only Targets this Booley Flow could drive (compatibility, not wiring)."
    )
    glob: str | None = Field(
        None,
        description=(
            "Case-sensitive glob over the bare Target name or "
            "vendor:library:name#target, e.g. 'soc*' or '*#lint'."
        ),
    )
    work_dir: str | None = Field(
        None,
        description=(
            "Optional worktree root to enumerate instead of the session "
            "workspace (same validation as the Booley Flows' work_dir)."
        ),
    )


class CoverageEvidenceInput(BaseModel):
    """Inputs of ``coverage_evidence``."""

    model_config = _CLOSED

    tool_description: ClassVar[str] = (
        "Query bounded, read-only evidence from the validated Coverage Record bound to this "
        "Coverage Analyst. Start with view='overview'; use view='zero_point_sources' to page "
        "through RTL sources with no native records, and view='points' for filtered exact "
        "Coverage Points and view='source' for verified excerpts associated with previously "
        "returned point_refs."
    )

    view: str = Field(json_schema_extra={"enum": list(_CONTRACT.views)})
    metric: str | None = None
    source: str | None = None
    covered: bool | None = None
    disposition: str | None = Field(None, json_schema_extra={"enum": list(_CONTRACT.dispositions)})
    point_refs: (
        list[Annotated[str, StringConstraints(pattern=COVERAGE_POINT_REFERENCE_PATTERN)]] | None
    ) = Field(None, min_length=1, max_length=_CONTRACT.max_source_points)
    cursor: str | None = None
    limit: int | None = Field(None, ge=1, le=_CONTRACT.max_point_limit)
    context_lines: int | None = Field(None, ge=0, le=_CONTRACT.max_context_lines)
