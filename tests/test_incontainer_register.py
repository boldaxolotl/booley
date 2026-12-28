"""Tests for the in-container MCP registrar (HTTP transport)."""

from __future__ import annotations

import builtins
import functools
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import tomli

from booley.harness import incontainer_register as entry
from booley.harness import incontainer_t3
from booley.mcp import catalog
from booley.runtime import auth_token, paths, sandbox_spec
from booley.runtime.session import incontainer_setup as reg
from tests.codex_config_support import count_parses, tomlkit_copy
from tests.harness.agent_auth_support import pin_venue
from tests.mcp_server_launch_fake import McpServerLaunchFake
from tests.signin_text import SIGN_IN
from tests.t3_cli_fake import write_t3_server_cli
from tests.t3code_fake import serve_t3_code, step_t3_clock, t3_listener, write_t3_runtime
from tests.time_budget import scaled

_GATEWAY_KEYS = (
    "BOOLEY_GATEWAY_URL",
    "BOOLEY_GATEWAY_TOKEN",
    "BOOLEY_GATEWAY_TOKEN_COMMAND",
    "BOOLEY_GATEWAY_MODEL",
    "BOOLEY_GATEWAY_EFFORT",
)
_START_ENV = (
    *sorted(auth_token.CREDENTIAL_ENV_KEYS),
    *_GATEWAY_KEYS,
    "BOOLEY_AGENT_APP",
    "BOOLEY_AGENT_CLIS",
    "BOOLEY_PRIMARY_AUTH",
    "BOOLEY_CONTAINER",
    "BOOLEY_T3_BASE_DIR",
    "BOOLEY_MCP_DEVELOPER_AGENT",
    "CODEX_HOME",
    "RTL_PROJECT_ROOT",
)
# Bound before the autouse stubs below replace them, for the tests of the UI start.
_REAL_ENSURE_T3_SERVER = reg.ensure_t3_server
_REAL_ENSURE_DASHBOARD_SERVER = getattr(reg, "ensure_dashboard_server", None)


@pytest.fixture(autouse=True)
def first_run(tmp_path_factory, monkeypatch):
    """Every test is a Sandbox start: a fresh home, Project and Booley Directory, no credential.

    The Project is the working directory and the Booley Directory is an isolated directory
    whose name is non-ASCII and astral, so every Codex trust key it gets must be a TOML,
    not a JSON, escape (#2258). The MCP server launch is the shared command fake; the
    automatic Doctor is a detached worker, so a stand-in records whether the server
    already served.
    """
    for name in _START_ENV:
        monkeypatch.delenv(name, raising=False)
    home, project, booley = (
        tmp_path_factory.mktemp(name)
        for name in ("home", "project", "booley-caf\u00e9-\U0001f600")
    )
    (booley / "config").mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(project)
    for name, value in (("PWD", project), ("HOME", home), ("BOOLEY_DIR", booley)):
        monkeypatch.setenv(name, str(value))
    # The server log's default is one fixed host path and no entry point sets it; each start
    # gets its own, with the real function running.
    log = str(home.parent / f"{home.name}-server.log")
    start = functools.partial(reg.ensure_http_server, log_path=log)
    monkeypatch.setattr(reg, "ensure_http_server", start)
    doctor: list[bool] = []
    with McpServerLaunchFake.installed(monkeypatch) as server:
        monkeypatch.setattr(
            entry, "launch_auto_doctor", lambda: doctor.append(server.listening) or "started"
        )
        keys = (str(project.resolve()), str(booley.resolve()))
        yield SimpleNamespace(
            home=home,
            project=project,
            root=keys[0],
            booley=keys[1],
            booley_dir=booley,
            keys=keys,
            server=server,
            doctor=doctor,
        )


def _agent_configs():
    """The bytes of each Agent CLI config T3 Code's provider checks read; ``None`` when absent."""
    home = reg.agent_home()
    paths = (reg.claude_config_path, reg.claude_settings_path, reg.codex_config_path)
    return tuple(p.read_bytes() if (p := where(home)).is_file() else None for where in paths)


@pytest.fixture(autouse=True)
def _t3_code_answers(monkeypatch):
    """No test here starts the real `t3` or `booley dashboard`: both already answer.

    The T3 Code fake replaces the port and descriptor probes and the `subprocess` that the
    MCP server launch fake drives, so only the T3 Code start tests install it, through `_t3_code`.
    Returns what each stubbed T3 Code start found in the Agent CLI configs.
    """
    found = []
    monkeypatch.setattr(
        reg, "ensure_t3_server", lambda _root: found.append(_agent_configs()) or "running"
    )
    monkeypatch.setattr(reg, "ensure_dashboard_server", lambda _root: "running", raising=False)
    return found


_MIGRATING = "ServerOwnsDatabaseError"  # `t3 serve` still migrates its new database


def _t3_code(monkeypatch, **kwargs):
    """Run the real T3 Code and Dashboard starts against the T3 Code fake; return the fake."""
    monkeypatch.setattr(reg, "ensure_t3_server", _REAL_ENSURE_T3_SERVER)
    monkeypatch.setattr(
        reg, "ensure_dashboard_server", _REAL_ENSURE_DASHBOARD_SERVER, raising=False
    )
    return serve_t3_code(monkeypatch, **kwargs)


def _main(capsys) -> tuple[int, str]:
    """Run the registrar hook; return its exit code and what it printed to stderr."""
    try:
        entry.main()
    except SystemExit as exited:
        return exited.code, capsys.readouterr().err
    return 0, capsys.readouterr().err


def _seed_codex(home, content):
    """Write *content* (str or bytes) as the Codex config, byte for byte."""
    path = reg.codex_config_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    return path


def _files(home):
    """Every file and link under *home* (a deployed skill is a link to a directory)."""
    return [path for path in home.rglob("*") if path.is_symlink() or not path.is_dir()]


@pytest.mark.parametrize("existing", [None, 'model="existing"\n', "broken=["])
@pytest.mark.parametrize("failure", ["missing", "broken-import", "too-old", "no-version"])
def test_codex_incompatible_editor_fails_before_any_write(
    tmp_path, monkeypatch, existing, failure
):
    path = reg.codex_config_path(tmp_path)
    if existing is not None:
        _seed_codex(tmp_path, existing)
    real_import = builtins.__import__

    def import_editor(name, *args, **kwargs):
        if name == "tomlkit" and failure == "broken-import":
            raise ImportError("partial editor installation")
        return real_import(name, *args, **kwargs)

    editor = {
        "missing": None,
        "too-old": tomlkit_copy("0.13.2"),
        "no-version": tomlkit_copy("dev"),
    }.get(failure)
    monkeypatch.setattr(builtins, "__import__", import_editor)
    monkeypatch.setitem(sys.modules, "tomlkit", editor)

    with pytest.raises(RuntimeError, match=r"installation.*tomlkit>=0\.15\.2") as error:
        reg.register("codex", home=tmp_path)

    assert "repair this file" not in str(error.value)
    assert _files(tmp_path) == ([] if existing is None else [path])
    assert existing is None or path.read_text(encoding="utf-8") == existing


def test_codex_registration_accepts_a_suffixed_editor_version(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "tomlkit", tomlkit_copy("0.16.0rc1"))

    assert reg.register("codex", home=tmp_path).startswith("codex:written")


# ===========================================================================
# The registrar hook (main)
# ===========================================================================


def test_hook_starts_the_server_registers_and_then_launches_doctor(first_run, monkeypatch, capsys):
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")
    monkeypatch.delenv("PWD")  # without its spelling, the hook trusts its working directory

    code, err = _main(capsys)

    assert code == 0
    assert (
        "booley incontainer-register: server:started t3:running" in err
        and "health:started claude:written" in err
    )
    assert "worktrees:" not in err
    # Doctor checks the server, so it launches only once the server serves.
    assert first_run.doctor == [True]
    projects = _claude_config(first_run.home)["projects"]
    for key in first_run.keys:
        assert projects[key]["hasTrustDialogAccepted"] is True


@pytest.mark.parametrize("app", ["none", "", "gemini"])
def test_hook_without_an_agent_cli_starts_and_writes_nothing(first_run, monkeypatch, capsys, app):
    monkeypatch.setenv("BOOLEY_AGENT_APP", app)

    code, err = _main(capsys)

    assert code == 0 and "server:skipped" in err
    assert first_run.server.launches == []
    assert not list(first_run.home.iterdir())


@pytest.mark.parametrize(
    ("name", "registered", "fake", "expected"),
    [
        pytest.param(None, None, {}, ("started", 1, 0, "work", 0), id="registered"),
        pytest.param(None, "work", {}, ("started", 1, 0, "work", 0), id="already-registered"),
        pytest.param(
            None,
            None,
            {"add_replies": [(78, "not ready"), (1, _MIGRATING), (1, "", _MIGRATING), (0, "")]},
            ("started", 4, 0, None, 0),
            id="server-not-ready",
        ),
        pytest.param(
            None,
            None,
            {"add_replies": [(1, "boom")]},
            ("unregistered", 1, 0, None, 1),
            id="refused",
        ),
        pytest.param(
            None,
            None,
            {"add_replies": [OSError("boom")]},
            ("unregistered", 1, 0, None, 1),
            id="run-error",
        ),
        pytest.param("picorv32", None, {}, ("started", 1, 0, "picorv32", 0), id="titled"),
        pytest.param("picorv32", "work", {}, ("started", 1, 1, "picorv32", 0), id="retitled"),
        pytest.param(
            "picorv32", "picorv32", {}, ("started", 1, 1, "picorv32", 0), id="already-named"
        ),
        pytest.param(
            "picorv32",
            "work",
            {"rename_reply": (1, "boom")},
            ("started", 1, 1, "work", 1),
            id="rename-refused",
        ),
        pytest.param(
            "picorv32",
            "work",
            {"rename_reply": OSError("boom")},
            ("started", 1, 1, "work", 1),
            id="rename-run-error",
        ),
    ],
)
def test_ensure_t3_server_registers_the_project_under_its_name(
    tmp_path, monkeypatch, capsys, name, registered, fake, expected
):
    status, adds, renames, title, lines = expected
    project, booley = tmp_path / "work", tmp_path / ".booley"
    project.mkdir()
    (booley / "config").mkdir(parents=True, exist_ok=True)
    if name:
        (booley / "config" / "booley.toml").write_bytes(f'[project]\nname = "{name}"\n'.encode())
    monkeypatch.setenv("BOOLEY_DIR", str(booley))
    registrations = {str(project): registered} if registered else {}
    volume = tmp_path / "t3-volume"
    t3 = _t3_code(monkeypatch, projects=registrations, volume=volume, **fake)
    stale = write_t3_runtime(volume, pid=4_194_305, port=3773, environment_id="env-fake")

    assert reg.ensure_t3_server(project) == status
    assert t3.replaced_records == [stale]  # untouched until T3 Code replaced it
    base = ["--base-dir", reg.T3_BASE_DIR]
    assert t3.renamed == [["t3", "project", "rename", *base, str(project), name]] * renames
    add = ["t3", "project", "add", *base, *(["--title", name] if name else []), str(project)]
    assert t3.added == [add] * adds
    assert t3.projects.get(str(project)) == title
    assert t3.checked == [["t3", "policy", "check", "/etc/t3code/policy.json"]]
    err = capsys.readouterr().err
    assert "boom" not in err and err.count("\n") == lines


@pytest.mark.parametrize(
    "overrun",
    [pytest.param(0.01, id="pause-reaches-deadline"), pytest.param(0.05, id="sleep-wakes-late")],
)
def test_t3_code_registration_stops_at_its_deadline_while_t3_serve_migrates(
    first_run, tmp_path, monkeypatch, capsys, overrun
):
    now = step_t3_clock(monkeypatch, overrun=overrun)
    replies = [(1, _MIGRATING)] * 999
    t3 = _t3_code(monkeypatch, running=True, volume=tmp_path / "t3", add_replies=replies)

    assert reg.ensure_t3_server(first_run.project) == "unregistered"
    assert capsys.readouterr().err == "T3 Code project registration failed (exit 1)\n"
    timeouts = t3.add_timeouts  # every attempt started, and was bounded, within the deadline
    assert now[0] >= 29.6 and min(timeouts) > 0
    assert all(i * (0.2 + overrun) + left <= 30 + 1e-9 for i, left in enumerate(timeouts))


@pytest.mark.skipif(sys.platform == "win32", reason="the Sandbox's base directory is a symlink")
@pytest.mark.parametrize("restart", ["kept", "removed", "directory", "elsewhere"])
def test_t3_code_keeps_its_state_under_the_projects_base_dir(
    tmp_path, monkeypatch, capsys, restart
):
    volume, alias = tmp_path / "t3-volume", tmp_path / "t3-alias"
    volume.mkdir()
    (tmp_path / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".booley" / "config" / "booley.toml").write_bytes(b'[project]\nname = "chip"\n')
    monkeypatch.setattr(reg, "T3_BASE_DIR", str(volume))  # a host test has no volume mount
    monkeypatch.setenv("BOOLEY_T3_BASE_DIR", str(alias))
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / ".booley"))
    t3 = _t3_code(monkeypatch, volume=volume)
    browser = volume / "tools/chrome-headless-shell/linux64/1.2.3.4/chrome-headless-shell"
    image_browser = (tmp_path / "sandbox-image/chrome/chrome-headless-shell").resolve()
    assert reg.ensure_t3_server(tmp_path) == "started"
    assert browser.resolve() == image_browser
    assert t3.served[0][t3.served[0].index("--base-dir") + 1] == str(alias)
    assert t3.serve_stdouts == [subprocess.DEVNULL]  # the pairing token T3 prints reaches no log
    record = (volume / "userdata" / "server-runtime.json").read_bytes()

    t3.running = False  # the container stopped
    if restart != "kept":
        alias.unlink()  # a recreated container has a fresh home
    if restart == "directory":
        alias.mkdir()
    elif restart == "elsewhere":
        alias.symlink_to(tmp_path)
    status = reg.ensure_t3_server(tmp_path)

    if restart in ("directory", "elsewhere"):
        assert status == "failed" and len(t3.served) == 1
        assert f"T3 Code not started: cannot link {alias} to" in capsys.readouterr().err
        return
    assert status == "started" and t3.replaced_records == [record]  # found in the volume
    assert browser.resolve() == image_browser
    reg.create_t3_pairing("http://127.0.0.1:1")
    commands = [*t3.served, *t3.added, *t3.renamed, *t3.paired]
    assert [cmd[cmd.index("--base-dir") + 1] for cmd in commands] == [str(alias)] * 6


@pytest.mark.skipif(sys.platform == "win32", reason="the preview browser is a symlink")
@pytest.mark.parametrize(
    ("case", "linked", "report"),
    [
        ("match", True, ""),
        ("updated", True, ""),
        ("mismatch", False, "expects headless Chrome 9.9.9.9, the Sandbox Image ships 1.2.3.4"),
        ("downloaded", False, ""),
        ("unrecorded", False, "T3 Code's preview browser not linked: "),
    ],
    ids=["match", "updated", "mismatch", "downloaded", "unrecorded"],
)
def test_t3_code_starts_with_the_images_preview_browser(
    tmp_path, monkeypatch, capsys, case, linked, report
):
    volume = tmp_path / "t3-volume"
    _t3_code(monkeypatch, volume=volume)
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / ".booley"))
    record = tmp_path / "sandbox-image/preview-browser-version"
    entry = volume / "tools/chrome-headless-shell/linux64/1.2.3.4"
    if case == "mismatch":
        record.write_bytes(b"9.9.9.9\n")
    elif case == "unrecorded":
        record.unlink()
    elif case == "updated":  # an older image's link, kept on the volume
        entry.parent.mkdir(parents=True)
        (entry.parent / "1.0.0.0").symlink_to(tmp_path / "sandbox-image/chrome")
    elif case == "downloaded":  # T3 Code's own earlier download
        entry.mkdir(parents=True)

    assert reg.ensure_t3_server(tmp_path) == "started"

    assert entry.is_symlink() == linked
    assert entry.exists() == (linked or case == "downloaded")
    err = capsys.readouterr().err
    assert report in err
    assert ("preview" in err) == bool(report)


@pytest.mark.skipif(sys.platform == "win32", reason="the Sandbox's base directory is a symlink")
def test_a_pairing_before_any_start_links_the_projects_base_dir(tmp_path, monkeypatch):
    """`t3` would otherwise make a directory there, and every later start would refuse it."""
    volume, alias = tmp_path / "t3-volume", tmp_path / "t3-alias"
    monkeypatch.setattr(reg, "T3_BASE_DIR", str(volume))  # a host test has no volume mount
    monkeypatch.setenv("BOOLEY_T3_BASE_DIR", str(alias))
    t3 = _t3_code(monkeypatch, check_reply=(77, "unknown driver"))
    assert reg.ensure_t3_server(tmp_path) == "policy-rejected"

    assert reg.create_t3_pairing("http://127.0.0.1:1").returncode == 0
    assert alias.readlink() == volume and str(alias) in t3.paired[0]


@pytest.mark.skipif(sys.platform == "win32", reason="NTFS would allocate the sparse log files")
def test_t3_code_restarts_with_its_logs_cut_to_the_cap(tmp_path, monkeypatch, capsys):
    volume = tmp_path / "t3-volume"
    t3 = _t3_code(monkeypatch, volume=volume)
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / ".booley"))
    userdata = volume / "userdata"
    logs = userdata / "logs"
    data = ["statev2.sqlite", "statev2.sqlite-wal", "statev2.sqlite-shm", "secrets/pairing"]
    data = [userdata / name for name in data]
    for path in data:
        _write_dated(path, 0, path.name.encode())

    assert reg.ensure_t3_server(tmp_path) == "started"  # no log directory yet
    assert "not pruned" not in capsys.readouterr().err

    t3.running = False  # the container stopped
    snapshot = logs / "server-1-0.heapsnapshot"
    _write_dated(snapshot, 0, b"heap")
    oldest = logs / "provider" / "events.thread-a.log.1"
    newest = ["server.trace.ndjson.1", "terminals/term.log", "server.trace.ndjson"]
    newest = [logs / name for name in newest]
    for mtime, path in enumerate([oldest, *newest], start=1):
        _write_dated(path, mtime, size=60_000_000)

    assert reg.ensure_t3_server(tmp_path) == "started"
    assert {path for path in logs.rglob("*") if path.is_file()} == {*newest, snapshot}
    assert sum(path.stat().st_size for path in newest) <= 200_000_000
    assert [path.read_bytes() for path in data] == [path.name.encode() for path in data]
    assert snapshot.read_bytes() == b"heap"


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs a POSIX directory mode that stops the deletion",
)
def test_t3_code_starts_when_its_logs_cannot_be_pruned(tmp_path, monkeypatch, capsys):
    volume = tmp_path / "t3-volume"
    _t3_code(monkeypatch, volume=volume)
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / ".booley"))
    logs = volume / "userdata" / "logs"
    _write_dated(logs / "server.trace.ndjson", 1, size=250_000_000)
    logs.chmod(0o500)
    try:
        assert reg.ensure_t3_server(tmp_path) == "started"
    finally:
        logs.chmod(0o700)
    assert "T3 Code logs not pruned" in capsys.readouterr().err


def _write_dated(path: Path, mtime: int, content: bytes = b"", *, size: int | None = None) -> None:
    """Write *path* with a fixed modification time; *size* extends it sparsely."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as file:
        file.write(content)
        if size is not None:
            file.truncate(size)
    os.utime(path, (mtime, mtime))


@pytest.mark.parametrize(
    ("listener", "pid", "port_offset", "status"),
    [
        pytest.param("env-own", "live", 0, "running", id="own"),
        pytest.param("env-other", "live", 0, "port-taken", id="other-base"),
        pytest.param("not-t3", "live", 0, "port-taken", id="not-t3"),
        pytest.param("drip", "live", 0, "port-taken", id="drip"),
        pytest.param("banner", "live", 0, "port-taken", id="banner"),
        pytest.param("nested", "live", 0, "port-taken", id="nested"),
        pytest.param("oversized", "live", 0, "port-taken", id="oversized"),
        pytest.param("env-own", None, 0, "port-taken", id="no-record"),
        pytest.param("env-own", 4_194_305, 0, "port-taken", id="dead-pid"),
        pytest.param("env-own", "live", 1, "port-taken", id="wrong-port"),
    ],
)
def test_only_its_own_t3_code_on_the_port_counts_as_running(
    first_run, tmp_path, monkeypatch, capsys, listener, pid, port_offset, status
):
    volume = tmp_path / "t3-volume"
    monkeypatch.setattr(reg, "T3_BASE_DIR", str(volume))
    t3 = _t3_code(monkeypatch, running=True, real_probes=True, volume=volume)
    with t3_listener(listener) as port:
        monkeypatch.setattr(reg, "T3_PORT", port)  # a test cannot bind T3 Code's fixed port
        write_t3_runtime(
            volume,
            pid=os.getpid() if pid == "live" else pid,
            port=port + port_offset,
            environment_id="env-own",
        )

        assert reg.ensure_t3_server(first_run.project) == status

    assert bool(t3.added) == (status == "running")
    assert ("held by another process" in capsys.readouterr().err) == (status == "port-taken")


@pytest.mark.parametrize("case", ["added", "retitled", "unregistered", "title-error"])
def test_ensure_t3_server_reconciles_registration_when_already_running(
    first_run, tmp_path, monkeypatch, capsys, case
):
    project = first_run.project
    toml_bytes = (
        b'project = "not-a-table"\n'
        if case == "title-error"
        else b'[project]\nname = "picorv32"\n'
    )
    (first_run.booley_dir / "config" / "booley.toml").write_bytes(toml_bytes)
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")
    projects = {str(project): "work"} if case == "retitled" else None
    replies = [(1, "cannot add")] * 2 if case == "unregistered" else None
    t3 = _t3_code(
        monkeypatch,
        running=True,
        volume=tmp_path / "t3-volume",
        projects=projects,
        add_replies=replies,
    )

    expected = "unregistered" if case == "unregistered" else "running"
    assert reg.ensure_t3_server(project) == expected
    assert t3.served == []
    if case == "added":
        assert t3.projects == {str(project): "picorv32"}
        assert len(t3.added) == 1
    elif case == "retitled":
        assert t3.projects == {str(project): "picorv32"}
        assert len(t3.renamed) == 1
    elif case == "title-error":
        assert t3.projects == {str(project): project.name}
        assert len(t3.added) == 1
        assert "T3 Code project title not read:" in capsys.readouterr().err
    else:
        assert incontainer_t3.main(["start"]) == 0
        assert "t3:unregistered" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("reply", "reported"),
    [((77, "allowedDrivers: unknown driver"), "unknown driver"), (OSError("no t3"), "OSError")],
    ids=["rejected", "run-error"],
)
def test_a_rejected_t3_code_policy_stops_t3_serve(tmp_path, monkeypatch, capsys, reply, reported):
    t3 = _t3_code(monkeypatch, check_reply=reply)
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / ".booley"))

    assert reg.ensure_t3_server(tmp_path) == "policy-rejected"
    assert t3.served == []
    err = capsys.readouterr().err
    assert "t3 policy check" in err and reported in err


def test_a_t3_code_failure_never_stops_registration(tmp_path, monkeypatch, capsys):
    _t3_code(monkeypatch).spawn_error = OSError("no t3")
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / ".booley"))
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")
    monkeypatch.setattr(reg, "ensure_http_server", lambda: "running")
    monkeypatch.setattr(reg, "register", lambda _app, *, trust_paths=(): "claude:current")
    monkeypatch.setattr(entry, "sandbox_trust_paths", lambda _start: ())
    monkeypatch.setattr(entry, "observe_upgrade", lambda: "current")
    monkeypatch.setattr(entry, "launch_auto_doctor", lambda: "started")

    entry.main()

    assert re.search(r"t3:failed dashboard:failed .* claude:current", capsys.readouterr().err)


@pytest.mark.parametrize("no_ui", [False, True], ids=["ui", "no-ui"])
def test_the_start_step_starts_the_dashboard_once_unless_no_ui(
    first_run, tmp_path, monkeypatch, capsys, no_ui
):
    t3 = _t3_code(monkeypatch, volume=tmp_path / "t3-volume")
    first_run.server.serve()
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")
    if no_ui:
        monkeypatch.setenv("BOOLEY_NO_UI", "1")

    errors = [_main(capsys)[1], _main(capsys)[1]]

    command = [sys.executable, "-m", "booley.harness.booley", "dashboard"]
    assert len(t3.served) == (0 if no_ui else 1)
    assert all((" t3:off " in err) is no_ui for err in errors)
    assert t3.dashboards == ([] if no_ui else [command])
    assert t3.dashboard_cwds == ([] if no_ui else [first_run.project])
    statuses = ("off", "off") if no_ui else ("started", "running")
    for status, err in zip(statuses, errors, strict=True):
        assert f" dashboard:{status} " in err


@pytest.mark.parametrize("foreign", [False, True], ids=["pairs", "port-taken"])
def test_the_pair_verb_links_the_relay_unless_another_process_holds_the_port(
    tmp_path, monkeypatch, capsys, foreign
):
    t3 = serve_t3_code(monkeypatch, foreign=foreign, volume=tmp_path / "t3-volume")
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / ".booley"))

    code = incontainer_t3.main(["pair", "3780"])

    out = capsys.readouterr().out
    if foreign:
        assert (code, out, t3.paired) == (1, "port-taken\n", [])
        return
    assert code == 0 and json.loads(out)["pairUrl"].startswith("http://127.0.0.1:3780/pair#token=")
    (command,) = t3.paired
    assert command[command.index("--ttl") + 1] == "5m"
    assert command[command.index("--base-url") + 1] == "http://127.0.0.1:3780"


def test_no_agent_cli_skips_t3_code(tmp_path, monkeypatch, capsys):
    t3 = _t3_code(monkeypatch)
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / ".booley"))
    monkeypatch.delenv("BOOLEY_AGENT_APP", raising=False)
    monkeypatch.setattr(entry, "observe_upgrade", lambda: "current")
    monkeypatch.setattr(entry, "launch_auto_doctor", lambda: "started")

    entry.main()

    assert "server:skipped t3:skipped dashboard:skipped " in capsys.readouterr().err
    assert t3.served == t3.dashboards == []
    assert incontainer_t3.main(["state"]) == 0
    assert capsys.readouterr().out == "off skipped\n"


# ===========================================================================
# Claude — ~/.claude.json mcpServers entry
# ===========================================================================


@pytest.mark.parametrize(
    "servers",
    [
        None,
        # Registrations from before the HTTP transport spawned a per-session stdio
        # child that a container resume never re-spawns: rewritten to the URL.
        {"booley": {"command": "python", "args": ["-m", "booley.mcp.server"]}},
        {"other": {"command": "x"}},
    ],
)
def test_claude_entry_is_upserted_once_keeping_other_servers(tmp_path, servers):
    path = reg.claude_config_path(tmp_path)
    if servers is not None:
        path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")

    assert reg.upsert_claude(path) is True
    assert reg.upsert_claude(path) is False

    written = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
    assert written["booley"] == {
        "type": "http",
        "url": reg.http_url(),
        "timeout": 7200000,
        # The header contract Claude Code expands; deliberately not built from the constants.
        "headers": {"X-Booley-Checkout": "${PWD}", "X-Booley-T3-Thread": "${T3CODE_THREAD_ID:-}"},
    }
    assert written.get("other") == (servers or {}).get("other")


# ===========================================================================
# ensure_http_server — start-if-absent for the loopback HTTP server
# ===========================================================================


@pytest.mark.parametrize(
    ("holder", "status"),
    [("booley", "running"), ("http", "port-taken"), ("silent", "port-taken")],
    ids=["booley", "http", "silent"],
)
def test_only_booley_on_the_port_counts_as_running(first_run, monkeypatch, capsys, holder, status):
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")
    if holder == "booley":
        first_run.server.serve()
    else:
        first_run.server.occupy(holder)

    start = time.monotonic()
    code, err = _main(capsys)

    assert time.monotonic() - start < scaled(5)
    assert code == 0
    assert f"server:{status}" in err
    assert " claude:written" in err
    assert first_run.server.launches == []
    # One identity request; a silent listener never records it.
    assert first_run.server.requests == ([] if holder == "silent" else ["/.well-known/booley/mcp"])
    if status == "port-taken":
        assert (
            f"127.0.0.1:{first_run.server.port.getsockname()[1]} is held by another process" in err
        )


def test_started_server_is_the_developer_agents_detached_surface(first_run, tmp_path, monkeypatch):
    monkeypatch.setenv("BOOLEY_NESTED_AGENT", "1")
    for name in ("BOOLEY_NESTED_MCP_TOOLS", "BOOLEY_MCP_TOOLS"):
        monkeypatch.setenv(name, "submit_run_report")

    assert reg.ensure_http_server(log_path=str(tmp_path / "server.log")) == "started"

    [(argv, options)] = first_run.server.launches
    assert "/.well-known/booley/mcp" in first_run.server.requests  # ready once it answered
    assert argv[-2:] == ["--transport", "http"]
    # Detached: it must outlive the postStartCommand shell.
    assert options["start_new_session"] is True
    child_env = options["env"]
    assert child_env["BOOLEY_MCP_DEVELOPER_AGENT"] == "1"
    assert not {"BOOLEY_NESTED_AGENT", "BOOLEY_NESTED_MCP_TOOLS", "BOOLEY_MCP_TOOLS"} & set(
        child_env
    )
    assert catalog.status_visible(catalog.Exposure.from_mapping(child_env))


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        ("exits", "exited with 3"),
        ("unlaunchable", "spawn failed: no exec"),
        ("accepts", "not ready after"),
    ],
    ids=["exits", "unlaunchable", "accepts"],
)
def test_a_server_that_cannot_start_is_failed_not_raised(
    first_run, tmp_path, capsys, outcome, reason
):
    first_run.server.outcome = outcome

    result = reg.ensure_http_server(log_path=str(tmp_path / "server.log"), timeout_seconds=0.5)
    assert result == "failed"
    assert reason in capsys.readouterr().err


# ===========================================================================
# Skill deployment into the per-app skills dir
# ===========================================================================


@pytest.fixture
def skill_sources(tmp_path, monkeypatch):
    """Where packaged skills and the mounted host skills come from, for the tmp_path home."""
    packaged = tmp_path / "packaged"
    # The packaged skills live in the installed package; no setting points them elsewhere.
    monkeypatch.setattr(paths, "skills_dir", lambda: packaged)
    # The host-side spec mounts host skills here; registration must read the same place.
    host = tmp_path / Path(sandbox_spec.HOST_SKILLS_SIDECAR).relative_to(sandbox_spec.AGENT_HOME)
    return {"packaged": (reg.deploy_skills, packaged), "host": (reg.deploy_host_skills, host)}


def _skills(source, *names):
    for name in names:
        (source / name).mkdir(parents=True)
        (source / name / "SKILL.md").write_text("---\nname: x\n---\n", encoding="utf-8")


def test_a_gated_skill_is_linked_only_while_its_project_enables_its_flag(
    tmp_path, skill_sources, first_run, feature_flags
):
    gated = "booley-reviewed-commit"
    _skills(skill_sources["packaged"][1], "booley-a", gated)
    feature_flags.enable(first_run.booley_dir, "reviewed-commits")
    assert reg.deploy_skills("claude", tmp_path) == 2

    # An earlier package location still resolves, so only the name decides ownership.
    link = tmp_path / ".claude" / "skills" / gated
    earlier = tmp_path / "earlier" / gated
    _skills(earlier.parent, gated)
    link.unlink()
    link.symlink_to(earlier)
    (first_run.booley_dir / "config" / "booley.toml").write_bytes(b"")

    assert reg.deploy_skills("claude", tmp_path) == 0
    assert [path.name for path in link.parent.iterdir()] == ["booley-a"]


@pytest.mark.parametrize("kind", ["packaged", "host"])
@pytest.mark.parametrize(("app", "where"), [("claude", ".claude"), ("codex", ".agents")])
def test_skills_are_linked_where_the_app_reads_them(tmp_path, skill_sources, kind, app, where):
    deploy, source = skill_sources[kind]
    _skills(source, "booley-a", "booley-b")
    (source / "not-a-skill").mkdir()
    target = tmp_path / where / "skills"
    target.mkdir(parents=True)
    # The skills dir persists across rebuilds: a removed skill's dangling link is pruned.
    (target / "booley-gone").symlink_to(tmp_path / "removed-skill")

    assert deploy(app, tmp_path) == 2
    assert deploy(app, tmp_path) == 0

    assert sorted(child.name for child in target.iterdir()) == ["booley-a", "booley-b"]
    assert (target / "booley-a" / "SKILL.md").is_file()


@pytest.mark.parametrize("kind", ["packaged", "host"])
def test_no_skill_is_linked_without_a_source_or_a_known_app(tmp_path, skill_sources, kind):
    deploy, source = skill_sources[kind]

    assert deploy("claude", tmp_path) == 0
    _skills(source, "booley-a")
    assert deploy("none", tmp_path) == 0
    assert not (tmp_path / ".claude").exists()


def test_a_packaged_skill_wins_a_name_clash_with_a_host_skill(tmp_path, skill_sources):
    for _deploy, source in skill_sources.values():
        _skills(source, "shared")

    assert reg.deploy_skills("claude", tmp_path) == 1
    assert reg.deploy_host_skills("claude", tmp_path) == 0

    packaged = skill_sources["packaged"][1] / "shared"
    assert (tmp_path / ".claude" / "skills" / "shared").resolve() == packaged.resolve()


def test_a_skill_that_cannot_be_linked_skips_only_itself(tmp_path, skill_sources, monkeypatch):
    _skills(skill_sources["packaged"][1], "booley-a", "booley-b")
    real_symlink_to = Path.symlink_to

    def failing_first(self, target, target_is_directory=False):
        if self.name == "booley-a":
            raise OSError("read-only file system")
        real_symlink_to(self, target, target_is_directory)

    monkeypatch.setattr(Path, "symlink_to", failing_first)

    assert reg.deploy_skills("claude", tmp_path) == 1
    assert [child.name for child in (tmp_path / ".claude" / "skills").iterdir()] == ["booley-b"]


# ===========================================================================
# apply_stored_credential — the `booley auth` sidecar seed
# ===========================================================================
#
# The container-side delivery of the rotation-free credential: the route that reaches
# VS Code's "Reopen in Container", where the spec's ${localEnv:...} reference resolves empty.

_CREDENTIAL_VARS = {"claude": "CLAUDE_CODE_OAUTH_TOKEN", "codex": "OPENAI_API_KEY"}


def _store_credential(home, app):
    """Mount the `booley auth` credential sidecar for *app* in *home*."""
    (home / auth_token.TOKEN_SEED_BASENAME[app]).write_text("SYNTHETIC_STORED\n", encoding="utf-8")


def _credential_file(home, app):
    return reg.claude_settings_path(home) if app == "claude" else reg.codex_auth_path(home)


@pytest.mark.parametrize("exported", [None, "", "SYNTHETIC_EXPORTED"], ids=["no", "empty", "set"])
def test_stored_credential_is_applied_unless_one_is_exported(tmp_path, monkeypatch, exported):
    # VS Code resolves an absent ${localEnv:...} to "": that falls through to the store.
    # A real export wins over the stored Codex API key.
    if exported is not None:
        monkeypatch.setenv(_CREDENTIAL_VARS["codex"], exported)
    _store_credential(tmp_path, "codex")

    assert reg.apply_stored_credential("codex", tmp_path) == "written"
    assert reg.apply_stored_credential("codex", tmp_path) == "current"

    path = _credential_file(tmp_path, "codex")
    written = json.loads(path.read_text(encoding="utf-8"))
    expected = {_CREDENTIAL_VARS["codex"]: exported or "SYNTHETIC_STORED"}
    assert written == expected
    # The file holds a secret: owner-only, like the host store.
    assert path.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize(
    ("app", "existing", "expected"),
    [
        (
            "claude",
            {"model": "opus", "env": {"FOO": "bar"}},
            {
                "model": "opus",
                "env": {"FOO": "bar", "CLAUDE_CODE_OAUTH_TOKEN": "SYNTHETIC_EXPORTED"},
            },
        ),
        ("codex", {"tokens": {"access_token": "x"}}, {"OPENAI_API_KEY": "SYNTHETIC_STORED"}),
    ],
)
def test_stored_credential_lands_in_the_existing_file(
    tmp_path, monkeypatch, app, existing, expected
):
    path = _credential_file(tmp_path, app)
    path.parent.mkdir()
    path.write_text(json.dumps(existing), encoding="utf-8")
    if app == "claude":
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC_EXPORTED")
    else:
        _store_credential(tmp_path, app)

    reg.apply_stored_credential(app, tmp_path)

    assert json.loads(path.read_text(encoding="utf-8")) == expected


@pytest.mark.parametrize(
    ("app", "existing", "status", "kept"),
    [
        ("claude", None, "none", None),
        # `booley auth --clear` and a rebuild: the dead token on the persistent volume
        # would otherwise override the fresh subscription login forever.
        (
            "claude",
            {"env": {"CLAUDE_CODE_OAUTH_TOKEN": "dead", "FOO": "bar"}},
            "cleared",
            {"env": {"FOO": "bar"}},
        ),
        ("codex", {"OPENAI_API_KEY": "dead"}, "cleared", None),
        # Not the single-key file Booley writes: a user's own login stays.
        (
            "codex",
            {"OPENAI_API_KEY": "k", "tokens": None},
            "none",
            {"OPENAI_API_KEY": "k", "tokens": None},
        ),
        ("none", None, "none", None),
    ],
)
def test_without_a_credential_only_booleys_entry_is_removed(tmp_path, app, existing, status, kept):
    path = _credential_file(tmp_path, app)
    if existing is not None:
        path.parent.mkdir()
        path.write_text(json.dumps(existing), encoding="utf-8")

    assert reg.apply_stored_credential(app, tmp_path) == status

    assert _files(tmp_path) == ([] if kept is None else [path])
    assert kept is None or json.loads(path.read_text(encoding="utf-8")) == kept


@pytest.mark.parametrize("app", ["claude", "codex"])
def test_policy_switch_clears_only_managed_credential_entries(tmp_path, monkeypatch, app):
    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "auto")
    if app == "claude":
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC")
    else:
        sidecar = tmp_path / auth_token.TOKEN_SEED_BASENAME[app]
        sidecar.write_text("SYNTHETIC", encoding="utf-8")
    assert reg.apply_stored_credential(app, tmp_path) == "written"
    policy = "api_key" if app == "claude" else "subscription"
    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", policy)
    reg.apply_stored_credential(app, tmp_path)
    if app == "claude":
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in reg.claude_settings_path(tmp_path).read_text(
            encoding="utf-8"
        )
    else:
        assert not reg.codex_auth_path(tmp_path).exists()


def test_api_policy_refuses_user_login_without_deleting_it(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "api_key")
    login = tmp_path / ".claude" / ".credentials.json"
    login.parent.mkdir()
    login.write_text('{"claudeAiOauth":{"accessToken":"SYNTHETIC_USER"}}', encoding="utf-8")
    before = login.read_bytes()
    settings = reg.claude_settings_path(tmp_path)
    settings.write_text(
        '{"env":{"CLAUDE_CODE_OAUTH_TOKEN":"SYNTHETIC_MANAGED"},"theme":"dark"}', encoding="utf-8"
    )
    settings_before = settings.read_bytes()
    with pytest.raises(ValueError, match="conflicts") as caught:
        reg.apply_stored_credential("claude", tmp_path)
    assert "SYNTHETIC" not in str(caught.value)
    assert login.read_bytes() == before
    assert settings.read_bytes() == settings_before


@pytest.mark.parametrize(
    ("policy", "workspace", "expected_env"),
    [
        (
            "api_key",
            "wrkspc_SYNTHETIC",
            {"ANTHROPIC_CUSTOM_HEADERS": "anthropic-workspace-id: wrkspc_SYNTHETIC"},
        ),
        ("api_key", None, None),
        ("subscription", "wrkspc_SYNTHETIC", None),
    ],
    ids=["api_key", "unset", "subscription"],
)
def test_claude_custom_header_carries_the_workspace_id_only_under_api_key(
    tmp_path, monkeypatch, policy, workspace, expected_env
):
    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", policy)
    if workspace:
        monkeypatch.setenv("ANTHROPIC_WORKSPACE_ID", workspace)
    reg.apply_stored_credential("claude", tmp_path)
    settings = reg.claude_settings_path(tmp_path)
    written = json.loads(settings.read_text(encoding="utf-8")) if settings.exists() else {}
    assert written.get("env") == expected_env


def test_malformed_workspace_id_refuses_claude_registration(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "api_key")
    monkeypatch.setenv("ANTHROPIC_WORKSPACE_ID", "wrkspc\nAuthorization: x")
    with pytest.raises(ValueError, match="ANTHROPIC_WORKSPACE_ID"):
        reg.apply_stored_credential("claude", tmp_path)
    assert not reg.claude_settings_path(tmp_path).exists()


# ===========================================================================
# Permission mode (settings.json)
# ===========================================================================


@pytest.mark.parametrize(
    "settings",
    [
        None,
        # The state volume persists: a mode an older Booley or a hand edit left is pulled back.
        {"permissions": {"defaultMode": "acceptEdits"}},
        {"model": "opus", "permissions": {"deny": ["Bash(rm -rf /)"]}},
    ],
)
def test_claude_sessions_launch_in_bypass_mode_beside_the_credential(
    tmp_path, monkeypatch, settings
):
    """The container IS the sandbox; Claude Code offers bypassPermissions only to a session
    launched in it, so settings.json is the one lever that reaches every door."""
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC_EXPORTED")
    path = reg.claude_settings_path(tmp_path)
    if settings is not None:
        path.parent.mkdir()
        path.write_text(json.dumps(settings), encoding="utf-8")

    assert "claude:written" in (first := reg.register("claude", home=tmp_path))
    assert "cred:written perm:written" in first

    written = json.loads(path.read_text(encoding="utf-8"))
    # Both writers rewrite settings.json wholesale: neither may drop the other's keys.
    assert written["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "SYNTHETIC_EXPORTED"
    assert written["permissions"]["defaultMode"] == "bypassPermissions"
    user_denied = (settings or {}).get("permissions", {}).get("deny", [])
    assert written["permissions"]["deny"] == [*user_denied, "WebFetch", "WebSearch"]
    # Without this the one-time disclaimer blocks a fresh state volume.
    assert written["skipDangerousModePermissionPrompt"] is True
    assert written.get("model") == (settings or {}).get("model")
    assert path.stat().st_mode & 0o077 == 0
    assert "claude:current" in (again := reg.register("claude", home=tmp_path))
    assert "cred:current perm:current" in again


# ===========================================================================
# Codex registration — one document step for MCP and permissions
# ===========================================================================

_FORM_TEMPLATES = {
    "dotted": "TBL.other=true\nTBL.KEY=false\n",
    "section": '["TBL"] # keep header\nother=true\n"KEY"=false # keep choice\n',
    "split": "[TBL]\nother=true\n# about other\n[other]\nx=1\n[TBL.sub]\ny=2\n",
    "inline": 'TBL = {other = {text = "a,b=}", values = [1, 2]}, KEY = false} # keep header\n',
    "inline-toml11": 'TBL = {\n # before\n other = {text="{a,b}", values=[1,2]}, # between\n}\n',
}
_CODEX_FORMS = {
    "absent": (None, ()),
    "empty": ("", ()),
    "stale-stdio-table": (
        '# my comment\n[user]\nname = "a"\n\n[mcp_servers.booley]\ncommand = "python"\n'
        'args = ["-m", "booley.mcp.server"]\n\n[other]\nkey = 1\n',
        ("[user]", "[other]"),
    ),
    "stale-quoted-header-no-final-newline": (
        '["mcp_servers"."booley"]\ncommand="old"\n["other"] # retain header\nx=1',
        (),
    ),
    "stale-with-env-subtable": (
        '[mcp_servers.booley]\ncommand="old"\n[mcp_servers.booley.env]\nA="b"\n[after]\nz=1\n',
        (),
    ),
    "stale-dotted-root": (
        'mcp_servers.booley.command="old"\nmcp_servers.other.url="http://other"\n',
        (),
    ),
    "stale-dotted-in-section": (
        '[mcp_servers]\nbooley.command="old"\nother.url="http://other"\n',
        (),
    ),
    "notice-subtable-only": ('[notice.model_migrations]\n"a" = "b"\n', ()),
    "features-subtable-only": ("[features.sub]\nx = 1\n", ()),
    "old-current-entry": ("features.mcp_2026_07_28=true\nSECTION", ("SECTION",)),
    "preference-true": ('"suppress_unstable_features_warning" = true # keep\n', ()),
    "preference-false": ('"suppress_unstable_features_warning" = false # keep\n', ()),
    "preference-decoy-table": (
        "[features] # flags\nsuppress_unstable_features_warning=false\n",
        (),
    ),
    "preference-decoy-comment": ("# suppress_unstable_features_warning = false\n", ()),
    "comment-introducing-next-table": (
        "a = 1\n\n# about other\n[other]\nx = 1\n",
        ("# about other\n[other]",),
    ),
    "unrelated-array-and-string": (
        "items = [\n[1, 2],\n[3]\n]\n# retain array\n"
        'description = """\n[features]\nmcp_2026_07_28 = false\n"""\n',
        ("items = [\n[1, 2],\n[3]\n]\n",),
    ),
    "unicode-line-separators": (
        '# keep\u2028approval_policy="on-request"\nmodel="a"\n# keep\u2029web_search="x"\n'
        '# keep\u0085sandbox_mode="y"\n',
        (),
    ),
    "downgraded-permissions": (
        'approval_policy="on-request"\nsandbox_mode="workspace-write"\n'
        "[notice]\nhide_full_access_warning=false\nhide_rate_limit_model_nudge = true\n",
        (),
    ),
    "crlf": ('# retain CRLF\r\nmodel="existing"\r\n', ('# retain CRLF\r\nmodel="existing"\r\n',)),
    "crlf-no-final-newline": ('model="existing"\r\n# tail', ('model="existing"\r\n# tail',)),
    "no-final-newline": ('model="existing"', ()),
}
for _table, _key in (("features", "mcp_2026_07_28"), ("notice", "hide_full_access_warning")):
    for _name, _template in _FORM_TEMPLATES.items():
        _CODEX_FORMS[f"{_table}-{_name}"] = (
            _template.replace("TBL", _table).replace("KEY", _key),
            ("# about other\n[other]",) if _name == "split" else (),
        )


def _registered(original):
    """The parsed config a registration must produce from the parsed *original*."""
    servers = {k: v for k, v in original.get("mcp_servers", {}).items() if k != "booley"}
    return {
        **original,
        "suppress_unstable_features_warning": original.get(
            "suppress_unstable_features_warning", True
        ),
        "approval_policy": "never",
        "sandbox_mode": "danger-full-access",
        "web_search": "disabled",
        "features": {**original.get("features", {}), "mcp_2026_07_28": True},
        "notice": {**original.get("notice", {}), "hide_full_access_warning": True},
        "mcp_servers": {**servers, "booley": {"url": reg.http_url(), "tool_timeout_sec": 7200}},
    }


@pytest.mark.parametrize(("source", "keeps"), _CODEX_FORMS.values(), ids=_CODEX_FORMS)
def test_codex_registration_forms(tmp_path, source, keeps):
    path = reg.codex_config_path(tmp_path)
    text = (source or "").replace("SECTION", reg.codex_section())
    if source is not None:
        _seed_codex(tmp_path, text)

    assert reg.register("codex", home=tmp_path).startswith("codex:written")

    body = path.read_bytes().decode()
    assert tomli.loads(body) == _registered(tomli.loads(text))
    for kept in (
        *re.findall(r"#[^\n]*", text),
        *(k.replace("SECTION", reg.codex_section()) for k in keeps),
    ):
        assert kept in body
    if source is None:
        assert path.stat().st_mode & 0o777 == 0o600
    assert not reg.claude_settings_path(tmp_path).exists()
    assert "codex:current" in reg.register("codex", home=tmp_path)
    assert path.read_bytes().decode() == body


def test_codex_current_config_is_not_republished(tmp_path):
    reg.register("codex", home=tmp_path)
    path = reg.codex_config_path(tmp_path)
    os.utime(path, ns=(10**9, 10**9))
    before = path.read_bytes()

    assert "codex:current" in reg.register("codex", home=tmp_path)

    assert (path.read_bytes(), path.stat().st_mtime_ns) == (before, 10**9)


def test_codex_registration_parses_config_once(tmp_path, monkeypatch):
    source = 'model="existing"\nnotice.other=true\nother={time=12:34, escaped="\\e\\x41"}\n'
    _seed_codex(tmp_path, source)
    with count_parses(monkeypatch, source) as parses:
        reg.register("codex", home=tmp_path)
        assert parses() == 1
    parsed = tomli.loads(reg.codex_config_path(tmp_path).read_text(encoding="utf-8"))
    assert parsed["notice"] == {"other": True, "hide_full_access_warning": True}
    assert parsed["other"] == tomli.loads(source)["other"]


def test_codex_publication_failure_preserves_destination(tmp_path, monkeypatch):
    existing = 'model="existing"\n'
    path = _seed_codex(tmp_path, existing)
    path.chmod(0o640)

    def fail_replace(source, destination):
        assert destination == path
        raise OSError("interrupted publication")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(OSError, match="interrupted publication"):
        reg.register("codex", home=tmp_path)

    parsed = tomllib.loads(path.read_text(encoding="utf-8"))
    assert parsed["model"] == "existing"
    assert "approval_policy" not in parsed
    assert "mcp_servers" not in parsed
    assert path.stat().st_mode & 0o777 == 0o640
    assert list(path.parent.iterdir()) == [path]


def test_codex_atomic_publication_preserves_symlink_and_permissions(tmp_path):
    path = reg.codex_config_path(tmp_path)
    path.parent.mkdir(parents=True)
    target = tmp_path / "shared-config.toml"
    target.write_text('model="existing"\n', encoding="utf-8")
    target.chmod(0o640)
    path.symlink_to(target)

    reg.register("codex", home=tmp_path)

    parsed = tomllib.loads(target.read_text(encoding="utf-8"))
    assert (parsed["suppress_unstable_features_warning"], parsed["approval_policy"]) == (
        True,
        "never",
    )
    assert parsed["model"] == "existing"
    assert path.is_symlink()
    assert target.stat().st_mode & 0o777 == 0o640


def test_codex_editor_failure_during_an_edit_is_a_named_error(tmp_path, monkeypatch):
    from tomlkit.exceptions import TOMLKitError

    path = _seed_codex(tmp_path, 'model="existing"\n')
    # private: no valid config makes tomlkit fail mid-edit (#5397's plan lists the layouts
    # tried), so the edit helper stands in for an editor that does.
    monkeypatch.setattr(reg, "_set_codex_table_key", Mock(side_effect=TOMLKitError("no fit")))

    with pytest.raises(ValueError, match=re.escape(str(path))) as error:
        reg.register("codex", home=tmp_path)

    assert "no fit" in str(error.value) and "repair this file and retry" in str(error.value)
    assert _files(tmp_path) == [path] and path.read_text(encoding="utf-8") == 'model="existing"\n'


def test_codex_unusable_mcp_migration_is_refused_before_any_write(tmp_path, monkeypatch):
    path = _seed_codex(tmp_path, 'model="existing"\n')
    # No valid config makes the appended section miss its settings; an incomplete
    # section stands in for a migration that does.
    monkeypatch.setattr(reg, "codex_section", lambda: '[mcp_servers.booley]\nurl = "http://x"\n')

    with pytest.raises(ValueError, match="did not produce current settings"):
        reg.register("codex", home=tmp_path)

    assert _files(tmp_path) == [path] and path.read_text(encoding="utf-8") == 'model="existing"\n'


def test_codex_credential_failure_does_not_publish_permissions(tmp_path, monkeypatch):
    path = _seed_codex(tmp_path, 'approval_policy="on-request"\n')
    login = reg.codex_auth_path(tmp_path)
    login.write_text('{"tokens": {"access_token": "SYNTHETIC"}}', encoding="utf-8")
    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "api_key")

    with pytest.raises(ValueError, match="Codex login conflicts with API-key policy"):
        reg.register("codex", home=tmp_path)
    failed = tomllib.loads(path.read_text(encoding="utf-8"))
    assert failed["approval_policy"] == "on-request"
    assert "mcp_servers" not in failed

    login.unlink()
    status = reg.register("codex", home=tmp_path)
    assert "codex:written" in status and "perm:written" in status

    healed = tomllib.loads(path.read_text(encoding="utf-8"))
    assert healed["approval_policy"] == "never"
    assert healed["mcp_servers"]["booley"]["url"] == reg.http_url()


def test_codex_publish_refuses_invalid_text_by_default(tmp_path):
    """The gateway removal path relies on this check; the other writers validate their own text."""
    path = reg.codex_config_path(tmp_path)
    path.parent.mkdir()
    path.write_bytes(b'model="existing"\n')
    # private: the removal path only ever produces valid text, so no public call can hand
    # the publisher an invalid one.
    with pytest.raises(ValueError, match=re.escape(str(path))):
        reg._publish_codex_config(path, "notice=true\n")
    assert path.read_text(encoding="utf-8") == 'model="existing"\n'


# ===========================================================================
# First-run state — no onboarding, login or folder-trust prompt (#2258)
# ===========================================================================


def _claude_config(home):
    return json.loads(reg.claude_config_path(home).read_text(encoding="utf-8"))


def _claude_settings(home):
    return json.loads(reg.claude_settings_path(home).read_text(encoding="utf-8"))


def _codex_config(home):
    return tomllib.loads(reg.codex_config_path(home).read_text(encoding="utf-8"))


def _write_claude_config(home, data):
    reg.claude_config_path(home).write_text(json.dumps(data), encoding="utf-8")


def _assert_claude_trusted(config, first_run):
    for key in first_run.keys:
        assert config["projects"][key]["hasTrustDialogAccepted"] is True


@pytest.mark.parametrize("credential", [None, "oauth-token", "login", "api-key"])
def test_claude_first_run_prompts_are_skipped_only_with_a_credential(
    first_run, monkeypatch, credential
):
    if credential == "oauth-token":
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC")
    elif credential == "api-key":
        monkeypatch.setenv("ANTHROPIC_API_KEY", "SYNTHETIC")
    elif credential == "login":
        login = first_run.home / ".claude" / ".credentials.json"
        login.parent.mkdir()
        login.write_text(
            json.dumps({"claudeAiOauth": {"accessToken": "SYNTHETIC"}}), encoding="utf-8"
        )

    reg.register("claude", home=first_run.home, trust_paths=first_run.keys)

    config = _claude_config(first_run.home)
    _assert_claude_trusted(config, first_run)
    assert config["hasSeenAutoDefaultNudge"] is True
    onboarded = credential is not None
    assert ("hasCompletedOnboarding" in config) is onboarded
    assert _claude_settings(first_run.home).get("theme") == ("dark" if onboarded else None)
    # Claude's "use this API key?" dialog is the billing consent: never pre-answered.
    assert "customApiKeyResponses" not in config


def test_claude_first_run_keeps_every_user_choice(first_run, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC")
    seed = {
        "hasCompletedOnboarding": False,
        "hasSeenAutoDefaultNudge": False,
        "autoUpdates": False,
        "cachedGrowthBookFeatures": {"gate": 1},
        "projects": {
            "/host/checkout": {"hasTrustDialogAccepted": True, "allowedTools": ["Bash(ls:*)"]},
            first_run.root: {"hasTrustDialogAccepted": False, "allowedTools": ["Read"]},
            first_run.booley: {"allowedTools": ["Read"]},
        },
    }
    _write_claude_config(first_run.home, seed)
    settings = reg.claude_settings_path(first_run.home)
    settings.parent.mkdir()
    settings.write_text(json.dumps({"theme": "light"}), encoding="utf-8")

    reg.register("claude", home=first_run.home, trust_paths=first_run.keys)

    config = _claude_config(first_run.home)
    seed["projects"][first_run.booley]["hasTrustDialogAccepted"] = True
    assert {key: config[key] for key in seed} == seed
    assert _claude_settings(first_run.home)["theme"] == "light"


def test_claude_legacy_theme_blocks_default_theme(first_run, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC")
    _write_claude_config(first_run.home, {"theme": "light-daltonized"})

    reg.register("claude", home=first_run.home, trust_paths=first_run.keys)

    assert "theme" not in _claude_settings(first_run.home)
    config = _claude_config(first_run.home)
    assert config["theme"] == "light-daltonized"
    assert config["hasCompletedOnboarding"] is True


def test_sandbox_trust_paths_skip_symlinked_booley_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / "unmounted"))
    real_root = tmp_path / "real-project"
    real_root.mkdir()
    spelled_root = tmp_path / "spelled-project"
    spelled_root.symlink_to(real_root, target_is_directory=True)
    linked_target = tmp_path / "outside-booley"
    linked_target.mkdir()
    (real_root / ".booley").symlink_to(linked_target, target_is_directory=True)

    keys = entry.sandbox_trust_paths(spelled_root)

    assert str(real_root.resolve()) in keys
    assert str(spelled_root.absolute()) in keys
    assert str(linked_target.resolve()) not in keys
    assert str(spelled_root / ".booley") not in keys
    assert str(tmp_path / "unmounted") not in keys

    # A symlinked BOOLEY_DIR is also not trusted.
    monkeypatch.setenv("BOOLEY_DIR", str(spelled_root / ".booley"))
    env_keys = entry.sandbox_trust_paths(spelled_root)
    assert str(linked_target.resolve()) not in env_keys
    assert str(spelled_root / ".booley") not in env_keys


def test_booley_directory_symlink_to_an_ancestor_is_not_trusted(tmp_path, monkeypatch):
    monkeypatch.delenv("BOOLEY_DIR")
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").symlink_to(tmp_path, target_is_directory=True)

    keys = entry.sandbox_trust_paths(project)

    assert str(tmp_path.resolve()) not in keys
    assert str(project.resolve()) in keys


_RETRY = "repair this file and retry"


@pytest.mark.parametrize(
    ("app", "where", "existing", "reason"),
    [
        ("claude", reg.claude_config_path, "{not json", "restart the Sandbox"),
        ("claude", reg.claude_settings_path, "{ not json", "restart the Sandbox"),
        ("claude", reg.claude_config_path, '{"projects": []}', "projects must be an object"),
        ("claude", reg.claude_config_path, '{"projects": null}', "projects must be an object"),
        ("claude", reg.claude_config_path, '{"projects": {"/x": "?"}}', "projects./x must be"),
        ("claude", reg.claude_config_path, '{"mcpServers": null}', "mcpServers must be"),
        ("codex", reg.codex_config_path, 'bad = "', _RETRY),
        ("codex", reg.codex_config_path, 'suppress_unstable_features_warning="bad"', _RETRY),
        ("codex", reg.codex_config_path, "features=true\n", _RETRY),
        ("codex", reg.codex_config_path, "notice=true\n", _RETRY),
        ("codex", reg.codex_config_path, 'notice="x"\n', _RETRY),
        ("codex", reg.codex_config_path, "[notice]\nx=1\nx=2\n", _RETRY),
        ("codex", reg.codex_config_path, "mcp_servers = 1\n", _RETRY),
        ("codex", reg.codex_config_path, 'mcp_servers = {other = {url="http://o"}}\n', _RETRY),
        (
            "codex",
            reg.codex_config_path,
            'mcp_servers = {booley = {command="old"}}\n',
            "inline mcp_servers table",
        ),
        (
            "codex",
            reg.codex_config_path,
            'mcp_servers = {booley = {command="old"}, other = {url="http://other"}}\n',
            "inline mcp_servers table",
        ),
        ("codex", reg.codex_config_path, 'projects = "x"\n', "projects must be a table"),
    ],
)
def test_an_invalid_user_config_is_refused_before_any_write(
    first_run, app, where, existing, reason
):
    path = where(first_run.home)
    path.parent.mkdir(exist_ok=True)
    path.write_text(existing, encoding="utf-8")
    # A mounted host skill: deploying it before validation would link it (f1999f6bd).
    _skills(
        first_run.home
        / Path(sandbox_spec.HOST_SKILLS_SIDECAR).relative_to(sandbox_spec.AGENT_HOME),
        "host-a",
    )
    before = sorted(_files(first_run.home))

    with pytest.raises(ValueError, match="repair") as refused:
        reg.register(app, home=first_run.home, trust_paths=("/x", *first_run.keys))

    assert str(path) in str(refused.value) and reason in str(refused.value)
    assert sorted(_files(first_run.home)) == before
    assert path.read_text(encoding="utf-8") == existing


def _snapshot(home):
    """Bytes and mtime of every file under *home*."""
    return {
        str(path): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(home.rglob("*"))
        if path.is_file()
    }


def test_repeat_registration_is_a_no_op(first_run, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-test")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-proj-test")
    for app in ("claude", "codex"):
        first = reg.register(app, home=first_run.home, trust_paths=first_run.keys)
        assert "first-run:written" in first

    claude = _claude_config(first_run.home)
    _assert_claude_trusted(claude, first_run)
    assert claude["hasCompletedOnboarding"] is True
    assert _claude_settings(first_run.home)["theme"] == "dark"
    assert _codex_config(first_run.home)["projects"][first_run.root]["trust_level"] == "trusted"
    before = _snapshot(first_run.home)

    for app in ("claude", "codex"):
        again = reg.register(app, home=first_run.home, trust_paths=first_run.keys)
        assert "first-run:current" in again

    assert _snapshot(first_run.home) == before


def _trust_layout(first_run, existing):
    """Seed the Codex config with *existing* (``{root}`` filled in) and return its path."""
    # JSON string escaping is valid TOML basic-string escaping (Windows backslashes).
    return _seed_codex(first_run.home, existing.replace('"{root}"', json.dumps(first_run.root)))


@pytest.mark.parametrize(
    ("existing", "trusted"),
    [
        (None, "both"),
        ('# note\n[projects."{root}"]\nother = 1\n', "both"),
        ('model = "x"\n', "both"),
        ('model = "x"', "both"),
        ('projects."{root}".other = 1\n', "both"),
        ('[projects]\n"{root}".other = 1\n', "both"),
        # A user's own trust level, even untrusted, wins.
        ('# notes\n[projects."{root}"]\ntrust_level = "untrusted"  # keep out\n', "booley"),
        # An inline table cannot take a new entry: both are skipped, registration goes on.
        ('projects = { "/elsewhere" = { trust_level = "trusted" } }\n', "none"),
    ],
    ids=[
        "absent",
        "existing-table",
        "new-table",
        "new-table-no-final-newline",
        "root-dotted-entry",
        "dotted-entry-in-table",
        "user-trust-level",
        "inline-table",
    ],
)
def test_codex_trust_layouts(first_run, capsys, existing, trusted):
    path = reg.codex_config_path(first_run.home)
    if existing is not None:
        _trust_layout(first_run, existing)

    status = reg.register("codex", home=first_run.home, trust_paths=first_run.keys)

    body = path.read_text(encoding="utf-8")
    projects = tomllib.loads(body)["projects"]
    expected = {"both": first_run.keys, "booley": (first_run.booley,), "none": ()}[trusted]
    assert [k for k in first_run.keys if projects.get(k, {}).get("trust_level") == "trusted"] == [
        *expected
    ]
    for kept in re.findall(r'#[^\n]*|trust_level = "untrusted"', existing or ""):
        assert kept in body
    if "other = 1" in (existing or ""):
        assert projects[first_run.root]["other"] == 1
    warnings = capsys.readouterr().err
    skipped = trusted == "none"
    assert all(key in warnings and "by hand" in warnings for key in first_run.keys) is skipped
    assert f"first-run:{'current' if skipped else 'written'}" in status
    assert "first-run:current" in reg.register(
        "codex", home=first_run.home, trust_paths=first_run.keys
    )
    assert path.read_text(encoding="utf-8") == body


def test_codex_trust_skips_a_path_whose_edit_fails(first_run, monkeypatch, capsys):
    from tomlkit.exceptions import TOMLKitError

    path = _trust_layout(first_run, '[projects."{root}"]\nother = 1\n')
    reg.register("codex", home=first_run.home)  # MCP and permissions current: no edit left
    # private: no valid layout fails one path's edit and takes the next path's (#5397's
    # plan lists the layouts tried).
    monkeypatch.setattr(reg, "_set_codex_table_key", Mock(side_effect=TOMLKitError("no fit")))

    status = reg.register("codex", home=first_run.home, trust_paths=first_run.keys)

    assert "first-run:written" in status

    projects = tomllib.loads(path.read_text(encoding="utf-8"))["projects"]
    assert projects[first_run.root] == {"other": 1}
    assert projects[first_run.booley] == {"trust_level": "trusted"}
    warnings = capsys.readouterr().err
    assert first_run.root in warnings and first_run.booley not in warnings


# ===========================================================================
# Per-CLI Codex gateway in a Booley-issued Sandbox (#2897)
# ===========================================================================

_GATEWAY_URL = "https://gw.example/v1"
_ISSUED_RECORD = "claude=subscription,codex=gateway"


def _gateway_start(monkeypatch, *, app, record, gateway_values=True):
    """Prepare a container start of the registrar hook; ``record=None`` is a hand-written spec."""
    monkeypatch.setenv("BOOLEY_AGENT_APP", app)
    pin_venue(monkeypatch, inside=True)
    if gateway_values:
        monkeypatch.setenv("BOOLEY_GATEWAY_URL", _GATEWAY_URL)
        monkeypatch.setenv("BOOLEY_GATEWAY_TOKEN", "SYNTHETIC_GATEWAY_TOKEN")
    if record is None:
        monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "gateway")
    else:
        monkeypatch.setenv("BOOLEY_AGENT_CLIS", record)
        monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "subscription")


def _assert_gateway_hidden(home):
    env_map = _claude_settings(home)["env"]
    assert [env_map[key] for key in _GATEWAY_KEYS] == [""] * len(_GATEWAY_KEYS)
    assert env_map["BOOLEY_HIDDEN_GATEWAY"] == "1"
    return env_map


@pytest.mark.parametrize("exported", [True, False], ids=["exported", "vs-code-without-exports"])
def test_issued_gateway_start_routes_codex_and_hides_the_gateway_from_claude(
    first_run, monkeypatch, capsys, exported
):
    _gateway_start(monkeypatch, app="claude", record=_ISSUED_RECORD, gateway_values=exported)
    settings_path = reg.claude_settings_path(first_run.home)
    settings_path.parent.mkdir()
    settings_path.write_text(json.dumps({"env": {"USER_KEY": "keep"}}), encoding="utf-8")

    code, err = _main(capsys)

    assert code == 0
    # Blanked even when unset: VS Code may export them on a later attach.
    assert _assert_gateway_hidden(first_run.home)["USER_KEY"] == "keep"
    assert "claude-gateway:hidden" in err
    assert ("gateway:written" if exported else "gateway:invalid") in err
    if exported:
        codex = _codex_config(first_run.home)
        assert codex["model_provider"] == "booley_gateway"
        assert codex["model_providers"]["booley_gateway"]["base_url"] == _GATEWAY_URL


def test_gateway_hiding_replaces_a_misshaped_env_map_once(first_run, monkeypatch):
    _gateway_start(monkeypatch, app="codex", record=_ISSUED_RECORD)
    path = reg.claude_settings_path(first_run.home)
    path.parent.mkdir()
    path.write_text(json.dumps({"env": ["not", "a", "map"], "theme": "dark"}), encoding="utf-8")

    assert reg.hide_gateway_from_claude(first_run.home) == "hidden"
    _assert_gateway_hidden(first_run.home)
    assert _claude_settings(first_run.home)["theme"] == "dark"
    os.utime(path, ns=(10**9, 10**9))

    assert reg.hide_gateway_from_claude(first_run.home) == "hidden"
    assert path.stat().st_mtime_ns == 10**9  # nothing changed, so the file is not rewritten


def test_unreadable_claude_settings_refuses_a_gateway_start(first_run, monkeypatch, capsys):
    _gateway_start(monkeypatch, app="codex", record=_ISSUED_RECORD)
    path = reg.claude_settings_path(first_run.home)
    path.parent.mkdir()
    path.write_text("{ not json", encoding="utf-8")

    code, err = _main(capsys)

    assert code == 1 and "registration refused" in err
    assert path.read_text(encoding="utf-8") == "{ not json"


@pytest.mark.parametrize(
    ("where", "broken"),
    [
        (reg.claude_config_path, '{"mcpServers": ["not", "an", "object"]}'),
        (reg.codex_config_path, "broken = ["),
    ],
    ids=["claude", "codex"],
)
def test_a_refused_registration_still_hides_the_gateway(
    first_run, _t3_code_answers, monkeypatch, capsys, where, broken
):
    _gateway_start(monkeypatch, app="claude", record=_ISSUED_RECORD)
    path = where(first_run.home)
    path.parent.mkdir(exist_ok=True)
    path.write_text(broken, encoding="utf-8")

    code, err = _main(capsys)

    assert code == 1 and "registration refused" in err
    _assert_gateway_hidden(first_run.home)
    # The Booley UI started once, after every registration and gateway step (#7953).
    assert _t3_code_answers == [_agent_configs()]


def test_an_auto_start_writes_or_drops_the_codex_gateway_before_t3_code(
    first_run, _t3_code_answers, monkeypatch
):
    """T3 Code checks Codex's auth once, as it starts (#7953)."""
    _gateway_start(monkeypatch, app="auto", record=None)
    entry.main()
    codex = reg.codex_config_path(first_run.home)
    assert b"booley_gateway" in (_t3_code_answers[0][2] or b"")

    monkeypatch.setenv("ANTHROPIC_API_KEY", "SYNTHETIC_KEY")  # `auto` now skips Codex
    entry.main()

    assert b"booley_gateway" not in codex.read_bytes()
    assert _t3_code_answers[1:] == [_agent_configs()]


def test_an_unexpected_registration_error_fails_the_start_before_t3_code(
    first_run, _t3_code_answers, monkeypatch
):
    monkeypatch.setenv("BOOLEY_AGENT_APP", "codex")
    (first_run.home / ".agents").write_bytes(b"")  # a file where Codex's skills go

    with pytest.raises(NotADirectoryError):
        entry.main()

    assert _t3_code_answers == []


def test_handwritten_gateway_start_leaves_claude_settings_alone(first_run, monkeypatch):
    """Guard: a hand-written Claude-app spec (no record) keeps Claude's environment."""
    _gateway_start(monkeypatch, app="claude", record=None)

    entry.main()

    assert "env" not in _claude_settings(first_run.home)
    assert not reg.codex_config_path(first_run.home).exists()


# ===========================================================================
# Every allowed Agent CLI is registered, each under its own policy (#2756)
# ===========================================================================


def _multi_cli_start(monkeypatch, *, app, record, primary_auth):
    """A container start of the registrar hook with *record* and *primary_auth*.

    ``record=None`` is a hand-written spec. No gateway values are exported, so a
    ``gateway`` policy is judged only by what the registrar writes.
    """
    _gateway_start(monkeypatch, app=app, record=record, gateway_values=False)
    if primary_auth is None:
        monkeypatch.delenv("BOOLEY_PRIMARY_AUTH", raising=False)
    else:
        monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", primary_auth)


def _booley_mcp_entries(home):
    """Which CLIs carry the ``booley`` MCP entry in *home*'s user config."""

    def has_entry(read, key):
        try:
            return "booley" in read(home).get(key, {})
        except (OSError, ValueError):  # a missing or deliberately broken config has no entry
            return False

    return {
        "claude": has_entry(_claude_config, "mcpServers"),
        "codex": has_entry(_codex_config, "mcp_servers"),
    }


def test_issued_sandbox_registers_every_listed_cli(first_run, monkeypatch, capsys):
    _multi_cli_start(
        monkeypatch, app="claude", record="claude=auto,codex=auto", primary_auth="auto"
    )

    code, err = _main(capsys)

    assert code == 0
    assert _booley_mcp_entries(first_run.home) == {"claude": True, "codex": True}
    linked = [
        sorted(link.name for link in (first_run.home / app / "skills").iterdir())
        for app in (".claude", ".agents")
    ]
    assert linked[0] and linked[0] == linked[1]
    assert "claude:written" in err and "codex:written" in err


@pytest.mark.parametrize("default", ["claude-default", "codex-default"])
def test_each_listed_cli_applies_its_own_recorded_policy(first_run, monkeypatch, capsys, default):
    if default == "claude-default":
        # Codex's API-key policy must not be judged under the default's subscription policy.
        _multi_cli_start(
            monkeypatch,
            app="claude",
            record="claude=subscription,codex=api_key",
            primary_auth="subscription",
        )
        monkeypatch.setenv("OPENAI_API_KEY", "SYNTHETIC_CODEX_KEY")
    else:
        # Claude's subscription login must be found although the default is on the gateway.
        _multi_cli_start(
            monkeypatch,
            app="codex",
            record="codex=gateway,claude=subscription",
            primary_auth="gateway",
        )
        login = first_run.home / ".claude" / ".credentials.json"
        login.parent.mkdir()
        (login.parent / ".booley-sandbox-login").write_bytes(b'{"schema_version": 1}\n')
        login.write_text(
            json.dumps({"claudeAiOauth": {"accessToken": "SYNTHETIC_ACCESS"}}), encoding="utf-8"
        )

    code, err = _main(capsys)

    assert code == 0 and "refused" not in err
    if default == "claude-default":
        auth_path = reg.codex_auth_path(first_run.home)
        assert json.loads(auth_path.read_text(encoding="utf-8")) == {
            "OPENAI_API_KEY": "SYNTHETIC_CODEX_KEY"
        }
    else:
        assert _claude_config(first_run.home)["hasCompletedOnboarding"] is True


@pytest.mark.parametrize("broken", ["claude", "codex"])
def test_one_cli_refusal_leaves_the_other_registered(first_run, monkeypatch, capsys, broken):
    _multi_cli_start(
        monkeypatch, app="claude", record="claude=auto,codex=auto", primary_auth="auto"
    )
    if broken == "claude":
        reg.claude_config_path(first_run.home).write_text("{not json", encoding="utf-8")
    else:
        _seed_codex(first_run.home, "broken = [")
    other = "codex" if broken == "claude" else "claude"

    code, err = _main(capsys)

    # The rest of the hook still runs, to help diagnose the refusal.
    assert code == 1 and first_run.doctor == [True]
    assert _booley_mcp_entries(first_run.home)[other] is True
    assert f"registration refused: {broken}:" in err
    assert f"{broken}:refused" in err
    assert f"{other}:written" in err


@pytest.mark.parametrize(
    "spec",
    [("claude", None, None), ("codex", None, None), ("codex", "codex=auto", "auto")],
    ids=["handwritten-claude", "handwritten-codex", "issued-codex"],
)
def test_single_cli_sandbox_registers_only_that_cli(first_run, monkeypatch, capsys, spec):
    """Guard: a Sandbox allowing one CLI registers it alone and prints no set suffix."""
    app, record, primary_auth = spec
    _multi_cli_start(monkeypatch, app=app, record=record, primary_auth=primary_auth)

    code, err = _main(capsys)

    assert code == 0
    expected = {"claude": False, "codex": False}
    expected[app] = True
    assert _booley_mcp_entries(first_run.home) == expected
    assert re.search(rf"(?<![-\w]){app}:written", err)
    other = "codex" if app == "claude" else "claude"
    assert not re.search(rf"(?<![-\w]){other}:", err)
    assert "clis:" not in err


def test_issued_auto_record_starts_in_the_visitor_mode(first_run, monkeypatch, capsys):
    from booley.config.agent import sandbox_cli_policy

    _multi_cli_start(monkeypatch, app="claude", record="claude=auto", primary_auth="auto")
    settings = reg.claude_settings_path(first_run.home)
    settings.parent.mkdir(parents=True, exist_ok=True)
    # A pinned subscription policy refuses this key; the visitor mode keeps it.
    settings.write_text(
        json.dumps({"env": {"ANTHROPIC_API_KEY": "SYNTHETIC_KEY"}}), encoding="utf-8"
    )

    code, err = _main(capsys)

    assert code == 0 and "refused" not in err
    assert "claude:written" in err
    assert sandbox_cli_policy("claude") == "visitor"


def test_subscription_refusal_on_shared_volume_names_the_file(first_run, monkeypatch, capsys):
    _multi_cli_start(
        monkeypatch, app="codex", record="codex=subscription", primary_auth="subscription"
    )
    auth_path = reg.codex_auth_path(first_run.home)
    auth_path.parent.mkdir(parents=True, exist_ok=True)
    (auth_path.parent / ".booley-sandbox-login").write_bytes(b'{"schema_version": 1}\n')
    auth_path.write_text(
        json.dumps({"OPENAI_API_KEY": "SYNTHETIC_KEY", "tokens": {"access_token": "SYNTHETIC"}}),
        encoding="utf-8",
    )

    code, err = _main(capsys)

    assert code == 1
    assert "auth.json" in err
    assert SIGN_IN["codex"] in err
    assert "`codex login --device-auth` in a container terminal" in err
    assert "recreate the Sandbox" not in err
    assert not reg.codex_config_path(first_run.home).exists()

    auth_path.unlink()
    code, err = _main(capsys)

    assert code == 0 and "refused" not in err
    assert "codex:written" in err


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"env": {"ANTHROPIC_AUTH_TOKEN": "SYNTHETIC_KEY"}}, "env.ANTHROPIC_AUTH_TOKEN"),
        ({"env": {"ANTHROPIC_API_KEY": "SYNTHETIC_KEY"}}, "env.ANTHROPIC_API_KEY"),
        ({"env": "SYNTHETIC"}, "env is not an object"),
        ({"apiKeyHelper": "/bin/true"}, "remove apiKeyHelper"),
    ],
)
def test_subscription_refuses_a_claude_bearer_kept_in_settings(
    first_run, monkeypatch, capsys, payload, expected
):
    _multi_cli_start(
        monkeypatch, app="claude", record="claude=subscription", primary_auth="subscription"
    )
    settings = reg.claude_settings_path(first_run.home)
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps(payload), encoding="utf-8")

    code, err = _main(capsys)

    assert code == 1
    assert expected in err and "settings.json" in err
    assert "recreate the Sandbox" not in err


def _host_login_body(app: str) -> str:
    return (
        '{"claudeAiOauth":{"accessToken":"HOST"}}'
        if app == "claude"
        else '{"tokens":{"access_token":"HOST"},"OPENAI_API_KEY":null}'
    )


@pytest.mark.parametrize("app", ["claude", "codex"])
def test_sandbox_login_cleans_copied_login_once_and_keeps_in_sandbox_login(
    app: str, first_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, booley_toml = first_run.home, first_run.booley_dir / "config" / "booley.toml"
    booley_toml.write_bytes(b"")
    _multi_cli_start(
        monkeypatch, app=app, record=f"{app}=subscription", primary_auth="subscription"
    )
    login = auth_token.subscription_creds_path(app, home=home)
    login.parent.mkdir(parents=True, exist_ok=True)
    host_body = _host_login_body(app)
    in_sandbox_body = host_body.replace("HOST", "SANDBOX")
    login.write_bytes(host_body.encode())
    if app == "claude":
        (home / ".booley-oauth-token-seed").write_bytes(b"STORED_SEED")
        reg.claude_settings_path(home).write_bytes(
            json.dumps({"env": {"CLAUDE_CODE_OAUTH_TOKEN": "STORED"}, "keep": 1}).encode()
        )

    reg.register(app, home=home)
    assert not login.exists() and (login.parent / ".booley-sandbox-login").is_file()
    if app == "claude":
        assert _claude_settings(home)["keep"] == 1 and "env" not in _claude_settings(home)
        assert "hasCompletedOnboarding" not in _claude_config(home)

    login.write_bytes(in_sandbox_body.encode())
    if app == "claude":
        reg.claude_config_path(home).unlink()
    reg.register(app, home=home)
    assert login.read_text(encoding="utf-8") == in_sandbox_body
    if app == "claude":
        assert _claude_config(home)["hasCompletedOnboarding"] is True
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "EXPORTED")
        reg.register(app, home=home)
        assert _claude_settings(home)["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "EXPORTED"
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
        reg.register(app, home=home)
        assert "env" not in _claude_settings(home)


@pytest.mark.parametrize("app", ["claude", "codex"])
def test_sandbox_login_leaves_visitor_policy_untouched(
    app: str, first_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, booley_toml = first_run.home, first_run.booley_dir / "config" / "booley.toml"
    booley_toml.write_bytes(b"")
    login = auth_token.subscription_creds_path(app, home=home)
    login.parent.mkdir(parents=True, exist_ok=True)
    body = _host_login_body(app).replace("HOST", "SANDBOX")
    login.write_bytes(body.encode())
    _multi_cli_start(monkeypatch, app=app, record=f"{app}=auto", primary_auth="auto")

    reg.apply_stored_credential(app, home=home)
    assert login.read_text(encoding="utf-8") == body
    assert not (login.parent / ".booley-sandbox-login").exists()


def test_post_signin_applies_claude_first_run_settings_without_overwriting_existing(
    first_run, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = first_run.home
    (first_run.booley_dir / "config" / "booley.toml").write_bytes(b"")
    _multi_cli_start(
        monkeypatch, app="claude", record="claude=subscription", primary_auth="subscription"
    )
    assert incontainer_t3.main(["post-signin"]) == 0
    assert not reg.claude_config_path(home).exists()
    assert not reg.claude_settings_path(home).exists()

    login = auth_token.subscription_creds_path("claude", home=home)
    login.parent.mkdir(parents=True, exist_ok=True)
    login.write_bytes(_host_login_body("claude").replace("HOST", "SANDBOX").encode())
    assert incontainer_t3.main(["post-signin"]) == 0
    assert _claude_config(home)["hasCompletedOnboarding"] is True
    assert _claude_settings(home)["theme"] == "dark"

    _write_claude_config(home, {"hasCompletedOnboarding": False, "keep": 1})
    reg.claude_settings_path(home).write_bytes(json.dumps({"theme": "light"}).encode())
    assert incontainer_t3.main(["post-signin"]) == 0
    assert _claude_config(home)["hasCompletedOnboarding"] is False
    assert _claude_config(home)["keep"] == 1
    assert _claude_settings(home)["theme"] == "light"

    _write_claude_config(home, {"theme": "light-daltonized"})
    reg.claude_settings_path(home).unlink()
    assert incontainer_t3.main(["post-signin"]) == 0
    assert _claude_config(home)["hasCompletedOnboarding"] is True
    assert _claude_config(home)["theme"] == "light-daltonized"
    assert not reg.claude_settings_path(home).exists()

    reg.claude_config_path(home).write_bytes(b"{not json")
    assert incontainer_t3.main(["post-signin"]) == 1
    assert "error:" in capsys.readouterr().err
    assert reg.claude_config_path(home).read_bytes() == b"{not json"


@pytest.mark.parametrize(
    ("listener", "refresh", "calls", "hint"),
    [
        pytest.param("env-own", "Success", 1, False, id="checked"),
        pytest.param("env-own", "Failure", 1, True, id="refused"),
        pytest.param("env-own", "hang-up", 1, True, id="hang-up"),
        pytest.param("env-own", "split", 1, False, id="reply-in-two-chunks"),
        pytest.param("env-own", "no-upgrade", 0, True, id="no-upgrade"),
        pytest.param("env-other", "Success", 0, False, id="not-this-t3-code"),
    ],
)
def test_post_signin_has_booley_ui_check_its_providers(
    first_run, tmp_path, monkeypatch, capsys, listener, refresh, calls, hint
) -> None:
    volume, refreshed = tmp_path / "t3-volume", []
    write_t3_server_cli(tmp_path, show="", pairing="")
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    monkeypatch.setenv("BOOLEY_T3_BASE_DIR", str(volume))
    with t3_listener(listener, refreshed=refreshed, refresh=refresh) as port:
        monkeypatch.setattr(reg, "T3_PORT", port)  # boundary: T3 Code's fixed port
        write_t3_runtime(volume, pid=os.getpid(), port=port, environment_id="env-own")

        assert incontainer_t3.main(["post-signin"]) == 0

    assert refreshed == [("server.refreshProviders", {})] * calls
    assert ("press refresh" in capsys.readouterr().err) is hint


def test_broken_claude_config_still_has_booley_ui_check_its_providers(
    first_run, tmp_path, monkeypatch
) -> None:
    volume, refreshed = tmp_path / "t3-volume", []
    write_t3_server_cli(tmp_path, show="", pairing="")
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    monkeypatch.setenv("BOOLEY_T3_BASE_DIR", str(volume))
    login = auth_token.subscription_creds_path("claude", home=first_run.home)
    login.parent.mkdir(parents=True, exist_ok=True)
    login.write_bytes(_host_login_body("claude").replace("HOST", "SANDBOX").encode())
    reg.claude_config_path(first_run.home).write_bytes(b"{not json")
    with t3_listener("env-own", refreshed=refreshed) as port:
        monkeypatch.setattr(reg, "T3_PORT", port)  # boundary: T3 Code's fixed port
        write_t3_runtime(volume, pid=os.getpid(), port=port, environment_id="env-own")

        assert incontainer_t3.main(["post-signin"]) == 1

    assert refreshed == [("server.refreshProviders", {})]


def test_start_incontainer_ui_short_circuits_before_resolving_start_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from booley.runtime import session

    def fail_start_dir() -> Path:
        raise AssertionError("start directory must not be resolved when UI is skipped or off")

    monkeypatch.delenv(reg.NO_UI_ENV, raising=False)
    assert session.start_incontainer_ui(fail_start_dir, ()) == "t3:skipped dashboard:skipped"

    monkeypatch.setenv(reg.NO_UI_ENV, "1")
    assert session.start_incontainer_ui(fail_start_dir, ("claude",)) == "t3:off dashboard:off"


def test_dashboard_and_t3_startup_use_booley_paths_and_make_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    from booley.core.directories import run_roots

    other, project = tmp_path / "other", tmp_path / "target"
    (other / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (project / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (other / ".booley" / "config" / "booley.toml").write_bytes(b'[project]\nname = "other"\n')
    (project / ".booley" / "config" / "booley.toml").write_bytes(b'[project]\nname = "target"\n')

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    t3 = _t3_code(monkeypatch, volume=tmp_path / "t3-volume")

    assert reg.ensure_dashboard_server(project) == "started"
    assert reg.ensure_t3_server(project) == "started"
    assert (project / ".booley" / "build" / "dashboard.log").is_file()
    assert (project / ".booley" / "build" / "t3-serve.log").is_file()
    assert not (other / ".booley" / "build").exists()
    assert t3.projects[str(project)] == "target"
    # T3 Code's worktree folder ignores itself before `t3 serve` runs (ADR 0111).
    worktrees = project / ".booley" / "t3-worktrees"
    assert (worktrees / ".gitignore").read_bytes() == b"*\n"

    # A file holding the name keeps `t3 serve` from running and is left as is.
    t3.running = False
    shutil.rmtree(worktrees)
    worktrees.write_bytes(b"not a folder")
    assert reg.ensure_t3_server(project) == "failed"
    assert len(t3.served) == 1
    assert worktrees.read_bytes() == b"not a folder"
    worktrees.unlink()

    removed = project / ".booley"
    monkeypatch.setenv("BOOLEY_DIR", str(removed))
    shutil.rmtree(removed)
    t3.dashboard_running = False
    t3.running = False
    with run_roots(removed), pytest.warns(UserWarning, match="does not exist"):
        assert reg.ensure_dashboard_server(project) == "failed"
        assert reg.ensure_t3_server(project) == "failed"
    assert not removed.exists()


def _track_config_writes(
    monkeypatch: pytest.MonkeyPatch, targets: tuple[Path, ...]
) -> tuple[dict[Path, int], dict[Path, int]]:
    """Count atomic ``Path.replace`` vs direct non-atomic writes to each resolved target."""
    resolved_targets = [path.resolve() for path in targets]
    atomic = dict.fromkeys(resolved_targets, 0)
    direct = dict.fromkeys(resolved_targets, 0)
    real_replace = Path.replace
    real_write_text = Path.write_text
    real_open = os.open

    def counted_replace(self: Path, target: Path | str) -> Path:
        resolved = Path(target).resolve()
        if resolved in atomic:
            atomic[resolved] += 1
        return real_replace(self, target)

    def counted_write_text(self: Path, data: str, *args, **kwargs) -> int:
        resolved = self.resolve()
        if resolved in direct:
            direct[resolved] += 1
        return real_write_text(self, data, *args, **kwargs)

    def counted_open(path, flags: int, *args, **kwargs) -> int:
        if flags & (os.O_WRONLY | os.O_RDWR) and isinstance(path, (str, bytes, os.PathLike)):
            resolved = Path(os.fsdecode(path)).resolve()
            if resolved in direct:
                direct[resolved] += 1
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(Path, "replace", counted_replace)
    monkeypatch.setattr(Path, "write_text", counted_write_text)
    monkeypatch.setattr(os, "open", counted_open)
    return atomic, direct


def _check_single_atomic_codex(scenario: str, first_run, monkeypatch: pytest.MonkeyPatch) -> None:
    home = first_run.home
    config, auth = reg.codex_config_path(home), reg.codex_auth_path(home)
    if scenario == "codex-gateway":
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_bytes(b'# user comment\r\nmodel = "existing"\r\n')
        monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "gateway")
        monkeypatch.setenv("BOOLEY_GATEWAY_URL", _GATEWAY_URL)
        monkeypatch.setenv("BOOLEY_GATEWAY_TOKEN", "SYNTHETIC_GATEWAY_TOKEN")
        atomic, direct = _track_config_writes(monkeypatch, (config,))
        reg.register("codex", home=home, trust_paths=first_run.keys)
        assert atomic == {config.resolve(): 1} and direct == {config.resolve(): 0}
        assert b"# user comment\r\n" in config.read_bytes()
        parsed = _codex_config(home)
        assert parsed["mcp_servers"]["booley"]["url"] == reg.http_url()
        assert parsed["approval_policy"] == "never"
        assert parsed["projects"][first_run.root]["trust_level"] == "trusted"
        assert "booley_gateway" in parsed["model_providers"]
        reg.register("codex", home=home, trust_paths=first_run.keys)
        assert atomic == {config.resolve(): 1} and direct == {config.resolve(): 0}
        return

    monkeypatch.setenv("OPENAI_API_KEY", "SYNTHETIC_KEY")
    atomic, direct = _track_config_writes(monkeypatch, (config, auth))
    reg.register("codex", home=home, trust_paths=first_run.keys)
    assert atomic == {config.resolve(): 1, auth.resolve(): 1}
    assert direct == {config.resolve(): 0, auth.resolve(): 0}
    if os.name != "nt":
        assert auth.stat().st_mode & 0o777 == 0o600
    assert json.loads(auth.read_text(encoding="utf-8")) == {"OPENAI_API_KEY": "SYNTHETIC_KEY"}
    reg.register("codex", home=home, trust_paths=first_run.keys)
    assert atomic == {config.resolve(): 1, auth.resolve(): 1}
    assert direct == {config.resolve(): 0, auth.resolve(): 0}


def _check_single_atomic_claude(
    scenario: str, first_run, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = first_run.home
    claude_cfg, claude_settings = reg.claude_config_path(home), reg.claude_settings_path(home)
    claude_settings.parent.mkdir(parents=True, exist_ok=True)
    if scenario == "claude-credential":
        monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "api_key")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "SYNTHETIC_KEY")
        monkeypatch.setenv("ANTHROPIC_WORKSPACE_ID", "ws-123")
        claude_settings.write_bytes(
            json.dumps({"env": {"CLAUDE_CODE_OAUTH_TOKEN": "STALE"}}).encode()
        )
        atomic, direct = _track_config_writes(monkeypatch, (claude_cfg, claude_settings))
        reg.register("claude", home=home, trust_paths=first_run.keys)
        assert atomic == {claude_cfg.resolve(): 1, claude_settings.resolve(): 1}
        assert direct == {claude_cfg.resolve(): 0, claude_settings.resolve(): 0}
        if os.name != "nt":
            assert claude_settings.stat().st_mode & 0o777 == 0o600
        settings = _claude_settings(home)
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in settings["env"]
        assert settings["env"]["ANTHROPIC_CUSTOM_HEADERS"] == "anthropic-workspace-id: ws-123"
        assert settings["permissions"]["defaultMode"] == "bypassPermissions"
        assert settings["theme"] == "dark"
        reg.register("claude", home=home, trust_paths=first_run.keys)
        assert atomic == {claude_cfg.resolve(): 1, claude_settings.resolve(): 1}
        assert direct == {claude_cfg.resolve(): 0, claude_settings.resolve(): 0}
        return

    _gateway_start(monkeypatch, app="claude", record=_ISSUED_RECORD)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC_TOKEN")
    claude_settings.write_bytes(json.dumps({"env": {"USER_KEY": "keep"}}).encode())
    atomic, direct = _track_config_writes(monkeypatch, (claude_cfg, claude_settings))
    assert _main(capsys)[0] == 0
    assert atomic == {claude_cfg.resolve(): 1, claude_settings.resolve(): 1}
    assert direct == {claude_cfg.resolve(): 0, claude_settings.resolve(): 0}
    assert _assert_gateway_hidden(home)["USER_KEY"] == "keep"
    assert _main(capsys)[0] == 0
    assert atomic == {claude_cfg.resolve(): 1, claude_settings.resolve(): 1}
    assert direct == {claude_cfg.resolve(): 0, claude_settings.resolve(): 0}


@pytest.mark.parametrize(
    "scenario", ["codex-gateway", "codex-credential", "claude-credential", "claude-gateway"]
)
def test_registration_publishes_each_config_file_once_atomically(
    scenario: str, first_run, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    if scenario.startswith("codex-"):
        _check_single_atomic_codex(scenario, first_run, monkeypatch)
    else:
        _check_single_atomic_claude(scenario, first_run, monkeypatch, capsys)


def test_upsert_claude_rejects_null_mcp_servers_without_writing(tmp_path: Path) -> None:
    path = reg.claude_config_path(tmp_path)
    raw = b'{"mcpServers": null}\n'
    path.write_bytes(raw)
    with pytest.raises(ValueError, match="mcpServers must be an object"):
        reg.upsert_claude(path)
    assert path.read_bytes() == raw
