"""Human vocabulary, checkout routing, and transport isolation contracts."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pytest

from booley.flows.builtin_cli import build_cli_parser, build_parser, parse_request
from booley.flows.cli_arguments import add_timeout_args
from booley.flows.cli_selection import (
    INVOCATION_ORIGIN_ENV,
    CliInvocation,
    Duration,
    normalize_endpoint_args,
    parse_duration,
    resolve_selection,
)
from booley.flows.endpoint_cli import human_endpoint_parser
from booley.flows.lint.flow import LintFlow
from booley.harness import booley as cli
from booley.harness.endpoint_help import tail_project_selections
from booley.mcp.base import McpTool
from booley.mcp.flow_adapter import flow_schema
from booley.mcp.registry import discover_mcp_tools
from booley.runtime.booley_dir import resolve_booley_dir
from booley.runtime.project_discovery import discover_project_root
from booley.runtime.runtime_context import RuntimeLocation
from booley.specialists.reviewer import ReviewerSpecialist
from tests.fusesoc_test_support import write_core
from tests.harness.booley_cli_support import (
    actions,
    endpoint_class,
    record_dispatch,
    root_parser,
    routes,
    run_booley,
)
from tests.sandbox_venue_fake import place
from tests.subprocess_budget import run_bounded_child


@pytest.fixture
def projects(tmp_path, monkeypatch):
    monkeypatch.delenv("RTL_PROJECT_ROOT", raising=False)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.delenv(INVOCATION_ORIGIN_ENV, raising=False)
    # Dispatch in the Sandbox would otherwise write the default proxy into os.environ.
    monkeypatch.setenv("BOOLEY_EGRESS", "unproxied")
    roots = []
    for name in ("a", "b"):
        root = tmp_path / name
        root.mkdir()
        run_bounded_child(["git", "init", "-q", str(root)], check=True)
        (root / ".booley").mkdir()
        (root / "rtl").mkdir()
        roots.append(root)
    monkeypatch.chdir(roots[0])
    return roots


@pytest.mark.parametrize(
    "value, milliseconds",
    [
        ("90", 90000),
        ("90s", 90000),
        ("30m", 1800000),
        ("2h", 7200000),
        ("1h30m", 5400000),
        ("1m30s", 90000),
        ("1m0s", 60000),
        ("999999999999999999999h", 999999999999999999999 * 3600000),
    ],
)
def test_duration_grammar(value, milliseconds):
    assert parse_duration(value) == Duration(milliseconds)


@pytest.mark.parametrize(
    "value",
    [
        *("", "0", "0h0m0s", "-1", "+1", "1.5", "1ms", "NaN", "inf"),
        *(" 1s", "1s ", "1h 2m", "1m1h", "1s1s", "1H", "s", "1h2", "1" * 4097),
    ],
)
def test_invalid_duration(value):
    with pytest.raises(argparse.ArgumentTypeError):
        parse_duration(value)


def option_actions(parser):
    return {option: action for action in actions(parser) for option in action.option_strings}


def test_feedback_help_explains_checkout_context_and_shared_storage(capsys):
    parsers = dict(routes(root_parser()))
    feedback_routes = [route for route in parsers if route and route[0] == "feedback"]
    assert ("feedback",) in feedback_routes

    for route in feedback_routes:
        with pytest.raises(SystemExit) as exit_info:
            parsers[route].parse_args(["--help"])
        assert exit_info.value.code == 0
        help_text = " ".join(capsys.readouterr().out.split())
        assert help_text.count("does not move the shared Project Findings Log") == 2
        assert "checkout for feedback context" in help_text
        if route == ("feedback",):
            assert "worktrees share one Findings Log" in help_text
            assert "configured names and redaction settings" in help_text
            assert "booley.toml in the feedback storage directory" in help_text
            assert "BOOLEY_DIR" in help_text
            assert "may find a separate log" in help_text
            assert "Git's shared metadata directory" in help_text
            assert "regardless of BOOLEY_DIR" in help_text

    for route in ((), ("doctor",)):
        help_text = " ".join(parsers[route].format_help().split())
        assert "Select the Project Root (default: discover from cwd)" in help_text
        assert "shared Project Findings Log" not in help_text


def assert_controls(parser, *, timeout=False):
    controls = option_actions(parser)
    assert not {"--directory", "--time-limit"} & controls.keys()
    assert {"-C", "--project"} <= controls.keys()
    for option in ("--project-root", "--work-dir", "--timeout-ms"):
        if option in controls:
            assert controls[option].help == argparse.SUPPRESS
        assert option not in parser.format_help()
    # A shared destination must not acquire another visible spelling.
    shared = {controls["--project"].dest, "timeout_ms", "dry_run", "verbose", "json"}
    approved = {"-C", "--project", "--project-root", "-p", "--work-dir"} | {
        "--timeout",
        "--timeout-ms",
        "--dry-run",
        "-v",
        "--verbose",
        "--json",
    }
    for action in actions(parser):
        if action.dest in shared:
            assert set(action.option_strings) <= approved
    if timeout:
        assert controls["--timeout"].type is parse_duration


def test_recursive_command_inventory():
    # A gated command is absent from the flag-off parser, so build it with every flag on.
    found = list(routes(root_parser(frozenset(cli.GATED_COMMANDS.values()))))
    top = {route[0] for route, _ in found if len(route) == 1}
    assert top == cli.COMMAND_PROJECT_BINDINGS.keys()
    for route, parser in found:
        if route and (cli.COMMAND_PROJECT_BINDINGS[route[0]] is cli.ProjectBinding.INDEPENDENT):
            assert "--project" not in option_actions(parser)
        else:
            assert_controls(parser)
    # New nested routes require an explicit ownership/compatibility decision.
    nested = {
        "session": {"up", "enter", "pair", "down", "status", "validate", "prepare", "refresh"},
        "cleanup": {"prepare", "preview", "apply"},
        "upgrade": {"status", "acknowledge"},
        "worktree": {"prepare"},
        "feedback": {"add", "friction", "say", "win", "triage", "filed"}
        | {"list", "report", "export", "redact"},
    }
    actual = {route for route, _ in found if len(route) > 1 and route[0] in nested}
    expected = {
        (owner, operation) for owner, operations in nested.items() for operation in operations
    }
    assert actual == expected


def test_detached_endpoint_inventory():
    for info in discover_mcp_tools():
        if info.kind not in {"flow", "specialist"}:
            continue
        endpoint = endpoint_class(info)()
        if info.kind == "flow":
            parser = build_parser(endpoint, human=True)
        else:
            parser = human_endpoint_parser(endpoint)
        assert_controls(parser, timeout=True)


SELECTORS = "multiple Project selectors are not supported"


@pytest.mark.parametrize(
    "argv, diagnostic",
    [
        (["-C", ".", "targets", "-C", "../b"], SELECTORS),
        (["targets", "-C", ".", "-C", "../b"], SELECTORS),
        (["session", "-C", ".", "down", "-p", "../b"], SELECTORS),
        (["doctor", "--project-root", ".", "--project", "../b"], SELECTORS),
        (["flow", "-C", ".", "lint", "-C", "../b"], SELECTORS),
        (["flow", "lint", "--project=.", "--work-dir", "../b"], SELECTORS),
        (["-C", ".", "bootstrap"], "--project is unsupported for bootstrap"),
        (["-C", ".", "run"], "`booley run` is not available"),
        (["-C", ".", "board"], "`booley board` is not available"),
    ],
)
def test_project_conflicts_and_exclusions(projects, argv, diagnostic, monkeypatch, capsys):
    assert run_booley(monkeypatch, *argv) == 2
    assert diagnostic in capsys.readouterr().err


def test_discovery_precedence_and_literal_aliases(projects, monkeypatch):
    a, b = projects
    monkeypatch.setenv("RTL_PROJECT_ROOT", str(a))
    resolve_booley_dir(start=a)  # warms the cache that a selection must drop
    assert resolve_booley_dir(start=resolve_selection(b / "rtl")) == b / ".booley"
    assert resolve_selection(b / "rtl", legacy=True) == b / "rtl"
    assert discover_project_root(b / "rtl") == a


SELECTED_TAILS = [
    ["-C", "../b", "--target", "demo"],
    ["--target", "demo", "--project=../b"],
    ["--", "--target", "demo", "-C../b"],
    ["--timeout", "5s", "--target", "demo", "-C", "../b"],
    ["-q", "-C", "../b", "--target", "demo"],
    ["-qC../b", "--target", "demo"],
]


def _lint_nope(tail):
    return ["flow", "lint", *("nope" if word == "demo" else word for word in tail)]


@pytest.mark.parametrize(
    "argv",
    [
        ["-C", "../b", "targets", "--json"],
        ["targets", "--project", "../b", "--json"],
        ["-C", "../b", "flow", "lint", "--target", "nope"],
        *map(_lint_nope, SELECTED_TAILS),
    ],
)
def test_real_handlers_run_in_the_selected_checkout(projects, monkeypatch, capsys, argv):
    a, b = projects
    write_core(b / "rtl")
    # Dispatch refuses retired config, so guarding the unselected checkout fails the run.
    (a / ".booley/booley.toml").write_bytes(b"[jobs]\nmax_heavy = 2\n")
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    code = run_booley(monkeypatch, *argv)
    captured = capsys.readouterr()
    if "targets" in argv:
        assert code == 0, captured.err
        assert "::demo_core:0" in captured.out
        return
    # The run stops at Target selection, before any EDA tool, and reports there.
    assert code == 2
    assert "Unknown target 'nope'" in captured.err
    assert (b / ".booley/flow-reports/lint").is_dir()
    assert not (a / ".booley/flow-reports").exists()


@pytest.mark.parametrize(
    "argv, selected, notices",
    [
        (["-C../b", "session", "status"], 1, 0),
        (["session", "status", "--project=../b"], 1, 0),
        (["session", "down", "--project-root", "../b"], 1, 1),
        (["session", "prepare", "--project-root", "../b"], 1, 1),
        (["doctor", "--project-r", "../b"], 1, 1),
        (["cleanup", "preview", "--run-id", "r", "-C", "../b/rtl"], 1, 0),
        (["feedback", "list", "-C", "../b/rtl"], 1, 0),
        (["upgrade", "status", "-C", "../b"], 1, 0),
        (["init", "-C", "../b/rtl"], 1, 0),
        (["auth", "--status", "-C", "../b/rtl"], 1, 0),
        (["cheat", "--project=../b", "--project-files"], 1, 0),
        (["cheat", "--project", "--project", "--flows"], 0, 1),
        (["session", "enter", "--", "git", "-C", "x", "status"], 0, 0),
        (["shell", "--", "tool", "--project", "x"], 0, 0),
    ],
)
def test_dispatch_hands_the_selected_checkout_to_the_handler(
    projects, monkeypatch, capsys, argv, selected, notices
):
    place(monkeypatch, RuntimeLocation.HOST)
    calls = record_dispatch(
        monkeypatch,
        *("session", "doctor", "cleanup", "feedback", "upgrade", "init", "auth", "cheat", "shell"),
    )
    assert run_booley(monkeypatch, *argv) == 0
    assert [root for _, root in calls] == [projects[selected]]
    assert capsys.readouterr().err.count("is deprecated") == notices
    if "--" in argv:  # The payload is opaque: its selector-like words reach the handler.
        args = calls[0][0]
        field = "shell_cmd" if args.command == "shell" else "exec_cmd"
        assert getattr(args, field) == argv[argv.index("--") :]


def test_tail_selection_matches_endpoint_parse(projects):
    """The probe records what argparse hands to Project actions, never payload text."""

    def parser():
        return build_cli_parser(LintFlow(), CliInvocation())

    for tail in [*SELECTED_TAILS, ["--work-dir", "../b", "--target", "demo"]]:
        found = tail_project_selections(parser(), tail)
        real = parser().parse_args(tail[1:] if tail[:1] == ["--"] else tail).work_dir
        assert [resolve_selection(i.value, legacy=i.legacy) for i in found] == [real], tail
    for tail in (["--target", "demo", "-C"], ["--target", "demo", "--", "-C", "../b"]):
        assert tail_project_selections(parser(), tail) == []


def test_tail_selection_ignores_payload_text():
    parser = human_endpoint_parser(ReviewerSpecialist())
    for tail in (
        ["--instruction", "--project", "--scope", "rtl"],
        ["--instruction", "text --project b", "--", "--project", "../b"],
    ):
        assert tail_project_selections(parser, tail) == []
    attached = ["--instruction=--project", "--project", "../b"]
    assert [item.value for item in tail_project_selections(parser, attached)] == ["../b"]


@pytest.mark.parametrize(
    "options, expected",
    [
        (["--timeout", "5s"], 5000),
        (["--timeout-ms", "5000"], 5000),
        (["--timeout-ms", "1"], 1),
        ([], None),
        (["--timeout", "5s", "-q"], 5000),
        (["--timeout", "5s", "--quiet"], 5000),
    ],
)
def test_builtin_control_matrix(projects, options, expected, capsys):
    flow = LintFlow()
    before = flow_schema(flow)
    request = parse_request(flow, ["--project", "../b", "--target", "demo", *options])
    assert request.work_dir == projects[1]
    assert flow_schema(flow) == before
    assert request.timeout_ms == expected
    assert not any(key.startswith(("_cli_", "_console")) for key in vars(request))
    assert bool(capsys.readouterr().err) == ("--timeout-ms" in options)


@pytest.mark.parametrize(
    "options",
    [
        ["--timeout", "5s", "--timeout-ms", "5000"],
        ["--timeout", "5s", "--timeout", "6s"],
        ["--timeout-ms", "1", "--timeout-ms", "2"],
    ],
)
def test_duplicate_timeout(options):
    with pytest.raises(SystemExit):
        parse_request(LintFlow(), ["--target", "demo", *options])


def test_transport_schema_and_cli_remain_unchanged(projects, monkeypatch, capsys):
    flow = LintFlow()
    monkeypatch.setenv(INVOCATION_ORIGIN_ENV, "transport")
    request = parse_request(
        flow, ["--work-dir", str(projects[1]), "--target", "demo", "--timeout-ms", "1"]
    )
    assert request.work_dir == projects[1]
    assert request.timeout_ms == 1
    assert capsys.readouterr().err == ""
    with pytest.raises(SystemExit):
        parse_request(flow, ["--target", "demo", "--timeout", "5s"])


class Plugin(McpTool):
    name = "example"
    description = "Plugin-owned controls"

    def _add_args(self, parser):
        parser.add_argument("--project", choices=["short", "long"])
        parser.add_argument("--timeout", choices=["short", "long"])

    def _run(self):
        raise AssertionError("not executing")


def test_plugin_controls(projects):
    endpoint = Plugin()
    projection = human_endpoint_parser(endpoint)
    args = projection.parse_args(["--project", "short", "--timeout", "long"])
    assert args.project == "short" and args.timeout == "long"
    for refuses in (projection.parse_args, endpoint.parse_args):
        with pytest.raises(SystemExit):
            refuses(["-C", str(projects[1])])
    normalize_endpoint_args(args)
    projected = human_endpoint_parser(endpoint, project=projects[1])
    with pytest.raises(SystemExit):
        projected.parse_args(["--work-dir", str(projects[0])])
    assert projected.parse_args(["--project", "short"]).work_dir == projects[1]
    assert human_endpoint_parser(endpoint).parse_args([]).work_dir == projects[0]


@pytest.mark.parametrize("operation", [["--list"], []], ids=["--list", "bare"])
def test_independent_operations_ignore_selection(projects, monkeypatch, operation):
    place(monkeypatch, RuntimeLocation.HOST)
    assert run_booley(monkeypatch, "cheat", "-C", "missing", *operation) == 0


@pytest.mark.parametrize("route", ["targets", "cheat", "init"])
def test_invalid_selection_fails_before_handler(projects, monkeypatch, route):
    place(monkeypatch, RuntimeLocation.HOST)
    calls = record_dispatch(monkeypatch, *{route} - {"targets"})  # targets runs for real
    flags = ["--all"] if route == "cheat" else []
    assert run_booley(monkeypatch, route, "-C", "missing", *flags) == 2
    assert run_booley(monkeypatch, route, "-C", ".git/HEAD", *flags) == 2
    assert calls == []


OVERRIDE_FLOW = """\
from booley.flows.base import BooleyFlow


class Override(BooleyFlow):
    name = "override"
    description = "Overrides main."

    def _add_args(self, parser):
        pass

    def _run(self):
        raise AssertionError("not executing")

    def main(self, argv=None):
        raise AssertionError("override executed")
"""


def test_selected_checkout_supplies_project_flows_and_refuses_overrides(
    projects, monkeypatch, capsys
):
    # Dispatch's loader registers the module; teardown removes it, also on failure.
    monkeypatch.setitem(sys.modules, "booley_custom_tools.override", None)
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    tools = projects[1] / ".booley/mcp_tools"
    tools.mkdir()
    (tools / "override.py").write_text(OVERRIDE_FLOW, encoding="utf-8")
    assert run_booley(monkeypatch, "flow", "override") == 2
    assert "'override' is not a flow" in capsys.readouterr().err
    assert run_booley(monkeypatch, "-C", "../b", "flow", "override") == 2
    assert "overrides the shared CLI" in capsys.readouterr().err


def test_shared_plugin_outer_selection(projects):
    endpoint = Plugin()
    for selected, expected in ((projects[1], projects[1]), (None, projects[0])):
        endpoint._cli_invocation = CliInvocation(project=selected)
        endpoint.parse_args(["--project", "short"])
        assert endpoint.args.work_dir == expected
        assert endpoint.args.project == "short"
    reviewer = ReviewerSpecialist()
    for argv, expected, timeout_ms in (
        (["-C", str(projects[1]), "--timeout", "5s"], projects[1], 5000),
        ([], projects[0], reviewer.default_timeout * 1000),
    ):
        assert reviewer.parse_args(argv).work_dir == expected
        assert reviewer.args.timeout_ms == timeout_ms


def test_complete_specialist_schemas_are_compatible():
    expected = json.loads(
        (Path(__file__).parents[1] / "mcp_tools/fixtures/specialist_schemas.json").read_text(
            encoding="utf-8"
        )
    )
    for info in discover_mcp_tools():
        if info.kind != "specialist":
            continue
        endpoint = endpoint_class(info)()
        assert flow_schema(endpoint) == expected[info.name]
        human_endpoint_parser(endpoint)
        assert flow_schema(endpoint) == expected[info.name]


def test_cheat_help_advertises_path_and_new_section_only(monkeypatch, capsys):
    monkeypatch.setenv("NO_COLOR", "1")
    assert run_booley(monkeypatch, "cheat", "--help") == 0
    help_text = capsys.readouterr().out
    assert "--project PATH" in help_text
    assert "--project [PATH]" not in help_text
    assert "--project-files" in help_text


def test_inherited_marker_and_explicit_transport_origin(projects, monkeypatch, capsys):
    a, b = projects
    monkeypatch.setenv(INVOCATION_ORIGIN_ENV, "transport")
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    # Help through main() is human even though the marker is inherited.
    assert run_booley(monkeypatch, "flow", "lint", "--help") == 0
    help_text = capsys.readouterr().out
    assert "--project" in help_text and "--timeout" in help_text
    assert "--work-dir" not in help_text
    # A transport parse refuses --timeout, so reaching Target selection means it parsed.
    tail = ["--target", "nope", "--timeout", "5s"]
    for argv in (["-C", "../b", "flow", "lint", *tail], ["flow", "lint", *tail, "-C", "../b"]):
        assert run_booley(monkeypatch, *argv) == 2
        assert "Unknown target 'nope'" in capsys.readouterr().err
    assert (b / ".booley/flow-reports/lint").is_dir()
    assert not (a / ".booley/flow-reports").exists()
    record_dispatch(monkeypatch, "doctor")
    assert run_booley(monkeypatch, "doctor", "--project-root", str(b)) == 0
    assert "--project-root is deprecated" in capsys.readouterr().err
    # Outside the human dispatch the marker, or an explicit origin without it, is transport.
    for explicit in (False, True):
        flow = LintFlow()
        if explicit:
            monkeypatch.delenv(INVOCATION_ORIGIN_ENV)
            flow._cli_invocation = CliInvocation(transport=True)
        assert parse_request(flow, ["--target", "demo", "--timeout-ms", "1"]).timeout_ms == 1
        assert capsys.readouterr().err == ""


def test_canonical_synth_help_uses_initialized_project(
    projects: list[Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    assert run_booley(monkeypatch, "flow", "synth", "--help") == 0
    output = capsys.readouterr().out
    titles = ["Common:", "Output:", "Synthesis options:", "Expert: ABC:", "Expert: OpenROAD:"]
    positions = [output.index(title) for title in titles]
    assert positions == sorted(positions)
    assert list(projects[0].joinpath(".booley").iterdir()) == []


def test_duration_option_follows_endpoint_kind():
    """A Project-local endpoint declaring ``--timeout-ms`` takes no ``--timeout``."""

    class TimeoutTool(McpTool):
        name = "timeout_tool"
        description = "Declares only the millisecond timeout."

        def _add_args(self, parser: argparse.ArgumentParser) -> None:
            add_timeout_args(parser)

        def _run(self):
            raise AssertionError("not executed")

    with pytest.raises(SystemExit):
        human_endpoint_parser(TimeoutTool()).parse_args(["--timeout", "5s"])
