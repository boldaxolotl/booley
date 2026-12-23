"""Project endpoint admission validates source text without importing custom code."""

from __future__ import annotations

import logging

import pytest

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
