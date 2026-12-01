"""Contracts for the Docker stable project-dependency seam."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from tests.subprocess_budget import run_bounded_child

from booley.runtime import docker_base_contract

_EXPORTER = Path(__file__).parents[2] / "src/booley/data/docker/export_project_dependencies.py"


def _export(tmp_path: Path, text: str | None) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run the exporter script on *text* (``None``: no input file); return it and its output."""
    pyproject = tmp_path / "pyproject.toml"
    requirements = tmp_path / "requirements.txt"
    if text is not None:
        pyproject.write_bytes(text.encode())
    argv = [sys.executable, str(_EXPORTER), str(pyproject), str(requirements)]
    return run_bounded_child(argv), requirements


def test_exporter_writes_each_requirement_unchanged_with_lf_endings(tmp_path: Path) -> None:
    result, requirements = _export(
        tmp_path,
        """\
[project]
dependencies = [
  "plain>=1.2",
  "platform-pkg==3.4; sys_platform == 'win32'",
  "extra-pkg[feature]~=5.0; python_version >= '3.13'",
]

[project.optional-dependencies]
dev = ["pytest"]
""",
    )

    assert result.returncode == 0, result.stderr
    assert requirements.read_bytes() == (
        b"plain>=1.2\n"
        b"platform-pkg==3.4; sys_platform == 'win32'\n"
        b"extra-pkg[feature]~=5.0; python_version >= '3.13'\n"
    )
    # The base compatibility contract hashes exactly what the image build installs.
    pyproject = (tmp_path / "pyproject.toml").read_bytes()
    assert (
        docker_base_contract.contract_contents("pyproject.toml", pyproject)
        == requirements.read_bytes()
    )


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[project]\ndependencies = [42]\n", "project.dependencies must be a list of strings"),
        ('project = "invalid"\n', "project must be a table"),
        (None, "error:"),
    ],
    ids=["non-string", "non-table", "missing-input"],
)
def test_exporter_refuses_unusable_input(tmp_path: Path, text: str | None, message: str) -> None:
    result, requirements = _export(tmp_path, text)

    assert result.returncode == 2, result.stderr
    assert message in result.stderr
    assert not requirements.exists()
