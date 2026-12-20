"""Public Specialist transport, visibility, and timeout regression contracts."""

import argparse
import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal
from unittest.mock import Mock

import pytest
from mcp.types import CallToolResult
from pydantic import BaseModel

from booley.core.boundary import parse_positive_int_arg
from booley.core.models import AgentResult
from booley.flows.endpoint_cli import human_endpoint_parser
from booley.flows.mutation.flow import MutationFlow
from booley.harness import booley as cli
from booley.mcp import _bootstrap
from booley.mcp.base import McpToolResult
from booley.mcp.flow_adapter import flow_schema
from booley.mcp.registry import BUILTIN_ENDPOINTS, McpToolInfo
from booley.specialists.specialist import Specialist
from tests.adapter_call_support import adapter_call
from tests.builtin_source_guard import forbid_builtin_source_parsing
from tests.harness.booley_cli_support import endpoint_class


@pytest.fixture(autouse=True)
def _outside_any_job(monkeypatch):
    """CLI dispatch tests never record a Standalone Job into a real Project (e.g. inside a Sandbox)."""
    for name in ("BOOLEY_DIR", "BOOLEY_RUN_ID", "_BOOLEY_CLI_INVOCATION_ORIGIN"):
        monkeypatch.delenv(name, raising=False)


class ProjectSpecialist(Specialist):
    """Migrated Project subclass consuming the shared seconds accessor."""

    name = "project_review"
    description = "Project review fixture"
    default_timeout = 9
    min_timeout = 0
    verdict = 0

    def _build_prompt(self) -> str:
        return "inspect"

    def _interpret_output(self, output: str, structured: dict | None) -> McpToolResult:
        return McpToolResult(
            exit_code=self.verdict,
            report_text="inspection complete",
            detail={"duration": self.timeout_seconds()},
        )


def command(argv):
    # The handlers below take the parsed command and the Project root directly; the public
    # entry point also resolves the Project from the working directory and admits the run.
    parser = cli._build_parser()
    return cli._normalize_args(parser, parser.parse_args(argv))  # no public parse-only entry


def specialist_command(argv, root):
    """Run the ``booley specialist`` handler on *root* with its arguments parsed as the CLI does."""
    # The handler: the public entry point would also resolve the Project from the cwd.
    return cli._cmd_specialist(command(["specialist", *argv]), root)


def register_project_specialist(data):
    directory = data / "config" / "mcp_tools"
    directory.mkdir()
    (directory / "project_review.py").write_text(
        'class ProjectReview(Specialist):\n    name = "project_review"\n'
        '    description = "Project review fixture"\n'
    )


@pytest.fixture
def sandbox(monkeypatch):
    monkeypatch.setattr(
        "booley.runtime.runtime_context.container_only_error", lambda _command: None
    )
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.delenv("BOOLEY_RUNTIME_DIR", raising=False)


@pytest.mark.parametrize("separator", [[], ["--"]])
@pytest.mark.parametrize("verdict", [0, 1, 2])
def test_dispatch_preserves_arguments_and_exit(tmp_path, monkeypatch, separator, verdict):
    from booley.mcp import registry

    info = McpToolInfo(
        name="project_review", path="fixture.py", description="fixture", kind="specialist"
    )
    monkeypatch.setattr(registry, "discover_mcp_tools", lambda **_kwargs: [info])
    endpoint = Mock()
    endpoint.main.return_value = verdict
    # The CLI imports Project Python by path; a stub endpoint stands in for that import.
    monkeypatch.setattr(cli, "_load_mcp_tool_class", lambda _info: lambda: endpoint)
    monkeypatch.setenv("BOOLEY_TICKET_FILE", str(tmp_path / "ticket.md"))
    assert (
        specialist_command(["project_review", *separator, "--instruction", "two words"], tmp_path)
        == verdict
    )
    endpoint.main.assert_called_once_with(["--instruction", "two words"])


def test_listing_filters_disabled_and_discovers_project_specialist(tmp_path, monkeypatch, capsys):
    forbid_builtin_source_parsing(monkeypatch)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    directory = tmp_path / ".booley"
    (directory / "config" / "mcp_tools").mkdir(parents=True)
    (directory / "config" / "booley.toml").write_text("[specialists.reviewer]\nenabled = false\n")
    (directory / "config" / "mcp_tools/project_review.py").write_text(
        'from booley.specialists.specialist import Specialist\nclass ProjectReview(Specialist):\n    name = "project_review"\n    description = "Project fixture"\n'
    )
    assert specialist_command([], tmp_path) == 0
    output = capsys.readouterr().out
    assert "project_review" in output
    assert "coverage_analyst" in output
    assert "mutation" not in output  # a built-in Flow, not a Specialist
    assert "reviewer" not in output
    assert output.index("coverage_analyst") < output.index("project_review")


@pytest.mark.parametrize(
    ("route", "name", "suggestion"),
    [("specialist", "sim", "booley flow sim"), ("flow", "reviewer", "booley specialist reviewer")],
)
def test_wrong_kind_suggests_canonical_command(
    tmp_path, capsys, route, name, suggestion, monkeypatch
):
    forbid_builtin_source_parsing(monkeypatch)
    # The route handlers are private; the CLI has no public per-route entry (see command()).
    handler = cli._cmd_specialist if route == "specialist" else cli._cmd_flow
    assert handler(command([route, name]), tmp_path) == 2
    assert suggestion in capsys.readouterr().err


@pytest.mark.parametrize("name", ["unknown", "missing_specialist"])
def test_unknown_or_hidden_never_loads(tmp_path, monkeypatch, name, capsys):
    loader = Mock()
    # The loader is the import of Project Python: the test is that it is never reached.
    monkeypatch.setattr(cli, "_load_mcp_tool_class", loader)
    assert specialist_command([name], tmp_path) == 2
    assert "booley specialist" in capsys.readouterr().err
    loader.assert_not_called()


def test_host_refusal_precedes_reports_and_admission(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "booley.runtime.runtime_context.container_only_error",
        lambda command: f"use booley session enter -- {command}",
    )
    endpoint = adapter_call(ProjectSpecialist())
    # The test is that neither hook is reached before the host refusal.
    for hook in ["_invoke_agent", "write_report"]:
        monkeypatch.setattr(endpoint, hook, Mock(side_effect=AssertionError(hook)))
    result = endpoint.execute_cli(["--work-dir", str(tmp_path)])
    assert result.exit_code == 2
    assert "booley session enter -- booley specialist project_review" in result.outcome.report_text
    assert not list(tmp_path.iterdir())


def test_unusable_report_dir_is_refused_before_the_specialist_runs(tmp_path, sandbox, capsys):
    afile = tmp_path / "afile"
    afile.write_bytes(b"")
    endpoint = adapter_call(ProjectSpecialist())
    for hook in ["_invoke_agent", "write_report"]:
        setattr(endpoint, hook, Mock(side_effect=AssertionError(hook)))

    with pytest.raises(SystemExit) as exit_info:
        endpoint.main(["--work-dir", str(tmp_path), "--report-dir", str(afile / "sub")])

    errors = [line for line in capsys.readouterr().err.splitlines() if "error:" in line]
    assert exit_info.value.code == 2
    assert len(errors) == 1
    assert "argument --report-dir:" in errors[0]
    assert str(afile / "sub") in errors[0]


def test_module_gate_rejects_disabled_specialist(tmp_path, sandbox, capsys):
    data = tmp_path / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    register_project_specialist(data)
    (data / "config" / "booley.toml").write_text("[specialists.project_review]\nenabled = false\n")
    endpoint = adapter_call(ProjectSpecialist())
    assert endpoint.main(["--work-dir", str(tmp_path)]) == 2
    output = capsys.readouterr()
    assert "is disabled" in output.out + output.err


def test_module_gate_reports_retirement_before_admission(tmp_path, sandbox, capsys):
    data = tmp_path / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    (data / "config" / "booley.toml").write_text("[mcp_tools.project_review]\nenabled = false\n")
    endpoint = adapter_call(ProjectSpecialist())

    assert endpoint.main(["--work-dir", str(tmp_path)]) == 2
    output = capsys.readouterr()
    assert "[specialists.*]" in output.out + output.err


def test_reviewer_gate_rejects_misspelled_setting_before_admission(tmp_path, sandbox, capsys):
    from booley.specialists.reviewer import ReviewerSpecialist

    data = tmp_path / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    (data / "config" / "booley.toml").write_text("[specialists.reveiwer]\nenabled = false\n")
    endpoint = adapter_call(ReviewerSpecialist())

    assert (
        endpoint.main(
            [
                "--work-dir",
                str(tmp_path),
                "--scope",
                ".",
                "--category",
                "rtl",
                "--focus",
                "correctness",
            ]
        )
        == 2
    )
    output = capsys.readouterr()
    assert "reveiwer" in output.out + output.err


@pytest.mark.parametrize("selection", ["checkout_snapshot", "subdirectory"])
def test_disabled_gate_uses_selected_project_config(
    tmp_path, monkeypatch, sandbox, selection, capsys
):
    root = tmp_path / "checkout"
    root.mkdir()
    data = root / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    register_project_specialist(data)
    (data / "config" / "booley.toml").write_text("[specialists.project_review]\nenabled = false\n")
    if selection == "checkout_snapshot":
        session_data = tmp_path / "session_data"
        session_data.mkdir()
        (session_data / "booley.toml").write_text("[specialists.project_review]\nenabled = true\n")
        monkeypatch.setenv("BOOLEY_DIR", str(session_data))
    else:
        root = root / "rtl"
        root.mkdir()
    endpoint = adapter_call(ProjectSpecialist())
    assert endpoint.main(["--work-dir", str(root)]) == 2
    output = capsys.readouterr()
    assert "is disabled" in output.out + output.err


def test_listing_resolves_booley_directory_override(tmp_path, monkeypatch, capsys):
    data = tmp_path / "project_data"
    (data / "config" / "mcp_tools").mkdir(parents=True)
    (data / "config" / "booley.toml").write_text("[specialists.reviewer]\nenabled = false\n")
    (data / "config" / "mcp_tools/project_review.py").write_text(
        'from booley.specialists.specialist import Specialist\nclass ProjectReview(Specialist):\n    name = "project_review"\n    description = "Project fixture"\n'
    )
    monkeypatch.setenv("BOOLEY_DIR", str(data))
    assert specialist_command([], tmp_path) == 0
    output = capsys.readouterr().out
    assert "project_review" in output
    assert "reviewer" not in output


@pytest.mark.parametrize("value", ["0", "-1", "1.5"])
def test_positive_milliseconds(value, capsys):
    with pytest.raises(SystemExit) as error:
        adapter_call(ProjectSpecialist()).parse_args(["--timeout-ms", value])
    assert error.value.code == 2
    assert "must be a positive integer" in capsys.readouterr().err


def test_human_timeout_uses_seconds_and_preserves_no_abbreviations():
    endpoint = ProjectSpecialist()
    endpoint.parse_args(["--timeout", "1001"])
    assert endpoint.args.timeout_ms == 1001000
    with pytest.raises(SystemExit) as error:
        endpoint.parse_args(["--time", "1001"])
    assert error.value.code == 2


def test_project_params_round_up_without_a_floor(tmp_path):
    endpoint = adapter_call(ProjectSpecialist())
    endpoint.parse_args(["--work-dir", str(tmp_path), "--timeout-ms", "1001"])
    # Each timeout check below is the only test of the rounding at its call site; the public
    # path would need a full agent run.
    assert endpoint._agent_call_params().timeout_seconds == 2
    assert endpoint.args.timeout_ms == 1001
    assert ProjectSpecialist().parse_args([]).timeout_ms == 9000


@pytest.mark.parametrize("milliseconds,expected", [(450000, 3), (1500000, 10)])
def test_mutation_auto_count_uses_converted_seconds(tmp_path, monkeypatch, milliseconds, expected):
    endpoint = MutationFlow()
    # _args and _resolve_count: the auto count is computed deep inside a Flow run.
    endpoint._args = argparse.Namespace(count="auto", timeout_ms=milliseconds, work_dir=tmp_path)
    monkeypatch.setattr(
        "booley.flows.mutation.flow.compute_source_size_budget",
        lambda *_args: {"formula_count": 100},
    )
    monkeypatch.setattr(endpoint, "emit_progress", Mock())
    # The conversion lives in this step of a Flow run; a public run needs real simulation.
    assert endpoint._resolve_count([], tmp_path)[0] == expected


@pytest.mark.parametrize("verdict", [0, 1, 2])
def test_real_public_and_module_execution_preserve_reports(
    tmp_path, monkeypatch, sandbox, verdict
):
    """Use real endpoint machinery, with only the model and discovery stubbed."""
    from booley.mcp import registry

    info = McpToolInfo(
        name=ProjectSpecialist.name, path="fixture.py", description="fixture", kind="specialist"
    )
    monkeypatch.setattr(registry, "discover_mcp_tools", lambda **_kwargs: [info])
    # The CLI imports Project Python by path; the fixture class stands in for that import.
    monkeypatch.setattr(cli, "_load_mcp_tool_class", lambda _info: ProjectSpecialist)
    monkeypatch.setattr(ProjectSpecialist, "verdict", verdict)
    calls = []

    def model(_self, params):
        calls.append(params)
        return AgentResult(output="inspection complete")

    # Replaced so no Agent CLI runs; the rest of the endpoint machinery is real.
    monkeypatch.setattr(ProjectSpecialist, "_invoke_agent", model)
    project_data = tmp_path / ".booley"
    project_data.mkdir()
    argv = ["-C", str(tmp_path)]
    assert specialist_command([ProjectSpecialist.name, *argv], tmp_path) == verdict
    endpoint = ProjectSpecialist()
    monkeypatch.setattr("sys.argv", ["booley.specialists.project_review", *argv])
    with pytest.raises(SystemExit) as exited:
        endpoint.cli()
    assert exited.value.code == verdict

    invoke_mcp(tmp_path, verdict)
    assert [params.timeout_seconds for params in calls] == [9, 9, 9]
    reports = list((project_data / "build" / "mcp-tool-reports").rglob("report.json"))
    assert len(reports) == 3
    payloads = [json.loads(path.read_text()) for path in reports]
    assert all(payload["exit_code"] == verdict for payload in payloads)
    assert all(payload["detail"] == {"duration": 9} for payload in payloads)


@pytest.mark.parametrize("name", ["reviewer", "coverage_analyst"])
def test_endpoint_help_is_allowed_on_host(tmp_path, capsys, name):
    from booley.flows.endpoint_cli import human_endpoint_parser

    with pytest.raises(SystemExit) as error:
        specialist_command([name, "--help"], tmp_path)
    assert error.value.code == 0
    output = " ".join(capsys.readouterr().out.split())
    for flag in ["--project", "--report-dir", "--timeout"]:
        assert flag in output
    assert "--max-turns" not in output
    assert "minimum 10m (600s)" in output
    assert "--diagnostic" not in output
    assert "--work-dir" not in output
    assert "--timeout-ms" not in output
    assert "minimum " not in human_endpoint_parser(ProjectSpecialist()).format_help()


def test_specialists_have_no_model_or_turn_flag_or_schema_field(capsys):
    """`[models]` alone picks a Specialist's model, and no Specialist caps its turns."""
    from booley.mcp.registry import discover_mcp_inventory
    from booley.mcp.schema_extractor import SPECIALIST_CLI_ONLY_DESTS

    # Loading the class is what the CLI does after discovery; the loader is not public.
    specialists = [
        cli._load_mcp_tool_class(info)
        for info in discover_mcp_inventory()
        if info.kind == "specialist"
    ]
    assert {"reviewer", "coverage_analyst"} == {
        s.name for s in specialists if s.name != "project_review"
    }
    assert "mutation_tester" not in {s.name for s in specialists}
    for specialist in specialists:
        endpoint = specialist()
        required = ["--record", "coverage.json"] if specialist.name == "coverage_analyst" else []
        for flag, value in (("--model", "heavy"), ("--max-turns", "5")):
            with pytest.raises(SystemExit):
                endpoint.parse_args([*required, flag, value])
            assert f"unrecognized arguments: {flag}" in capsys.readouterr().err, specialist.name
        assert {"model", "max_turns"}.isdisjoint(flow_schema(endpoint)["properties"])
    assert "model" not in SPECIALIST_CLI_ONLY_DESTS


def test_empty_registry_and_load_failure(tmp_path, monkeypatch, capsys):
    from booley.mcp import registry

    monkeypatch.setattr(registry, "discover_mcp_tools", lambda **_kwargs: [])
    assert specialist_command([], tmp_path) == 0
    assert "none discovered" in capsys.readouterr().out
    info = McpToolInfo(name="broken", path="broken.py", description="", kind="specialist")
    monkeypatch.setattr(registry, "discover_mcp_tools", lambda **_kwargs: [info])

    def broken(_info):
        raise ImportError("missing dependency")

    # Replaced to make the Project import fail the way a missing dependency does.
    monkeypatch.setattr(cli, "_load_mcp_tool_class", broken)
    assert specialist_command(["broken"], tmp_path) == 2
    assert "missing dependency" in capsys.readouterr().err


def test_reviewer_review_call_rounds_up(tmp_path, monkeypatch):
    from booley.specialists.reviewer import ReviewerSpecialist

    endpoint = adapter_call(ReviewerSpecialist())
    endpoint.parse_args(
        [
            "--category",
            "rtl",
            "--focus",
            "bugs",
            "--scope",
            "rtl",
            "--work-dir",
            str(tmp_path),
            "--timeout-ms",
            "600001",  # just above the reviewer's 10-minute minimum, which a lower value would meet
        ]
    )
    # The review's prompts are not under test; only the timeout the call carries is.
    for hook in ["_build_prompt", "_build_system_prompt"]:
        monkeypatch.setattr(endpoint, hook, lambda *_args, **_kwargs: "fixture")
    # The rounding at this call site; a public review run needs a full agent run.
    assert endpoint._single_review_params("bugs").timeout_seconds == 601


@pytest.mark.parametrize("route", ["flow", "specialist"])
def test_top_level_invalid_duration_is_rejected(tmp_path, route):
    name = "lint" if route == "flow" else "reviewer"
    args = (
        ["--target", "lint"]
        if route == "flow"
        else ["--category", "rtl", "--focus", "bugs", "--scope", "rtl"]
    )
    # The route handlers are private; the CLI has no public per-route entry (see command()).
    handler = cli._cmd_flow if route == "flow" else cli._cmd_specialist
    with pytest.raises(SystemExit) as error:
        handler(command([route, name, *args, "--timeout", "1.5"]), tmp_path)
    assert error.value.code == 2


def test_coverage_provider_preserves_minimum_and_rounding(tmp_path):
    from booley.specialists.coverage_analyst import CoverageAnalystSpecialist

    endpoint = adapter_call(CoverageAnalystSpecialist())
    endpoint.parse_args(["--record", "coverage.json", "--timeout-ms", "1001"])
    # The coverage call's timeout rounding has no public path short of a full agent run.
    params = endpoint._coverage_agent_params(
        "fixture", tmp_path, tmp_path / "coverage.json", tmp_path / "audit.json"
    )
    assert params.timeout_seconds == endpoint.min_timeout
    endpoint.args.timeout_ms = endpoint.min_timeout * 1000 + 1
    # Second check of the same call site, above the minimum.
    params = endpoint._coverage_agent_params(
        "fixture", tmp_path, tmp_path / "coverage.json", tmp_path / "audit.json"
    )
    assert params.timeout_seconds == endpoint.min_timeout + 1


def test_builtin_specialist_defaults_stay_seconds_for_watchdogs():
    from booley.specialists.coverage_analyst import CoverageAnalystSpecialist
    from booley.specialists.reviewer import ReviewerSpecialist

    for cls, argv in [
        (ReviewerSpecialist, ["--category", "rtl", "--focus", "bugs", "--scope", "rtl"]),
        (CoverageAnalystSpecialist, ["--record", "coverage.json"]),
    ]:
        endpoint = cls()
        endpoint.parse_args(argv)
        assert endpoint.args.timeout_ms == endpoint.default_timeout * 1000
        assert endpoint.timeout_seconds() == endpoint.default_timeout
        assert 0 < endpoint.default_timeout < 10000


def invoke_mcp(tmp_path, verdict):
    async def dispatch(_name, arguments, _source, _checkout, _agent):
        assert arguments == {"work_dir": str(tmp_path)}
        assert (
            adapter_call(ProjectSpecialist()).main(["--work-dir", arguments["work_dir"]])
            == verdict
        )
        return CallToolResult(content=[])

    tools = _bootstrap.register_tools(
        [
            {
                "name": ProjectSpecialist.name,
                "description": "fixture",
                "schema": flow_schema(ProjectSpecialist()),
            }
        ],
        on_discovery_error=lambda _error: None,
    )
    asyncio.run(
        _bootstrap.call_registered_tool(
            tools, ProjectSpecialist.name, {"work_dir": str(tmp_path)}, dispatch=dispatch
        )
    )


@pytest.mark.parametrize("alias", ["--work-dir", "--timeout-ms", "--max-turns"])
def test_removed_specialist_aliases_are_usage_errors(tmp_path, capsys, alias):
    with pytest.raises(SystemExit) as error:
        ProjectSpecialist().parse_args([alias, str(tmp_path)])
    assert error.value.code == 2
    assert f"unrecognized arguments: {alias}" in capsys.readouterr().err


# A Specialist's MCP input model and its `booley specialist` options must describe the
# same inputs, apart from the names listed as belonging to one side.
MCP_ONLY = frozenset({"work_dir", "wait_seconds"})
CLI_ONLY = frozenset({"report_dir", "transcript_dir", "timeout", "project"})
# The Reviewer CLI accepts --instruction; its MCP schema has never exposed it.
EXTRA_CLI_ONLY = {"reviewer": frozenset({"instruction"})}

_JSON_TYPES: dict[object, dict[str, Any]] = {
    None: {"type": "string"},
    str: {"type": "string"},
    Path: {"type": "string"},
    int: {"type": "integer"},
    float: {"type": "number"},
    parse_positive_int_arg: {"type": "integer", "minimum": 1},
}


def _option_shape(action: argparse.Action) -> dict[str, Any] | None:
    """The JSON shape *action* accepts, or None for one this contract cannot judge."""
    if action.nargs == 0:
        # Only an off-by-default switch is a JSON boolean; other valueless actions are not.
        if not isinstance(action, argparse._StoreTrueAction) or action.default is not False:
            return None
        return {"type": "boolean", "default": False}
    if action.type not in _JSON_TYPES or not isinstance(action.nargs, int | None):
        return None
    shape = dict(_JSON_TYPES[action.type])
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


def _input_drift(
    schema: dict[str, Any],
    parser: argparse.ArgumentParser,
    mcp_only: frozenset[str],
    cli_only: frozenset[str],
) -> list[str]:
    """Every disagreement between an input model's *schema* and the options of *parser*."""
    options = {
        flag.removeprefix("--").replace("-", "_"): action
        for flag, action in parser._option_string_actions.items()
        if flag.startswith("--") and flag != "--help"
    }
    fields = schema["properties"]
    drift = [f"{name}: stale MCP-only" for name in mcp_only - (fields.keys() - options.keys())]
    drift += [f"{name}: stale CLI-only" for name in cli_only - (options.keys() - fields.keys())]
    drift += [f"{name}: model only" for name in fields.keys() - options.keys() - mcp_only]
    drift += [f"{name}: CLI only" for name in options.keys() - fields.keys() - cli_only]
    drift += [
        f"{action.dest}: no long flag"
        for action in parser._actions
        if not any(flag.startswith("--") for flag in action.option_strings)
    ]
    for name in fields.keys() & options.keys():
        field = {key: value for key, value in fields[name].items() if key != "description"}
        if field != _option_shape(options[name]):
            drift.append(f"{name}: {field} differs from the option")
        if (name in schema.get("required", [])) != options[name].required:
            drift.append(f"{name}: required-ness differs")
    return drift


@pytest.mark.parametrize(
    "info",
    [info for info in BUILTIN_ENDPOINTS if info.kind == "specialist"],
    ids=lambda info: info.name,
)
def test_builtin_specialist_input_matches_cli_options(info):
    from booley.mcp.input_models import input_schema
    from booley.mcp.registry import builtin_input_model

    specialist = endpoint_class(info)
    model = builtin_input_model(specialist)
    assert model is not None
    cli_only = CLI_ONLY | EXTRA_CLI_ONLY.get(info.name, frozenset())

    parser = human_endpoint_parser(specialist())

    assert _input_drift(input_schema(model), parser, MCP_ONLY, cli_only) == []


_Options = dict[str, dict[str, Any]]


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
            lambda o: o["--force"].update(action="store_const", const="yes", default=False),
            (),
            (),
            "force",
            id="store-const",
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
    from booley.mcp.input_models import input_schema

    class Sample(BaseModel):
        label: str = ""
        mode: Literal["a", "b"] | None = None
        force: bool = False

    def parser_for(options: _Options) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser()
        for flag, settings in options.items():
            parser.add_argument(flag, **settings)
        return parser

    options: _Options = {
        "--label": {"default": ""},
        "--mode": {"choices": ["a", "b"]},
        "--force": {"action": "store_true"},
    }
    schema = input_schema(Sample)
    assert _input_drift(schema, parser_for(options), MCP_ONLY, frozenset()) == []

    change(options)
    drift = _input_drift(
        schema, parser_for(options), MCP_ONLY | set(mcp_only), frozenset(cli_only)
    )

    assert any(line.startswith(f"{drifted}:") for line in drift), drift
