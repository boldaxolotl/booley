"""Contracts for the Docker stable project-dependency seam."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from tests.subprocess_budget import run_bounded_child

from booley.data.docker import export_project_dependencies as exporter
from booley.runtime.images import docker_base_contract

_EXPORTER = Path(__file__).parents[2] / "src/booley/data/docker/export_project_dependencies.py"


def _run_main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[int, Path]:
    """Run ``main`` here (coverage does not measure the script as a child); return its output."""
    requirements = tmp_path / "requirements.txt"
    argv = ["exporter", str(tmp_path / "pyproject.toml"), str(requirements)]
    monkeypatch.setattr(sys, "argv", argv)
    return exporter.main(), requirements


def test_exporter_writes_each_requirement_unchanged_with_lf_endings(tmp_path, monkeypatch) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_bytes(b"""\
[project]
dependencies = [
  "plain>=1.2",
  "platform-pkg==3.4; sys_platform == 'win32'",
  "extra-pkg[feature]~=5.0; python_version >= '3.13'",
]

[project.optional-dependencies]
dev = ["pytest"]
""")

    status, requirements = _run_main(tmp_path, monkeypatch)

    assert status == 0
    assert requirements.read_bytes() == (
        b"plain>=1.2\n"
        b"platform-pkg==3.4; sys_platform == 'win32'\n"
        b"extra-pkg[feature]~=5.0; python_version >= '3.13'\n"
    )
    # The base compatibility contract hashes exactly what the image build installs.
    contents = docker_base_contract.contract_contents("pyproject.toml", pyproject.read_bytes())
    assert contents == requirements.read_bytes()


def test_exporter_reports_unreadable_input(tmp_path, monkeypatch, capsys) -> None:
    status, requirements = _run_main(tmp_path, monkeypatch)

    assert status == 2
    assert "error:" in capsys.readouterr().err
    assert not requirements.exists()


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[project]\ndependencies = [42]\n", "project.dependencies must be a list of strings"),
        ('project = "invalid"\n', "project must be a table"),
    ],
    ids=["non-string", "non-table"],
)
def test_exporter_script_refuses_unusable_input(tmp_path: Path, text: str, message: str) -> None:
    pyproject = tmp_path / "pyproject.toml"
    requirements = tmp_path / "requirements.txt"
    pyproject.write_bytes(text.encode())

    result = run_bounded_child([sys.executable, str(_EXPORTER), str(pyproject), str(requirements)])

    assert result.returncode == 2, result.stderr
    assert message in result.stderr
    assert not requirements.exists()
