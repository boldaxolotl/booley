"""Built-in MCP input models stay in step with the CLI options they mirror.

A built-in Flow or Specialist's Pydantic input model and its command-line parser must
describe the same inputs, apart from the names listed as belonging to one side.
"""

import argparse
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import pytest
from pydantic import BaseModel

from booley.core.boundary import parse_positive_int_arg
from booley.flows.builtin_cli import build_parser
from booley.flows.endpoint_cli import human_endpoint_parser
from booley.flows.sim.cli import parse_seed_argument
from booley.flows.sim.mode import parse_simulation_mode
from booley.flows.test_runs import MAX_SEED, SEED_REQUEST_RANDOM
from booley.mcp import _endpoint_dispatch
from booley.mcp.flow_adapter import flow_negative_flags
from booley.mcp.registry import BUILTIN_ENDPOINTS
from tests import mcp_runner_fake
from tests.harness.booley_cli_support import endpoint_class
from tests.target_test_support import write_sim_preview_project

# Specialists are compared with their person-facing parser, Flows with the transport
# parser.
SPECIALIST_MCP_ONLY = frozenset({"work_dir", "wait_seconds"})
SPECIALIST_CLI_ONLY = frozenset(
    {"report_dir", "transcript_dir", "max_turns", "timeout", "project"}
)
# The Job inline wait exists only over MCP.
FLOW_MCP_ONLY = frozenset({"wait_seconds"})
FLOW_CLI_ONLY = frozenset({"report_dir"})
# The Reviewer CLI accepts --instruction, and sim reads a local test-list file;
# neither MCP schema exposes them.
EXTRA_CLI_ONLY = {"reviewer": frozenset({"instruction"}), "sim": frozenset({"tests_file"})}
# Model fields that also refuse an empty or repeated list and a blank entry, which the
# shared request refuses from either surface.
REFINED = {"sim": frozenset({"test"})}


def _json_types() -> dict[object, dict[str, Any]]:
    """The JSON shape of each option converter this contract can judge."""
    from booley.flows.mutation.cli import parse_mutant_count

    return {
        None: {"type": "string"},
        str: {"type": "string"},
        Path: {"type": "string"},
        int: {"type": "integer"},
        float: {"type": "number"},
        parse_positive_int_arg: {"type": "integer", "minimum": 1},
        parse_simulation_mode: {"type": "string"},
        parse_mutant_count: {"type": "string"},
        parse_seed_argument: {
            "oneOf": [
                {"type": "integer", "minimum": 1, "maximum": MAX_SEED},
                {"type": "string", "enum": [SEED_REQUEST_RANDOM]},
            ]
        },
    }


def _option_shape(action: argparse.Action, *, paired: bool) -> dict[str, Any] | None:
    """The JSON shape *action* accepts, or None for one this contract cannot judge."""
    if action.nargs == 0:
        if not isinstance(action, argparse._StoreTrueAction):
            return None
        # The positive half of an --x/--no-x pair is judged with its omission default.
        if paired:
            default = {} if action.default is None else {"default": action.default}
            return {"type": "boolean", **default}
        # Otherwise only an off-by-default switch is a JSON boolean.
        if action.default is not False:
            return None
        return {"type": "boolean", "default": False}
    json_types = _json_types()
    if action.type not in json_types or not isinstance(action.nargs, int | None):
        return None
    shape = json_types[action.type]
    if action.choices is not None:
        shape["enum"] = list(action.choices)
    if action.nargs is not None:
        shape = {"type": "array", "items": shape, "minItems": action.nargs}
        shape["maxItems"] = action.nargs
    if isinstance(action, argparse._AppendAction):
        shape = {"type": "array", "items": shape}
    if action.default is not None:
        shape["default"] = action.default
    return shape


def _options(
    parser: argparse.ArgumentParser,
) -> tuple[dict[str, argparse.Action], dict[str, str], list[str]]:
    """The options of *parser* by first long flag, its negative flags, and unnamed dests."""
    switches = {a.dest for a in parser._actions if isinstance(a, argparse._StoreTrueAction)}
    options: dict[str, argparse.Action] = {}
    negatives: dict[str, str] = {}
    unnamed: list[str] = []
    for action in parser._actions:
        if isinstance(action, argparse._HelpAction):
            continue
        flags = [flag for flag in action.option_strings if flag.startswith("--")]
        if not flags:
            unnamed.append(action.dest)
        elif isinstance(action, argparse._StoreFalseAction) and action.dest in switches:
            negatives[action.dest] = flags[0]
        else:
            options[flags[0].removeprefix("--").replace("-", "_")] = action
    return options, negatives, unnamed


def _expected_shape(
    name: str, action: argparse.Action, *, paired: bool, refined: bool
) -> dict[str, Any] | None:
    """The field shape the model owes the option, after the documented representations."""
    shape = _option_shape(action, paired=paired)
    if shape is None:
        return None
    # MCP sends one comma-separated Target string for the repeatable CLI option.
    if name == "target" and isinstance(action, argparse._AppendAction):
        shape = shape["items"]
    # The parser default is the server's own working directory, which MCP never sends.
    if name == "work_dir" and shape.get("default") == Path.cwd():
        del shape["default"]
    if refined:
        shape.update(minItems=1, uniqueItems=True)
        shape["items"] = {**shape["items"], "minLength": 1}
    return shape


def _input_drift(
    model: type[BaseModel],
    parser: argparse.ArgumentParser,
    mcp_only: frozenset[str],
    cli_only: frozenset[str],
    refined: frozenset[str] = frozenset(),
) -> list[str]:
    """Every disagreement between an input *model* and the options of *parser*."""
    from booley.mcp.input_models import input_schema, model_negative_flags

    schema = input_schema(model)
    options, negatives, unnamed = _options(parser)
    fields = schema["properties"]
    drift = [f"{name}: stale MCP-only" for name in mcp_only - (fields.keys() - options.keys())]
    drift += [f"{name}: stale CLI-only" for name in cli_only - (options.keys() - fields.keys())]
    drift += [f"{name}: model only" for name in fields.keys() - options.keys() - mcp_only]
    drift += [f"{name}: CLI only" for name in options.keys() - fields.keys() - cli_only]
    drift += [f"{dest}: no long flag" for dest in unnamed]
    flags = model_negative_flags(model)
    drift += [
        f"{name}: negative flag differs"
        for name in flags.keys() | negatives.keys()
        if flags.get(name) != negatives.get(name)
    ]
    for name in fields.keys() & options.keys():
        action = options[name]
        field = {key: value for key, value in fields[name].items() if key != "description"}
        expected = _expected_shape(
            name, action, paired=action.dest in negatives, refined=name in refined
        )
        if field != expected:
            drift.append(f"{name}: {field} differs from the option")
        if (name in schema.get("required", [])) != action.required:
            drift.append(f"{name}: required-ness differs")
    return drift


@pytest.mark.parametrize("info", BUILTIN_ENDPOINTS, ids=lambda info: info.name)
def test_builtin_input_matches_cli_options(info):
    from booley.mcp.registry import builtin_input_model

    endpoint_type = endpoint_class(info)
    model = builtin_input_model(endpoint_type)
    assert model is not None
    if info.kind == "flow":
        parser = build_parser(endpoint_type())
        mcp_only, cli_only = FLOW_MCP_ONLY, FLOW_CLI_ONLY
    else:
        parser = human_endpoint_parser(endpoint_type())
        mcp_only, cli_only = SPECIALIST_MCP_ONLY, SPECIALIST_CLI_ONLY

    drift = _input_drift(
        model,
        parser,
        mcp_only,
        cli_only | EXTRA_CLI_ONLY.get(info.name, frozenset()),
        REFINED.get(info.name, frozenset()),
    )

    assert drift == []


_Options = dict[str, dict[str, Any]]
_FORCE = "--force --forced"


@pytest.mark.parametrize(
    ("change", "mcp_only", "cli_only", "drifted"),
    [
        pytest.param(
            lambda o: o.update({"--title": o.pop("--label")}), (), (), "title", id="renamed-option"
        ),
        pytest.param(lambda o: o["--label"].update(type=float), (), (), "label", id="type"),
        pytest.param(
            lambda o: o["--label"].update(type=lambda value: value),
            (),
            (),
            "label",
            id="unsupported-converter",
        ),
        pytest.param(
            lambda o: o["--mode"].update(choices=["a", "c"]), (), (), "mode", id="choices"
        ),
        pytest.param(lambda o: o["--label"].update(required=True), (), (), "label", id="required"),
        pytest.param(lambda o: o["--label"].update(default="x"), (), (), "label", id="default"),
        pytest.param(lambda o: o.pop("--label"), (), (), "label", id="unlisted-model-field"),
        pytest.param(
            lambda o: o.update({"--extra": {}}), (), (), "extra", id="unlisted-cli-option"
        ),
        pytest.param(lambda o: o.update({"extra": {}}), (), (), "extra", id="positional"),
        pytest.param(
            lambda o: o[_FORCE].update(action="store_const", const="yes", default=False),
            (),
            (),
            "force",
            id="store-const",
        ),
        pytest.param(lambda o: o.pop("--no-fast"), (), (), "fast", id="unpaired"),
        pytest.param(
            lambda o: o["--fast"].update(default=False), (), (), "fast", id="pair-default"
        ),
        pytest.param(
            lambda o: o["--target"].update(type=int), (), (), "target", id="target-converter"
        ),
        pytest.param(lambda _: None, ("ghost",), (), "ghost", id="stale-mcp-only"),
        pytest.param(lambda _: None, (), ("ghost",), "ghost", id="stale-cli-only"),
    ],
)
def test_input_drift_is_reported(
    change: Callable[[_Options], object],
    mcp_only: tuple[str, ...],
    cli_only: tuple[str, ...],
    drifted: str,
):
    class Sample(BaseModel):
        label: str = ""
        mode: Literal["a", "b"] | None = None
        force: bool = False
        fast: bool | None = None
        target: str | None = None

    def parser_for(options: _Options) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser()
        for flags, settings in options.items():
            parser.add_argument(*flags.split(), **settings)
        return parser

    options: _Options = {
        "--label": {"default": ""},
        "--mode": {"choices": ["a", "b"]},
        _FORCE: {"action": "store_true"},
        "--fast": {"dest": "fast", "action": "store_true", "default": None},
        "--no-fast": {"dest": "fast", "action": "store_false"},
        "--target": {"action": "append"},
    }
    assert _input_drift(Sample, parser_for(options), SPECIALIST_MCP_ONLY, frozenset()) == []

    change(options)
    drift = _input_drift(
        Sample, parser_for(options), SPECIALIST_MCP_ONLY | set(mcp_only), frozenset(cli_only)
    )

    assert any(line.startswith(f"{drifted}:") for line in drift), drift


# One representative MCP argument set per built-in endpoint.
_MCP_ARGUMENTS: dict[str, dict[str, Any]] = {
    "sim": {
        "target": "t",
        "test": ["a", "b+v"],
        "seed": 7,
        "mode": "simulate",
        "coverage": True,
        "no_waivers": True,
        "trace": True,
        "no_kill": True,
        "timeout_ms": 5,
    },
    "lint": {"target": "t", "scope": "a.sv,b.sv", "dry_run": True},
    "synth": {
        "target": "t",
        "baseline": "main",
        "flatten": False,
        "generic_abc_before_mapping": False,
        "repair_setup": False,
        "repair_hold": False,
        "gate_cloning": False,
        "utilization_pct": 40,
        "placement_density": 0.5,
        "abc_delay_ps": 3,
    },
    "fpga": {"target": "t", "baseline": "main", "no_cache": True, "ppa_profile": "compact"},
    "mutation": {"target": "t", "scope": "a.sv", "count": "AUTO", "min_detected": 1, "seed": 2},
    "reviewer": {
        "scope": "a.v",
        "category": "rtl",
        "focus": "bugs",
        "steer": ["one"],
        "fail_on": "major",
        "recheck": "evidence.json",
        "waive": [["F1", "-why"]],
    },
    "coverage_analyst": {"record": "coverage.json", "instruction": "-summarize"},
}


@pytest.mark.parametrize("info", BUILTIN_ENDPOINTS, ids=lambda info: info.name)
def test_mcp_input_builds_the_request_its_cli_parse_built(info, tmp_path, monkeypatch):
    """The typed input reaches the endpoint as the request the CLI argv used to build."""
    from booley.flows.builtin_cli import prepare_request
    from booley.flows.cli_selection import CliInvocation
    from booley.flows.endpoint_cli import apply_environment
    from booley.mcp import builtin_call

    monkeypatch.delenv("BOOLEY_SLUG", raising=False)
    arguments = {**_MCP_ARGUMENTS[info.name], "work_dir": str(tmp_path)}
    app = mcp_runner_fake.dispatcher(monkeypatch, tmp_path)
    calls = mcp_runner_fake.install(monkeypatch)
    mcp_runner_fake.call(app, info.name, arguments)
    command = calls[0].cmd
    endpoint = endpoint_class(info)()
    argv = _endpoint_dispatch.params_to_argv(arguments, flow_negative_flags(endpoint))
    invocation = CliInvocation(transport=True)

    child, actual = builtin_call.prepare_call(command[3:])

    assert child.name == info.name
    if info.kind == "flow":
        assert actual == prepare_request(endpoint, argv, invocation)[0]
        return
    endpoint._cli_invocation = invocation
    transcript = command[command.index("--transcript-dir") :]
    expected = endpoint.parse_args([*argv, *transcript])
    apply_environment(actual, child.endpoint_kind)
    if info.name == "coverage_analyst":
        expected.record = str(expected.record)  # the model carries a string
    assert vars(actual) == vars(expected)


@pytest.mark.parametrize(
    ("name", "text", "printed"),
    [
        ("sim", '{"dry_run":true,"target":"smoke"}', "1 pending work item"),
        (
            "reviewer",
            '{"category":"rtl","dry_run":true,"focus":"bugs","scope":"fifo.sv"}',
            "reviewer dry-run: rtl/bugs",
        ),
    ],
)
def test_builtin_call_runs_the_endpoint_in_this_process(
    name, text, printed, tmp_path, monkeypatch, capsys
):
    """The child's entry runs a Flow and a Specialist in preview."""
    from booley.mcp import builtin_call

    write_sim_preview_project(tmp_path, {"smoke": []})
    # The Reviewer isolates the RTL sources a core declares.
    (tmp_path / "fifo.sv").write_bytes(b"module fifo; endmodule\n")
    (tmp_path / "fifo.core").write_bytes(
        b"CAPI=2:\nname: ::fifo:0\nfilesets:\n  rtl:\n    files: [fifo.sv]\n"
        b"    file_type: systemVerilogSource\ntargets:\n  default: {filesets: [rtl]}\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")  # the child runs inside a Sandbox
    monkeypatch.delenv("BOOLEY_SLUG", raising=False)
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(tmp_path / "rt"))
    exit_code = builtin_call.main([name, "--mcp-input", text])

    assert exit_code == 0
    assert printed in capsys.readouterr().out
