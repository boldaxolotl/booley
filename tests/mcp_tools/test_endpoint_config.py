"""Project capability settings fail closed at every boundary that reads them (#1118)."""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from booley.config.agent import set_agent_settings
from booley.harness import booley as cli
from booley.harness.setup import readiness
from booley.mcp import server
from booley.mcp.endpoint_config import (
    EndpointConfigError,
    get_endpoint_config,
    read_endpoint_config,
)
from booley.mcp.endpoint_validation import validate_custom_endpoints
from booley.mcp.registry import discover_mcp_tools
from booley.runtime.runtime_context import RuntimeLocation
from tests.sandbox_venue_fake import place

RETIRED = "[mcp_tools.reviewer]\nenabled = false\n"
ALL_FLOWS_OFF = "[project]\nname = 'fixture'\n" + "".join(
    f"[flows.{name}]\nenabled = false\n" for name in ("sim", "lint", "synth")
)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], Path]:
    """Write the Project's ``booley.toml``; return its Project Root."""
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    (tmp_path / ".booley" / "config").mkdir(parents=True)

    def write(config: str) -> Path:
        (tmp_path / ".booley" / "config" / "booley.toml").write_text(config, encoding="utf-8")
        return tmp_path

    return write


def test_disabled_capabilities_are_left_out_of_discovery(project) -> None:
    root = project(
        "[specialists.coverage_analyst]\nenabled = false\n[flows.lint]\nenabled = false\n"
    )
    specialists, flows = get_endpoint_config(root)

    names = {
        item.name for item in discover_mcp_tools(specialist_config=specialists, flow_config=flows)
    }

    assert "coverage_analyst" not in names and "lint" not in names
    assert {"sim", "reviewer"} <= names


@pytest.mark.parametrize(
    ("config", "message"),
    [
        pytest.param(RETIRED, r"\[specialists\.\*\]", id="retired-mcp_tools"),
        pytest.param(
            "[tools.reviewer]\nenabled = false\n", r"\[specialists\.\*\]", id="retired-tools"
        ),
        pytest.param(
            RETIRED + "[specialists.reviewer]\nenabled = true\n", "is retired", id="retired-masked"
        ),
        pytest.param("specialists = false\n", "specialists", id="not-a-table"),
        pytest.param("[specialists]\nreviewer = false\n", "specialists", id="bare-value"),
        pytest.param('[specialists.reviewer]\nenabled = "false"\n', "specialists", id="string"),
        pytest.param("[specialists.reviewer]\nenabled = 0\n", "specialists", id="integer"),
        pytest.param(
            "[specialists.reveiwer]\nenabled = false\n",
            r"reveiwer.*not a discovered Specialist",
            id="misspelled",
        ),
        pytest.param(
            "[specialists.submit_run_report]\nenabled = false\n",
            r"submit_run_report.*not a discovered Specialist",
            id="protocol-utility",
        ),
        pytest.param(
            "[specialists.mutation_tester]\nenabled = false\n",
            r"no longer a Specialist.*replace \[specialists\.mutation_tester\] with \[flows\.mutation\]",
            id="mutation-is-a-flow",
        ),
        pytest.param("[specialists.reviewer\nenabled = false\n", r"booley\.toml", id="malformed"),
    ],
)
def test_invalid_capability_settings_fail_closed(project, config: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        get_endpoint_config(project(config))


@pytest.mark.parametrize(
    ("table", "message", "fix"),
    [
        (
            "[mcp_tools.reviewer]",
            "unknown top-level table/key [mcp_tools]",
            "delete [mcp_tools] from booley.toml",
        ),
        ("[specialists.reveiwer]", "reveiwer", "check the Specialist name"),
    ],
    ids=["retired", "misspelled"],
)
def test_readiness_refuses_invalid_capability_settings(project, table, message, fix) -> None:
    loaded = readiness.load_project(project(f"{ALL_FLOWS_OFF}{table}\nenabled = false\n"))

    assert loaded.project is None
    assert any(message in item.message and fix in item.fix for item in loaded.report.findings)


@pytest.mark.parametrize("entry", ["booley", "booley-mcp"])
def test_entry_points_render_a_configuration_error_without_traceback(
    project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, request, entry: str
) -> None:
    root = project(RETIRED)
    request.addfinalizer(lambda: set_agent_settings(None))  # booley-mcp installs the Project's
    place(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)
    monkeypatch.setenv("BOOLEY_EGRESS", "unproxied")  # no proxy restoration into os.environ
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(tmp_path / "runtime"))
    # Preset what the entry points would otherwise leave set for later tests.
    monkeypatch.setenv("BOOLEY_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("PYTHONUTF8", "1")
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)  # main() quiets a Ctrl-C's traceback
    monkeypatch.chdir(root)  # both entry points discover the Project from the current directory
    if entry == "booley":
        monkeypatch.setattr(sys, "argv", ["booley", "specialist"])
        code = cli.main()
    else:
        monkeypatch.setattr(sys, "argv", ["booley-mcp"])
        with pytest.raises(SystemExit) as exited:
            server.main()
        code = exited.value.code

    assert code == 2
    error = capsys.readouterr().err
    assert "[specialists.*]" in error and "Traceback" not in error


def test_endpoint_validation_reads_the_resolved_booley_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project-data"
    (project / "config").mkdir(parents=True)
    (project / "config" / "booley.toml").write_text("[specialists.reveiwer]\nenabled = false\n")
    monkeypatch.setenv("BOOLEY_DIR", str(project))

    with pytest.raises(ValueError, match="reveiwer"):
        validate_custom_endpoints(tmp_path)


def test_a_supplied_specialist_inventory_replaces_discovery(tmp_path: Path) -> None:
    path = tmp_path / "booley.toml"
    assert read_endpoint_config(path, specialist_names=()) == ({}, {})
    path.write_text("[specialists.local]\nenabled = false\n")

    # Discovery knows no "local" Specialist and would refuse it: the inventory decides alone.
    assert read_endpoint_config(path, specialist_names=("local",)) == (
        {"local": {"enabled": False}},
        {},
    )
    # An empty inventory is still the inventory: discovery would accept "reviewer".
    path.write_text("[specialists.reviewer]\nenabled = false\n")
    with pytest.raises(ValueError, match="reviewer"):
        read_endpoint_config(path, specialist_names=())


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("[tools]\n", "is retired"),
        ("[specialists]\nlocal = false\n", "specialists"),
        ("[broken", "Cannot read"),
        (None, "Cannot read"),
    ],
    ids=["retired", "bare-value", "malformed", "unreadable"],
)
def test_a_supplied_inventory_keeps_the_invalid_config_policy(tmp_path, content, message) -> None:
    path = tmp_path / "booley.toml"
    if content is None:
        path = tmp_path  # a directory cannot be read as a file
    else:
        path.write_text(content)

    with pytest.raises(EndpointConfigError, match=message):
        read_endpoint_config(path, specialist_names=("local",))
