"""``booley eda installation|license list|show`` human views and JSON stability."""

from __future__ import annotations

import json
from argparse import ArgumentParser
from pathlib import Path

import pytest

from booley.eda import cli as eda_cli
from booley.eda.provisioning import authority
from booley.harness import eda_view
from booley.harness.eda_grants import COORDINATOR
from booley.presentation import colors

# A share path is absolute on Linux and on Windows, and long enough to be cut in a table.
_LONG_SOURCE = "//nas/Xilinx/" + "a" * 50

_INSTALLATION_TABLE = [
    "  Name            Kind     Version   Arch           Source",
    "  ─────────────   ──────   ───────   ────────────   " + "─" * 48,
    "  vivado_2025_2   vivado   2025.2    linux-x86_64   //nas/Xilinx/" + "a" * 34 + "…",
]
_LICENSE_TABLE = [
    "  Name   Kind             Server     Host ID        lmgrd port   Vendor port",
    "  ────   ──────────────   ────────   ────────────   ──────────   ───────────",
    "  site   xilinx-flexnet   10.0.0.1   0123456789ab   2100         2101",
]
_INSTALLATION_SHOW = [
    "EDA installation vivado_2025_2",
    "  kind             vivado",
    "  source           " + _LONG_SOURCE,
    "  version          2025.2",
    "  architecture     linux-x86_64",
    "  policy revision  1",
]
_LICENSE_SHOW = [
    "License Profile site",
    "  kind           xilinx-flexnet",
    "  server ipv4    10.0.0.1",
    "  server hostid  0123456789ab",
    "  lmgrd port     2100",
    "  vendor port    2101",
]
_SHOW_LABELS = {
    "installation": ("kind", "source", "version", "architecture", "policy revision"),
    "license": ("kind", "server ipv4", "server hostid", "lmgrd port", "vendor port"),
}


@pytest.fixture(autouse=True)
def _plain_colors(monkeypatch):
    monkeypatch.setattr(colors, "COLORS_ENABLED", False)


def _register() -> None:
    """Store one License Profile and one installation in the real EDA authority registry."""
    authority.register_license(
        "site",
        server_ipv4="10.0.0.1",
        server_hostid="0123456789ab",
        lmgrd_port=2100,
        vendor_port=2101,
    )
    # Registering an installation inspects a real Vivado release, whose fake runs on
    # Linux x86-64 only, so the record goes into the stored registry directly.
    path = authority.state_path()
    document = json.loads(path.read_text(encoding="utf-8"))
    document["installations"]["vivado_2025_2"] = {
        "name": "vivado_2025_2",
        "kind": "vivado",
        "source": _LONG_SOURCE,
        "version": "2025.2",
        "architecture": "linux-x86_64",
        "policy_revision": 1,
    }
    path.write_text(json.dumps(document), encoding="utf-8")


def _eda(capsys, *argv: str) -> str:
    """Run ``booley eda *argv`` with the harness views and return its stdout."""
    parser = ArgumentParser()
    eda_cli.add_subparser(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["eda", *argv])
    capsys.readouterr()
    assert (
        eda_cli.run(args, Path("/project"), grant_mutator=COORDINATOR, record_view=eda_view) == 0
    )
    return capsys.readouterr().out


@pytest.mark.parametrize(
    ("group", "registered", "expected"),
    [
        pytest.param("installation", True, _INSTALLATION_TABLE, id="installation"),
        pytest.param("license", True, _LICENSE_TABLE, id="license"),
        pytest.param(
            "installation", False, ["No EDA installations registered."], id="installation-empty"
        ),
        pytest.param("license", False, ["No License Profiles registered."], id="license-empty"),
    ],
)
def test_list_renders_a_table(capsys, group, registered, expected):
    if registered:
        _register()
    assert _eda(capsys, group, "list").splitlines() == expected


@pytest.mark.parametrize(
    ("group", "name", "expected"),
    [
        pytest.param("installation", "vivado_2025_2", _INSTALLATION_SHOW, id="installation"),
        pytest.param("license", "site", _LICENSE_SHOW, id="license"),
    ],
)
def test_show_aligns_dimmed_labels(monkeypatch, capsys, group, name, expected):
    _register()
    plain = _eda(capsys, group, "show", name)
    assert plain.splitlines() == expected

    monkeypatch.setattr(colors, "COLORS_ENABLED", True)
    colored = _eda(capsys, group, "show", name)

    for label in _SHOW_LABELS[group]:
        assert f"\x1b[2m{label}\x1b[0m" in colored
    assert colors.strip_ansi(colored) == plain


_INSTALLATION_JSON = f"""{{
  "architecture": "linux-x86_64",
  "kind": "vivado",
  "name": "vivado_2025_2",
  "policy_revision": 1,
  "source": "{_LONG_SOURCE}",
  "version": "2025.2"
}}
"""
_LICENSE_JSON = """{
  "kind": "xilinx-flexnet",
  "lmgrd_port": 2100,
  "name": "site",
  "server_hostid": "0123456789ab",
  "server_ipv4": "10.0.0.1",
  "vendor_port": 2101
}
"""
_INSTALLATION_LIST_JSON = f"""[
  {{
    "architecture": "linux-x86_64",
    "kind": "vivado",
    "name": "vivado_2025_2",
    "policy_revision": 1,
    "source": "{_LONG_SOURCE}",
    "version": "2025.2"
  }}
]
"""
_LICENSE_LIST_JSON = """[
  {
    "kind": "xilinx-flexnet",
    "lmgrd_port": 2100,
    "name": "site",
    "server_hostid": "0123456789ab",
    "server_ipv4": "10.0.0.1",
    "vendor_port": 2101
  }
]
"""


@pytest.mark.parametrize(
    ("argv", "golden"),
    [
        pytest.param(("installation", "list"), _INSTALLATION_LIST_JSON, id="installation-list"),
        pytest.param(
            ("installation", "show", "vivado_2025_2"), _INSTALLATION_JSON, id="installation-show"
        ),
        pytest.param(("license", "list"), _LICENSE_LIST_JSON, id="license-list"),
        pytest.param(("license", "show", "site"), _LICENSE_JSON, id="license-show"),
    ],
)
def test_json_output_is_byte_identical(capsys, argv, golden):
    _register()
    assert _eda(capsys, *argv, "--json") == golden
