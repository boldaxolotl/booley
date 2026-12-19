"""Project endpoint admission validates source text without importing custom code."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from booley.harness import doctor
from booley.mcp.endpoint_validation import validate_custom_endpoints


@pytest.fixture
def project(tmp_path):
    data = tmp_path / ".booley"
    (data / "config" / "mcp_tools").mkdir(parents=True)
    return tmp_path, data


def _endpoint(data, *, name="custom_check", base="McpTool", extra=""):
    source = (
        "raise AssertionError('custom endpoint must not be imported')\n"
        f"class Custom({base}):\n"
        f"    name = {name!r}\n"
        "    description = 'Check the design'\n" + extra
    )
    (data / "config" / "mcp_tools/custom.py").write_text(source, encoding="utf-8")


def _warnings(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    "declaration,warns",
    [
        ("    sandbox = 'host'\n", True),
        ("    sandbox: str = 'host'\n", True),
        ("    sandbox = 42\n", False),
        ("    sandbox: str\n", False),
        ("    sandbox = alias = 'host'\n", False),
        ("    unrelated: str = 'host'\n", False),
        ("    satisfies = []\n", False),  # satisfies is no longer read (#4422)
        ("    satisfies = ['missing_gate']\n", False),
    ],
)
def test_only_literal_sandbox_metadata_warns(project, caplog, declaration, warns):
    root, data = project
    _endpoint(data, extra=declaration)

    assert validate_custom_endpoints(root) == []
    (warning,) = _warnings(caplog) if warns else ("",)
    assert len(_warnings(caplog)) == int(warns)
    if warns:
        assert "delete the retired sandbox metadata" in warning
        assert "endpoints run in the Sandbox" in warning


_NO_SUBCLASS_REASON = (
    "no McpTool, BooleyFlow or Specialist subclass with plain string literal name and description"
)
_NO_SUBCLASS_FIX = (
    "make `name` and `description` plain string literals on an McpTool, "
    "BooleyFlow or Specialist subclass"
)


@pytest.mark.parametrize(
    "source,reason,fix",
    [
        (
            "x = 1\nclass Invalid(:\n",
            "Python syntax error on line 2: invalid syntax",
            "fix the syntax error",
        ),
        ("class Ordinary:\n    name = 'ordinary'\n", _NO_SUBCLASS_REASON, _NO_SUBCLASS_FIX),
        (
            "class Custom(McpTool):\n    name = 'missing_description'\n",
            _NO_SUBCLASS_REASON,
            _NO_SUBCLASS_FIX,
        ),
        (
            None,
            "name 'lint' collides with the built-in endpoint 'lint'",
            "rename the class's `name` attribute",
        ),
    ],
    ids=["syntax-error", "no-subclass", "missing-description", "builtin-collision"],
)
def test_skipped_endpoint_is_returned_with_reason_and_fix(project, source, reason, fix):
    root, data = project
    if source is None:
        _endpoint(data, name="lint")
    else:
        (data / "config" / "mcp_tools/custom.py").write_text(source, encoding="utf-8")
    skipped = validate_custom_endpoints(root)
    assert [(s.file, s.reason, s.fix) for s in skipped] == [("custom.py", reason, fix)]


def test_disabled_flow_and_private_files_are_not_validated(project, caplog):
    root, data = project
    _endpoint(data, base="BooleyFlow", name="lint")
    (data / "config" / "booley.toml").write_text("[flows.lint]\nenabled = false\n")
    (data / "config" / "mcp_tools/_ignored.py").write_text("invalid syntax !")
    assert validate_custom_endpoints(root) == []
    assert _warnings(caplog) == []


@pytest.mark.parametrize(
    "config,message",
    [
        ("[broken", "Cannot read"),
        ("[mcp_tools.custom_check]\nenabled = true\n", "is retired"),
        ("[specialists]\nreviewer = false\n", "specialists.reviewer"),
    ],
)
def test_invalid_endpoint_configuration_fails_closed(project, config, message):
    root, data = project
    (data / "config" / "booley.toml").write_text(config)
    with pytest.raises(ValueError, match=message):
        validate_custom_endpoints(root)


def test_project_without_custom_endpoint_directory_is_valid(project):
    root, data = project
    (data / "config" / "mcp_tools").rmdir()
    assert validate_custom_endpoints(root) == []


def _source_checkout(_tmp_path: Path, _monkeypatch: pytest.MonkeyPatch) -> Path:
    return Path(doctor.__file__).resolve().parents[3]


def _skipped_files(tmp_path: Path, _monkeypatch: pytest.MonkeyPatch) -> Path:
    tools = tmp_path / ".booley" / "config" / "mcp_tools"
    tools.mkdir(parents=True)
    (tools / "broken.py").write_text("x = 1\nclass Invalid(:\n", encoding="utf-8")
    (tools / "ordinary.py").write_text(
        "class Ordinary:\n    name = 'ordinary'\n", encoding="utf-8"
    )
    return tmp_path


def _external_booley_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "design"
    root.mkdir()
    external = tmp_path / "external-project-data"
    (external / "config" / "mcp_tools").mkdir(parents=True)
    (external / "criteria.toml").write_bytes(b'[lint_clean]\ndescription = "Left over"\n')
    _endpoint(external)
    monkeypatch.setenv("BOOLEY_DIR", str(external))
    return root


@pytest.mark.parametrize(
    ("layout", "expected"),
    [
        pytest.param(
            _source_checkout,
            [
                (
                    "fail",
                    "run Doctor from the Project's workspace, not a Booley source checkout",
                    True,
                )
            ],
            id="source-checkout",
        ),
        pytest.param(
            _skipped_files,
            [
                (
                    "warn",
                    "project.custom-endpoint-skipped",
                    "broken.py",
                    "custom endpoint broken.py skipped: "
                    "Python syntax error on line 2: invalid syntax",
                    "fix the syntax error",
                ),
                (
                    "warn",
                    "project.custom-endpoint-skipped",
                    "ordinary.py",
                    f"custom endpoint ordinary.py skipped: {_NO_SUBCLASS_REASON}",
                    _NO_SUBCLASS_FIX,
                ),
            ],
            id="one-warning-per-skipped-file",
        ),
        pytest.param(
            _external_booley_directory,
            [("pass", "custom endpoints validated")],
            id="external-booley-directory",
        ),
    ],
)
def test_doctor_reports_custom_endpoint_validation(tmp_path, monkeypatch, layout, expected):
    root = layout(tmp_path, monkeypatch)
    outcomes: list[tuple[object, ...]] = []

    def warn(finding, fix=""):
        outcomes.append(("warn", finding.check_id, finding.subject, str(finding), fix))

    def fail(message, fix=""):
        refused = "Source Checkout cannot be initialized or used as a Project" in message
        outcomes.append(("fail", fix, refused))

    # Private: a whole Doctor run refuses a Source Checkout and an invalid Project before
    # its Project checks, so only the check itself reaches these outcomes.
    doctor._check_custom_endpoints(
        root, lambda message: outcomes.append(("pass", message)), warn, fail
    )

    assert outcomes == expected
    if layout is _external_booley_directory:
        assert not (root / ".booley").exists()  # nothing written beside the Project Root
