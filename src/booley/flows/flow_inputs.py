"""The built-in Flows' Pydantic MCP input models, and the help text they share with the CLI.

Each CLI option a model mirrors takes its help from the model;
tests/mcp_tools/test_builtin_input_contract.py keeps the two in step. They live here
rather than beside each Flow's options because ``synth/ppa_config.py`` declares some of
synth's options and ``synth/cli.py`` imports it.
"""

from __future__ import annotations

import argparse
from typing import Annotated, Literal

from pydantic import BaseModel, Field, WithJsonSchema, field_validator

from booley.core.boundary import parse_positive_int_arg
from booley.flows.cli_arguments import DRY_RUN_HELP, TIMEOUT_HELP
from booley.flows.cli_help import SurfaceHelp
from booley.flows.test_runs import MAX_SEED, SEED_REQUEST_RANDOM

TARGET_HELP = SurfaceHelp(
    "FuseSoC .core Target name(s) this run applies to. The CLI flag may be "
    "repeated or its value comma-separated; MCP accepts one comma-separated string. "
    "List available Targets with `booley targets`. When omitted, exactly one "
    "eligible Target is selected and announced; zero or multiple eligible Targets "
    "fail and list the eligible Targets.",
    cli=(
        "FuseSoC .core Target name(s) to run. Repeat the flag or separate names "
        "with commas. List available Targets with `booley targets`."
    ),
)
SIM_TARGET_HELP = SurfaceHelp(
    f"{TARGET_HELP} For sim resume, the manifest owns selection.", cli=TARGET_HELP.cli
)
MUTATION_TARGET_HELP = SurfaceHelp(
    "Exactly one Simulation Target. The CLI accepts one --target value; "
    "MCP accepts one Target selector string.",
    cli=(
        "The one Simulation Target whose tests judge each mutation. "
        "List available Targets with `booley targets --for sim`."
    ),
)
SIM_TEST_HELP = SurfaceHelp(
    "Select Test Runs: test, test+variant, test@seed, test+variant@seed, or "
    "test[+variant]@xN for N drawn seeds; a bare test means its default Test "
    "Variant (coverage: deterministic sorted order; plain: input order; "
    "CLI: repeat; MCP: array)",
    cli=(
        "Run only the named Test Runs: test, test+variant, test@seed, "
        "test+variant@seed, or test[+variant]@xN for N drawn seeds; a bare test "
        "means its default Test Variant; repeat the flag for more. With --coverage "
        "the report lists them in sorted order, otherwise in the order given"
    ),
)

_OptionalTarget = Annotated[str | None, Field(description=str(TARGET_HELP))]
_Baseline = Annotated[str | None, Field(description="Baseline git ref for comparison")]
_PpaProfile = Literal["compact", "balanced", "max_frequency"] | None


def field_help(model: type[BaseModel], name: str) -> str:
    """The description of one input field, which its CLI option shows as help."""
    return str(model.model_fields[name].description)


def mutant_count(value: str) -> int | Literal["auto"]:
    """Read a Mutant count: ``auto`` in any case, or a positive integer."""
    if value.strip().lower() == "auto":
        return "auto"
    try:
        return parse_positive_int_arg(value)
    except argparse.ArgumentTypeError:
        raise ValueError("must be a positive integer or 'auto'") from None


class FlowInput(BaseModel):
    """Inputs every built-in Flow takes."""

    dry_run: bool = Field(False, description=DRY_RUN_HELP)
    timeout_ms: int | None = Field(None, ge=1, description=TIMEOUT_HELP)


class LintInput(FlowInput):
    """Inputs of the lint Flow."""

    target: _OptionalTarget = None
    scope: str = Field("", description="Comma-separated file paths to filter warnings")


class SimInput(FlowInput):
    """Inputs of the sim Flow."""

    target: str | None = Field(None, description=str(SIM_TARGET_HELP))
    coverage: bool = Field(
        False, description="Collect a native Verilator Coverage Record for each selected Target"
    )
    no_waivers: bool = Field(
        False, description="With --coverage, report raw coverage without applying approved waivers"
    )
    # Omission is semantic for manifest resume: even an explicit ``simulate`` conflicts.
    mode: Literal["simulate", "elab_only", "elab_only_standalone"] | None = Field(
        None,
        description="Execution mode: run tests, elaborate only, or elaborate then "
        "perform the standalone module sweep",
    )
    test: list[Annotated[str, Field(min_length=1)]] | None = Field(
        None, min_length=1, description=str(SIM_TEST_HELP), json_schema_extra={"uniqueItems": True}
    )
    seed: Annotated[
        int | Literal["random"] | None,
        WithJsonSchema(
            {
                "oneOf": [
                    {"type": "integer", "minimum": 1, "maximum": MAX_SEED},
                    {"type": "string", "enum": [SEED_REQUEST_RANDOM]},
                ]
            }
        ),
    ] = Field(
        None,
        description=f"Seed for every selected Test Run (1..{MAX_SEED}), or 'random' to draw "
        "one seed per Test Run",
    )
    resume_from: str | None = Field(
        None, description="Resume one exact Simulation Record simulation.json"
    )
    trace: bool = Field(
        False,
        description="Enable waveform trace (to debug or view waveforms — do not use for pass/fail checks)",
    )
    no_kill: bool = Field(False, description="Skip zombie process cleanup")


class SynthInput(FlowInput):
    """Inputs of the synth Flow.

    A ``bool | None`` field is a ``--x``/``--no-x`` pair: omission leaves the choice to
    the Target.
    """

    target: _OptionalTarget = None
    baseline: str | None = Field(
        None, description="Baseline git ref (SHA/branch/tag) for comparison"
    )
    flatten: bool | None = Field(
        None,
        description="Flatten the hierarchy before tech-mapping (overrides the "
        "selected Target's flow_options.flatten).",
    )
    frontend: Literal["sv2v", "slang", "verilog"] | None = Field(
        None,
        description="RTL frontend: 'sv2v' (transpile + read_verilog), 'slang' "
        "(native Yosys read_slang, requires the Yosys>=0.67 sandbox image) or 'verilog' "
        "(Yosys read_verilog, plain Verilog sources only). "
        "Overrides the selected Target's flow_options.frontend (default sv2v).",
    )
    synth_mode: Literal["physical", "logical"] | None = Field(
        None,
        description="Lower a physical Target to 'logical' for this call: Yosys only, "
        "mapped area and estimated Fmax. Use it for area-only exploration; run physical "
        "for timing, Fmax, changes on the critical path, and anything measured. "
        "'physical' on a logical Target is refused.",
    )
    no_cache: bool = Field(
        False,
        description="Run OpenROAD even when its inputs match the last run of this Target, "
        "and replace the stored OpenROAD result.",
    )
    ppa_profile: _PpaProfile = Field(
        None, description="Override the project PPA profile for this call"
    )
    abc_recipe: Literal["default", "balanced", "fast"] | None = Field(
        None, description="Expert Yosys override for the profile's ABC recipe"
    )
    abc_script: str | None = Field(None, description="Expert raw Yosys ABC +script")
    generic_abc_before_mapping: bool | None = Field(
        None,
        description="Expert Yosys: run generic ABC before technology mapping "
        "(overrides the selected Target)",
    )
    abc_delay_ps: int | None = Field(None, description="Expert ABC delay target")
    utilization_pct: float | None = Field(None, description="Expert OpenROAD floorplan override")
    placement_density: float | None = Field(
        None, description="Expert OpenROAD global-placement density override"
    )
    repair_setup: bool | None = Field(
        None, description="Expert OpenROAD: repair setup timing (overrides the selected Target)"
    )
    repair_hold: bool | None = Field(
        None, description="Expert OpenROAD: repair hold timing (overrides the selected Target)"
    )
    gate_cloning: bool | None = Field(
        None, description="Expert OpenROAD: enable gate cloning (overrides the selected Target)"
    )
    setup_margin_ns: float | None = Field(None, description="Expert OpenROAD setup margin")
    repair_tns_percent: float | None = Field(
        None, description="Expert OpenROAD violating-endpoint repair percentage"
    )


class FpgaInput(FlowInput):
    """Inputs of the fpga Flow."""

    target: _OptionalTarget = None
    baseline: _Baseline = None
    no_cache: bool = Field(
        False, description="Bypass reusable implementation results and run the recipe again"
    )
    ppa_profile: _PpaProfile = Field(
        None, description="Override the Target's portable FPGA optimization profile for this call"
    )


class MutationInput(FlowInput):
    """Inputs of the mutation Flow."""

    target: str = Field(description=str(MUTATION_TARGET_HELP))
    scope: str | None = Field(
        None,
        description="Comma-separated RTL files eligible for mutation "
        "(default: the Target's own RTL, without testbench, vendored "
        "and generated files)",
    )
    count: str | None = Field(
        None, description="Number of Mutants: a positive integer or 'auto' (default: 10)"
    )
    min_detected: int | None = Field(
        None,
        description="Pass threshold: minimum Mutants that must be detected "
        "(default: ceil(0.8 x --count); some survivors may be equivalent "
        "Mutants). Raise it to demand more, lower it to accept less.",
    )
    seed: int = Field(
        0,
        description="Non-negative integer that selects the Mutants (default: 0). "
        "The same RTL, --count and --seed give the same Mutants.",
    )

    @field_validator("count")
    @classmethod
    def _check_count(cls, value: str | None) -> str | None:
        if value is not None:
            mutant_count(value)
        return value
