"""Guard the generated references committed into Markdown pages.

``.github/scripts/flow_specialist_reference.py`` renders the cheatsheet's Flow and Specialist
lists from the MCP endpoint registry, and ``.github/scripts/generate_cli_reference.py`` renders
the CLI reference's command and option blocks from the CLI parsers. These tests fail the moment a
committed block drifts from its source, or a tool, command, or option is silently dropped.
"""

from __future__ import annotations

import argparse
import importlib
import os
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest
from tests.builtin_source_guard import forbid_builtin_source_parsing
from tests.harness.booley_cli_support import actions, endpoint_class, root_parser, routes
from tests.shipped_docs_support import rendered_docs_outside_user_docs
from tests.source_checkout_support import copy_source_checkout, source_checkout_files
from tests.subprocess_budget import run_bounded_child

from booley.flows.builtin_cli import build_cli_parser
from booley.flows.cli_selection import CliInvocation
from booley.flows.endpoint_cli import human_endpoint_parser
from booley.harness.booley import command_locations
from booley.mcp.registry import discover_mcp_tools
from booley.runtime.paths import cheatsheet_path
from booley.specialists.reviewer import RTL_FOCUSES, TB_FOCUS_CATEGORIES

REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS_DIR = REPO_ROOT / ".github" / "scripts"
CLI_REFERENCE = REPO_ROOT / "docs" / "user" / "CLI-REFERENCE.md"

REGEN_HINT = (
    "Regenerate with: python3 .github/scripts/flow_specialist_reference.py "
    "src/booley/data/cheatsheet.md"
)
CLI_REGEN_HINT = (
    "Regenerate with: python3 .github/scripts/generate_cli_reference.py docs/user/CLI-REFERENCE.md"
)


def _script_module(name: str) -> ModuleType:
    scripts = str(_SCRIPTS_DIR)
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    return importlib.import_module(name)


def _reference_module() -> ModuleType:
    return _script_module("flow_specialist_reference")


def test_cheatsheet_blocks_match_registry(monkeypatch) -> None:
    """The committed cheatsheet blocks are byte-identical to the registry render."""
    forbid_builtin_source_parsing(monkeypatch)
    ref = _reference_module()
    text = cheatsheet_path().read_text(encoding="utf-8")
    assert "--diagnostic" not in text
    assert ref.extract_generated(text) == ref.render_flow_reference(), REGEN_HINT
    assert ref.extract_generated(text, name="specialists") == ref.render_specialists_reference(), (
        REGEN_HINT
    )


@pytest.mark.parametrize(
    ("script", "document", "blocks"),
    [
        (
            "flow_specialist_reference.py",
            "src/booley/data/cheatsheet.md",
            ("flows", "specialists"),
        ),
        (
            "generate_cli_reference.py",
            "docs/user/CLI-REFERENCE.md",
            ("cli-commands", "cli-options"),
        ),
    ],
    ids=["cheatsheet", "cli-reference"],
)
def test_regenerating_a_stale_reference_restores_its_blocks(
    script: str, document: str, blocks: tuple[str, str], tmp_path: Path
) -> None:
    """The documented regeneration command rewrites both blocks in place without bytecode."""
    ref = _reference_module()
    committed = (REPO_ROOT / document).read_text(encoding="utf-8")
    text = committed
    for block in blocks:
        text = ref.splice_generated(text, "stale", name=block)
    stale = tmp_path / "reference.md"
    stale.write_text(text, encoding="utf-8", newline="\n")
    clean = tmp_path / "clean-checkout"
    copy_source_checkout(
        REPO_ROOT, clean, "VERSION", "pyproject.toml", "src/booley", ".github/scripts"
    )
    child_env = os.environ.copy()
    child_env.pop("PYTHONPATH", None)
    child_env.pop("PYTHONDONTWRITEBYTECODE", None)
    run_bounded_child(
        [sys.executable, "-P", str(clean / ".github/scripts" / script), str(stale)],
        cwd=clean,
        env=child_env,
        check=True,
    )
    assert stale.read_text(encoding="utf-8") == committed
    assert list(clean.rglob("*.pyc")) == []
    assert list(clean.rglob("__pycache__")) == []


def test_cli_reference_blocks_match_the_parsers() -> None:
    """The committed CLI reference blocks are identical to a fresh render."""
    ref = _reference_module()
    text = CLI_REFERENCE.read_text(encoding="utf-8")
    table = ref.extract_generated(text, name="cli-commands")
    options = ref.extract_generated(text, name="cli-options")
    cli_ref = _script_module("generate_cli_reference")
    assert table == cli_ref.render_command_table(), CLI_REGEN_HINT
    assert options == cli_ref.render_option_reference(), CLI_REGEN_HINT


def _public_parsers() -> dict[str, argparse.ArgumentParser]:
    """Every public command line, with every Feature Flag off."""
    public = command_locations()
    parsers = {
        " ".join(("booley", *route)): parser
        for route, parser in routes(root_parser())
        if not route or route[0] in public
    }
    for info in discover_mcp_tools():
        if info.kind not in ("flow", "specialist"):
            continue
        endpoint = endpoint_class(info)()
        parsers[f"booley {info.kind} {info.name}"] = (
            build_cli_parser(endpoint, CliInvocation())
            if info.kind == "flow"
            else human_endpoint_parser(endpoint)
        )
    return parsers


def _parser_spellings(parser: argparse.ArgumentParser) -> set[str]:
    """The options and positionals a reader must find.

    Project selection is explained once, and source-checkout options are not for users.
    """
    spellings: set[str] = set()
    for action in actions(parser):
        if action.help == argparse.SUPPRESS or isinstance(action, argparse._SubParsersAction):
            continue
        omitted = {"--help", "-C", "--project"}
        omitted |= {"--with-qa-skills", "--without-qa-skills", "--source-checkout"}
        if omitted.intersection(action.option_strings):
            continue
        spellings.update(action.option_strings or [str(action.metavar or action.dest)])
    return spellings


def _documented_spellings(section: str) -> set[str]:
    """The spellings in the Option column of one generated section."""
    return {
        part.split()[0]
        for cell in re.findall(r"^\| `([^`]+)` \|", section, re.M)
        for part in cell.replace("\\|", "|").split(", ")
    }


def test_cli_reference_covers_every_public_parser_and_no_hidden_one() -> None:
    ref = _reference_module()
    text = CLI_REFERENCE.read_text(encoding="utf-8")
    pieces = re.split(
        r"^### `(booley[^`]*)`$", ref.extract_generated(text, name="cli-options"), flags=re.M
    )
    sections = dict(zip(pieces[1::2], pieces[2::2], strict=True))
    parsers = _public_parsers()
    assert sorted(sections) == sorted(parsers)
    for route, parser in parsers.items():
        assert _documented_spellings(sections[route]) == _parser_spellings(parser), route
    flows = [route for route in sections if route.startswith("booley flow ")]
    assert flows
    for route in flows:
        assert "| `-q, --quiet` |" in sections[route], route


def test_every_endpoint_is_rendered_or_explicitly_excluded() -> None:
    """No discovered endpoint may vanish from the reference unnoticed.

    An endpoint is either a Booley Flow/Specialist (rendered) or a
    developer-internal direct MCP tool listed in EXCLUDED_MCP_TOOLS. Adding a new
    direct MCP tool without a decision fails here.
    """
    ref = _reference_module()
    rendered = ref.render_flow_reference() + ref.render_specialists_reference()
    for endpoint in discover_mcp_tools():
        if endpoint.kind in ("flow", "specialist"):
            assert f"`{endpoint.name}`" in rendered, (
                f"{endpoint.name} ({endpoint.kind}) is not in the reference"
            )
        else:
            assert endpoint.name in ref.EXCLUDED_MCP_TOOLS, (
                f"direct MCP tool {endpoint.name!r} is neither rendered nor in "
                f"EXCLUDED_MCP_TOOLS — decide where it belongs in the reference"
            )


def test_flow_table_has_two_columns_in_hardware_flow_order() -> None:
    """`booley cheat` emits a fixed-width table (a 3rd column overruns it), led by elaboration."""
    rendered = _reference_module().render_flow_reference()
    assert "| Booley Flow | Purpose |" in rendered
    assert "Execution" not in rendered
    rows = [line.split("`")[1] for line in rendered.splitlines() if line.startswith("| `")]
    assert rows == ["sim", "lint", "synth", "fpga", "mutation"]


def test_every_builtin_flow_has_key_controls() -> None:
    rendered = _reference_module().render_flow_reference()
    flows = [endpoint.name for endpoint in discover_mcp_tools() if endpoint.kind == "flow"]
    assert flows
    for flow_name in flows:
        assert f"- `{flow_name}`:" in rendered


def test_purpose_cells_are_summarized_not_the_agent_description() -> None:
    """Purpose is a one-line summary.

    Tool descriptions are written for the agent picking flags from them, so
    they carry contract prose (synth's SDC rules) that turns a table
    cell into a ~900-char wall. The cheatsheet targets humans; the agent still
    reads the full description via the MCP schema.
    """
    rendered = _reference_module().render_flow_reference()
    assert "A Target with NO SDC is a hard error" not in rendered
    assert "Do NOT use --trace" not in rendered
    cells = {
        line.split("`")[1]: line.split("|")[2].strip()
        for line in rendered.splitlines()
        if line.startswith("| `")
    }
    shortened = kept = 0
    for endpoint in discover_mcp_tools():
        if endpoint.kind != "flow":
            continue
        description = " ".join(endpoint.description.split())
        cell = cells[endpoint.name]
        if "." not in description[:-1] and len(description) <= 120:
            assert cell == description  # an already-short description is kept as is
            kept += 1
        else:
            assert len(cell) < len(description)  # a longer one is shortened
            shortened += 1
    assert shortened and kept  # the registry has both kinds, so both rules ran


def test_specialist_reference_lists_every_reviewer_focus_and_mutation_mode() -> None:
    assert "reviewer" in {endpoint.name for endpoint in discover_mcp_tools()}
    rendered = _reference_module().render_specialists_reference()
    for category, focuses in (("rtl", RTL_FOCUSES), ("tb", TB_FOCUS_CATEGORIES)):
        for focus in focuses:
            assert f"| `{category}` | `{focus}` |" in rendered
    # Mutation testing is a Flow now: no Specialist table, no Specialist section.
    assert "mutation_tester" not in rendered
    assert "Goal arguments" not in rendered


def test_mutation_flow_page_documents_simulation_record_controls() -> None:
    """The Mutation Flow page owns the campaign, seed, threshold, and timeout rules."""
    page = " ".join((REPO_ROOT / "docs" / "user" / "FLOW-MUTATION.md").read_text("utf-8").split())
    assert "`--count <N\\|auto>`" in page
    assert "`--min-detected <N>`" in page
    assert "`--seed <N>`" in page and "(default `0`)" in page
    assert "80 % of `--count`, rounded up" in page
    assert (
        "ten times the test's baseline duration, at least 30 seconds and at most 300 seconds"
        in page
    )
    assert "detected (timeout)" in page
    assert "regen_lock" not in page
    assert "steer" not in page


def test_specialist_examples_use_connected_session_arguments_without_cli_flags() -> None:
    rendered = _reference_module().render_specialists_reference()
    assert "booley specialist <name> [args...]" in rendered
    assert "Goal" not in rendered
    assert "--diagnostic" not in rendered  # only current common options are named
    assert "`--timeout` is a CLI-only control." in rendered
    for name in ("coverage_analyst", "reviewer"):
        assert f"Ask your Developer Agent to call the `{name}` Specialist" in rendered
    assert "booley specialist <name> --help" in rendered
    assert 'steer=["<context>"]' in rendered
    assert 'record="<exact-coverage.json>"' in rendered


def test_shipped_documentation_never_dispatches_a_specialist_as_a_flow() -> None:
    specialists = {
        endpoint.name for endpoint in discover_mcp_tools() if endpoint.kind == "specialist"
    }
    texts = {
        str(document): document.read_text(encoding="utf-8")
        for document in source_checkout_files(REPO_ROOT, "docs/user", "src/booley/data")
        if document.suffix == ".md"  # Git-ignored rendered docs come from their sources below
    }
    texts.update(rendered_docs_outside_user_docs(REPO_ROOT))
    for document, text in texts.items():
        for name in specialists:
            assert f"booley flow {name}" not in text, document


def test_reviewer_reference_states_kind_scope_and_header_contract():
    text = _reference_module().render_specialists_reference()
    assert "(.v, .vh, .sv, .svh)" in text
    assert "opposite-category sources are refused" in text
    reviewer = text[text.index("#### `reviewer`") :]
    assert "Goal" not in reviewer
    assert "(.c, .cc, .cpp, .cxx, .h, .hh, .hpp, .hxx)" in text
    assert "only an exact per-file category grant" in text
    assert "refuses C/C++ kinds" not in text
