"""The endpoint owner's report on custom and disabled endpoints, and how Doctor renders it."""

from __future__ import annotations

import pytest

from booley.harness import doctor, doctor_shared
from booley.presentation import colors

_CUSTOM_FLOW = (
    "from booley.flows.base import BooleyFlow\n\n\n"
    "class CustomFlow(BooleyFlow):\n"
    '    name = "custom_flow"\n'
    '    description = "A project Flow."\n'
)
_VALIDATED = "✓  custom endpoints validated"

# Scenario: booley.toml, custom endpoint files, exit code, rendered lines.
_ROWS: dict[str, tuple[bytes, dict[str, str], int, list[str]]] = {
    "source-checkout": (
        b"",
        {},
        1,
        [
            "✗  custom endpoint validation failed: Booley's own Source Checkout cannot be "
            "initialized or used as a Project. Remove or migrate any stale <tmp>/.booley "
            "separately.",
            "→ run Doctor from the Project's workspace, not a Booley source checkout",
        ],
    ),
    # The disabled Specialist gets no NOTE: the FAIL row already covers this configuration.
    "invalid-config": (
        b"[specialists.typo]\nenabled = false\n[specialists.reviewer]\nenabled = false\n",
        {},
        1,
        [
            "✗  custom endpoint validation failed: booley.toml [specialists.typo]: 'typo' is not "
            "a discovered Specialist; check the Specialist name; Flows use [flows.<name>]; "
            "direct MCP endpoints have no Project enable switch",
            "→ fix .booley/config/mcp_tools and the [flows]/[specialists] tables in booley.toml",
        ],
    ),
    "undecodable-config": (
        b"\xff",
        {},
        1,
        [
            "✗  custom endpoint validation failed: 'utf-8' codec can't decode byte 0xff in "
            "position 0: invalid start byte",
            "→ fix .booley/config/mcp_tools and the [flows]/[specialists] tables in booley.toml",
        ],
    ),
    "skipped": (
        b"",
        {
            "broken.py": "x = 1\nclass Invalid(:\n",
            "ordinary.py": "class Ordinary:\n    name = 'ordinary'\n",
        },
        0,
        [
            "!  custom endpoint broken.py skipped: Python syntax error on line 2: invalid syntax  "
            "project.custom-endpoint-skipped:broken.py",
            "→ fix the syntax error",
            "!  custom endpoint ordinary.py skipped: no McpTool, BooleyFlow or Specialist "
            "subclass with plain string literal name and description  "
            "project.custom-endpoint-skipped:ordinary.py",
            "→ make `name` and `description` plain string literals on an McpTool, BooleyFlow or "
            "Specialist subclass",
        ],
    ),
    "clean": (b"", {"custom_flow.py": _CUSTOM_FLOW}, 0, [_VALIDATED]),
    "disabled": (
        b"[flows.custom_flow]\nenabled = false\n[flows.lint]\nenabled = false\n"
        b"[specialists.reviewer]\nenabled = false\n",
        {"custom_flow.py": _CUSTOM_FLOW},
        0,
        [_VALIDATED, "·  MCP endpoints disabled in booley.toml: custom_flow, reviewer"],
    ),
    "builtin-flow-disabled": (b"[flows.lint]\nenabled = false\n", {}, 0, [_VALIDATED]),
}


@pytest.mark.parametrize("external", [False, True], ids=["local", "external-booley-dir"])
@pytest.mark.parametrize("scenario", _ROWS)
def test_endpoint_report_renders_unchanged(tmp_path, monkeypatch, capsys, scenario, external):
    """Each row keeps its text, fix, order, check ID, subject and exit code."""
    from booley.mcp import endpoint_inspection as owner

    toml, files, exit_code, rows = _ROWS[scenario]
    root = tmp_path / "design"
    root.mkdir()
    booley_dir = tmp_path / "external" if external else root / ".booley"
    if external:
        monkeypatch.setenv("BOOLEY_DIR", str(booley_dir))
    booley_toml = booley_dir / "config" / "booley.toml"
    (booley_toml.parent / "mcp_tools").mkdir(parents=True)
    booley_toml.write_bytes(toml)
    for name, source in files.items():
        (booley_toml.parent / "mcp_tools" / name).write_text(source, encoding="utf-8")
    if scenario == "source-checkout":
        (tmp_path / "pyproject.toml").write_bytes(b"[tool.booley]\nsource_checkout = true\n")

    report = owner.inspect_endpoints(
        owner.EndpointInspectionRequest(root, booley_dir, booley_toml)
    )

    doctor_shared.Reporter.create().diagnostics(report)
    out = colors.strip_ansi(capsys.readouterr().out).replace(str(tmp_path), "<tmp>")
    assert [line.strip() for line in out.replace("\\", "/").splitlines()] == rows
    assert report.health.exit_code == exit_code
    assert (root / ".booley").exists() is not external  # nothing written beside the Project Root


def test_doctor_defines_no_endpoint_rule():
    """Doctor renders the owner's report; neither moved rule is left in it."""
    moved = ("_check_custom_endpoints", "_check_disabled_endpoints")
    assert [name for name in moved if hasattr(doctor, name)] == []
