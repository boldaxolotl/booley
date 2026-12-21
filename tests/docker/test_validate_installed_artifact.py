"""Tests for the installed-wheel validator used by image builds."""

from __future__ import annotations

import importlib.util
import tomllib
import zipfile
from pathlib import Path

import pytest

VALIDATOR = Path(__file__).parents[2] / ".github/scripts/validate_installed_artifact.py"


@pytest.fixture(scope="module")
def validator():
    spec = importlib.util.spec_from_file_location("validate_installed_artifact", VALIDATOR)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_entry_point_uses_active_install_scheme(validator, monkeypatch, tmp_path):
    scripts = tmp_path / "local-bin"
    monkeypatch.setattr(validator.sysconfig, "get_path", lambda name: str(scripts))

    # Private: public ``main`` refuses a checkout import and the suite has no installed artifact.
    assert validator._entry_point_executable("booley") == scripts / "booley"


def test_invalid_wheel_metadata_raises_explicit_validation_error(validator, tmp_path):
    wheel = tmp_path / "candidate.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("first.dist-info/METADATA", "Version: 1\n")
        archive.writestr("second.dist-info/METADATA", "Version: 1\n")

    with pytest.raises(validator.ArtifactValidationError, match="2 METADATA files"):
        # Private: public ``main`` refuses a checkout import, so it never reaches this check here.
        validator._assert_wheel_matches_install(wheel, set())


def test_packaged_docs_are_expected_resources(validator):
    """The image build asserts every shipped doc copy is in the installed wheel."""
    from booley.runtime.images import packaged_docs

    expected = {f"booley/data/docs/{Path(source).name}" for source in packaged_docs.SHIPPED_DOCS}
    assert expected <= validator.EXPECTED_RESOURCES


def test_scaffold_templates_are_expected_resources(validator):
    """Every starter-file template is listed, and the validator requires it in the wheel."""
    from booley.core.resources import package_data_dir
    from booley.harness.setup.scaffold import SCAFFOLD_TEMPLATE_DIR, SCAFFOLD_TEMPLATES

    shipped = {path.name for path in (package_data_dir() / SCAFFOLD_TEMPLATE_DIR).iterdir()}
    assert shipped == set(SCAFFOLD_TEMPLATES)
    expected = {f"booley/data/scaffold/{name}" for name in SCAFFOLD_TEMPLATES}
    assert expected <= validator.EXPECTED_RESOURCES


def test_expected_resources_and_package_data_stay_under_data(validator) -> None:
    repo_root = Path(__file__).parents[2]
    assert all(resource.startswith("booley/data/") for resource in validator.EXPECTED_RESOURCES)
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    package_data = pyproject["tool"]["setuptools"]["package-data"]["booley"]
    assert all(pattern.startswith("data/") for pattern in package_data)
    assert not (repo_root / "src" / "booley" / "dev_support").exists()
