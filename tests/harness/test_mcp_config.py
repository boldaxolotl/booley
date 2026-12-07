"""Tests for harness.mcp_config — Codex/Claude MCP config generation."""

from __future__ import annotations

import os
import sys
import tomllib
from types import ModuleType

import pytest

from booley.runtime.mcp_config import generate_codex_config
from tests.codex_config_support import tomlkit_copy
from tests.subprocess_budget import run_bounded_child

WARNING_KEY = "suppress_unstable_features_warning"
INSTALL_ERROR = r"installation.*tomlkit>=0\.15\.2.*TOML1\.1"
# Invalid user text or a bad root value must not matter when the install is broken.
USER_SOURCES = (" ", "broken=[", f"{WARNING_KEY}=false\n")


def _break_tomlkit(monkeypatch, failure):
    """Make the editor unusable the way an incompatible installation would."""
    if failure == "missing":
        monkeypatch.setitem(sys.modules, "tomlkit", None)
    elif failure == "broken":
        monkeypatch.setitem(sys.modules, "tomlkit", ModuleType("tomlkit"))  # no __version__
    else:  # a copy of the real tomlkit that reports an old version (parsing still works)
        monkeypatch.setitem(sys.modules, "tomlkit", tomlkit_copy("0.13.2"))


@pytest.mark.parametrize("failure", ["missing", "broken", "too-old"])
def test_codex_parser_installation_failure_is_not_scratch_repair(monkeypatch, caplog, failure):
    _break_tomlkit(monkeypatch, failure)
    # Fresh generation never parses, so it still works.
    assert f"{WARNING_KEY} = true" in generate_codex_config()
    assert f"{WARNING_KEY} = true" in generate_codex_config(existing_config="")
    for source in USER_SOURCES:
        with pytest.raises(RuntimeError, match=INSTALL_ERROR) as error:
            generate_codex_config(existing_config=source)
        assert error.value.__cause__ is not None
    assert "malformed" not in caplog.text


@pytest.mark.parametrize("version", ["0.15.2", "0.16.0rc1", "1.0.0.dev3"])
def test_codex_editor_accepts_suffixed_versions(monkeypatch, version):
    monkeypatch.setitem(sys.modules, "tomlkit", tomlkit_copy(version))
    generated = generate_codex_config(existing_config=f"{WARNING_KEY}=false\n")
    assert tomllib.loads(generated)[WARNING_KEY] is False


def test_blocked_tomlkit_does_not_break_booley_import_graph_or_claude_route(tmp_path):
    script = """
import importlib.abc
import inspect
import sys
strict = True
class BlockTomlkit(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "tomlkit" or fullname.startswith("tomlkit."):
            importer = next(frame.frame.f_globals.get("__name__", "")
                            for frame in inspect.stack()[1:]
                            if not frame.frame.f_globals.get("__name__", "").startswith("importlib"))
            if strict and importer.startswith("booley."):
                raise AssertionError("Booley eagerly imported tomlkit: " + importer)
            raise ImportError("blocked tomlkit import")
sys.meta_path.insert(0, BlockTomlkit())
from booley.runtime import mcp_config
from booley.runtime.session import incontainer_setup
from booley.harness import incontainer_register
import booley.mcp.server
assert isinstance(mcp_config.http_port(), int)
for name in ("upsert_claude", "deploy_skills", "deploy_host_skills"):
    setattr(incontainer_setup, name, lambda *args: 0)
incontainer_setup.apply_stored_credential = lambda *args: "none"
incontainer_setup._apply_claude_permission_mode = lambda *args: "current"
incontainer_setup._apply_claude_first_run = lambda *args, **kwargs: "current"
assert incontainer_setup.register("claude").startswith("claude:current")
assert "tomlkit" not in sys.modules
strict = False  # the Codex route legitimately needs tomlkit and must fail clearly
try:
    mcp_config.generate_codex_config(existing_config="x = 1\\n")
except RuntimeError as error:
    assert "tomlkit>=0.15.2" in str(error)
else:
    raise AssertionError("Codex route accepted a missing tomlkit")
"""
    result = run_bounded_child(
        [sys.executable, "-c", script],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path), "HOME": str(tmp_path)},
    )
    assert result.returncode == 0, result.stdout + result.stderr


def _text_only_destination(tmp_path, monkeypatch):
    """Return a writer of the text-only Codex config and the destination it regenerates."""
    from booley.core.models import AgentCallParams
    from booley.runtime.agents import prepare_codex_text_only

    monkeypatch.setenv("HOME", str(tmp_path / "ambient"))
    original = tmp_path / "original"
    original.mkdir()
    (original / "models_cache.json").write_text('{"models":[{"slug":"chosen"}]}')
    params = AgentCallParams(
        prompt="Explain", model="chosen", cwd=tmp_path, text_only=True, nested_mcp_tools=["lint"]
    )

    def create():
        prepare_codex_text_only(["codex", "exec", "-"], params, {"CODEX_HOME": str(original)})

    create()
    return create, tmp_path / ".text-only-codex" / "config.toml"


@pytest.mark.parametrize("failure", ["missing", "broken", "too-old", "nonbool"])
def test_writer_invalid_or_incompatible_config_preserves_destination(
    tmp_path, monkeypatch, caplog, failure
):
    create, config = _text_only_destination(tmp_path, monkeypatch)
    value = b'"invalid"' if failure == "nonbool" else b"false"
    source = WARNING_KEY.encode() + b"=" + value + b"\nfeatures={\n mcp_2026_07_28=true,\n}\n"
    config.write_bytes(source)
    if failure == "nonbool":
        error_type, message = ValueError, "boolean"
    else:
        _break_tomlkit(monkeypatch, failure)
        error_type, message = RuntimeError, INSTALL_ERROR
    with pytest.raises(error_type, match=message):
        create()
    assert config.read_bytes() == source
    assert "malformed" not in caplog.text


_PROXY_VARIABLES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "NO_PROXY",
    "no_proxy",
)
_PROXY_ENV = {
    "HTTPS_PROXY": "http://booley-proxy:8080",
    "https_proxy": "http://booley-proxy:8080",
    "NO_PROXY": "localhost",
    "no_proxy": "localhost",
}
# Codex replaces the MCP child's environment, so the child gets exactly this baseline.
_BASELINE_ENV = {
    "PATH": "/home/agent/.local/bin:/usr/local/bin:/usr/bin:/bin",
    "HOME": "/home/agent",
    "PYTHONUSERBASE": "/home/agent/.local",
    "BOOLEY_MCP_NESTED": "1",
    "CODEX_MCP_PROTOCOL_VERSION": "2026-07-28",
}


@pytest.mark.parametrize(
    ("environment", "arguments", "expected"),
    [
        pytest.param({}, {}, {}, id="baseline"),
        pytest.param(
            {"PATH": "/opt/riscv/bin:/usr/bin"}, {}, {"PATH": "/opt/riscv/bin:/usr/bin"}, id="path"
        ),
        # Windows variable names ignore case, so both spellings are set and expected.
        pytest.param(_PROXY_ENV, {}, _PROXY_ENV, id="proxy"),
        pytest.param(
            {},
            {"enabled_mcp_tools": ["mutation", "reviewer"]},
            {"BOOLEY_MCP_TOOLS": "mutation,reviewer"},
            id="allowlist",
        ),
        pytest.param(
            {}, {"enabled_mcp_tools": []}, {"BOOLEY_MCP_TOOLS": ""}, id="empty-allowlist"
        ),
        pytest.param(
            {},
            {"extra_env": {"BOOLEY_SLUG": "test", "HOME": "/custom"}},
            {"BOOLEY_SLUG": "test", "HOME": "/custom"},
            id="extra-env",
        ),
    ],
)
def test_generated_config_starts_the_booley_server_with_its_whole_environment(
    monkeypatch, environment, arguments, expected
):
    monkeypatch.setenv("PATH", "")
    for variable in _PROXY_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    for variable, value in environment.items():
        monkeypatch.setenv(variable, value)

    parsed = tomllib.loads(generate_codex_config(**arguments))

    assert parsed[WARNING_KEY] is True
    assert parsed["features"]["mcp_2026_07_28"] is True
    server = parsed["mcp_servers"]["booley"]
    assert set(server) == {"command", "args", "tool_timeout_sec", "env"}
    assert (server["command"], server["args"]) == ("python", ["-m", "booley.mcp.server"])
    assert server["env"] == {**_BASELINE_ENV, **expected}


@pytest.mark.parametrize("value", ['"bad"', "1", "[]", "{}"])
@pytest.mark.parametrize("layout", ["", "other={\n x=true,\n}\n"])
def test_generator_rejects_invalid_explicit_preference(value, layout):
    with pytest.raises(ValueError, match=rf"{WARNING_KEY}.*boolean"):
        generate_codex_config(existing_config=f"{WARNING_KEY}={value}\n{layout}")


@pytest.mark.parametrize(
    "source",
    [f'{WARNING_KEY}="', "features={\n x=true,", "x={\n a=1,\n a=2,\n}", "features={\n x=???\n}"],
)
def test_generator_heals_interrupted_scratch_config(source, caplog):
    result = tomllib.loads(generate_codex_config(existing_config=source))
    assert result[WARNING_KEY] is True
    assert "preference" in caplog.text and "malformed" in caplog.text


# Existing destination text -> expected root preference. TOML 1.1 forms included.
PREFERENCE_CASES = {
    "missing": ("", True),
    "root-false": (f"{WARNING_KEY} = false # choice\n", False),
    "root-true": (f"{WARNING_KEY} = true\n", True),
    "quoted-key": (f'"{WARNING_KEY}"=false\nfeatures = {{\n mcp_2026_07_28=true,\n}}\n', False),
    "decoy-comment": (f"# {WARNING_KEY} = false\n", True),
    "decoy-table-key": (f"[features]\n{WARNING_KEY}=false\n", True),
    "decoy-nested-key": (f"other = {{\n {WARNING_KEY}=false,\n}}\n", True),
}


@pytest.mark.parametrize("case", PREFERENCE_CASES)
def test_writer_keeps_root_warning_preference(tmp_path, monkeypatch, caplog, case):
    create, config = _text_only_destination(tmp_path, monkeypatch)
    source, expected = PREFERENCE_CASES[case]
    config.write_bytes(source.encode())
    create()
    generated = config.read_bytes()
    assert tomllib.loads(generated.decode())[WARNING_KEY] is expected
    # Regenerating from the result is a fixed point.
    create()
    assert config.read_bytes() == generated
    assert "malformed" not in caplog.text
