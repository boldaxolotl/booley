"""Required CLI commands refuse absent Project context before dispatch."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pytest

from booley.harness import booley as cli
from booley.harness import project_context
from booley.runtime.docs_links import SITE_URL
from booley.runtime.runtime_context import RuntimeLocation
from tests.harness.test_session_runtime import _linked_project
from tests.sandbox_venue_fake import place

_NO_PROJECT = "ERROR: not a Booley Project; cd into one or run `booley init`.\n"


def _command_paths(parser, prefix=()):
    # Private argparse attributes: no public interface lists the command paths a parser
    # accepts, and the sweep below must cover each one the parser adds.
    arguments = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            continue
        if action.required:
            value = str(next(iter(action.choices))) if action.choices else "example"
            if action.type in (int, float):
                value = "1"
            if action.option_strings:
                arguments.append(action.option_strings[0])
            count = action.nargs if isinstance(action.nargs, int) else 1
            arguments.extend([value] * count)
    prefix = (*prefix, *arguments)
    subcommands = next(
        (a for a in parser._actions if isinstance(a, argparse._SubParsersAction)), None
    )
    if subcommands is None:
        return [prefix]
    parents = [] if subcommands.required or not prefix else [prefix]
    return parents + [
        path
        for name, child in subcommands.choices.items()
        for path in _command_paths(child, (*prefix, name))
    ]


# Private on purpose: no public interface lists every command path or resolves its
# per-invocation Project binding, and this sweep must cover each one the parser adds.
REQUIRED_PATHS = [
    path
    for path in _command_paths(cli._build_parser())
    if project_context.command_project_binding(path[0], cli._build_parser().parse_args(list(path)))
    is project_context.ProjectBinding.REQUIRED
]


def _enter_empty_checkout(root, monkeypatch, *, git_checkout):
    """Make *root* the working directory: an empty folder or a bare git checkout."""
    root.mkdir()
    monkeypatch.chdir(root)
    if git_checkout:
        (root / ".git").mkdir()
        (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    for variable in ("BOOLEY_DIR", "RTL_PROJECT_ROOT", "BOOLEY_CONTAINER"):
        monkeypatch.delenv(variable, raising=False)


def test_required_commands_refuse_outside_project(tmp_path, monkeypatch, capsys):
    place(monkeypatch, RuntimeLocation.HOST)
    # `session prepare` refuses before Project selection, in any folder.
    skipped = {("init",), ("session", "prepare")}
    cases = [
        (path, git) for path in REQUIRED_PATHS for git in (False, True) if path not in skipped
    ]
    for number, (path, git_checkout) in enumerate(cases):
        _enter_empty_checkout(tmp_path / f"case{number}", monkeypatch, git_checkout=git_checkout)
        monkeypatch.setattr(sys, "argv", ["booley", *path])
        assert cli.main() == 2, path
        captured = capsys.readouterr()
        assert captured.out == "", path
        assert captured.err == (
            "ERROR: Cannot determine owning Project; run from the Project Root.\n"
            if path[0] == "session"
            else "ERROR: not a Booley Project; cd into one or run `booley init`.\n"
        ), path


def test_missing_project_hint_names_where_to_run_init(tmp_path, monkeypatch, capsys):
    """Both missing-Project refusals (command and explicit selection) read per location."""
    place(monkeypatch, RuntimeLocation.HOST)
    hints = {
        "HOST": "run `booley init`.",
        "HAND_WRITTEN_SANDBOX": "run `booley init` in this Sandbox.",
        "ISSUED_SANDBOX": "run `booley init` on the host.",
    }
    for number, (location, hint) in enumerate(hints.items()):
        _enter_empty_checkout(tmp_path / f"case{number}", monkeypatch, git_checkout=True)
        place(monkeypatch, RuntimeLocation[location])
        for argv in (["targets"], ["targets", "--project", str(tmp_path / f"case{number}")]):
            monkeypatch.setattr(sys, "argv", ["booley", *argv])
            assert cli.main() == 2, (location, argv)
            assert capsys.readouterr().err.endswith(f"cd into one or {hint}\n")


@pytest.mark.parametrize("argv", [["targets"], ["upgrade", "status"]])
def test_missing_project_with_real_parser(argv, monkeypatch, tmp_path, capsys):
    """Named commands, so a binding the sweep derives its cases from cannot drop them."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.delenv("RTL_PROJECT_ROOT", raising=False)
    monkeypatch.setattr(sys, "argv", ["booley", *argv])
    assert cli.main() == 2
    assert "not a Booley Project" in capsys.readouterr().err


@pytest.mark.parametrize("git_checkout", [False, True])
def test_init_accepts_uninitialized_folder(git_checkout, tmp_path, monkeypatch):
    if git_checkout:
        (tmp_path / ".git").mkdir()
        (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["booley", "init"])
    monkeypatch.delenv("RTL_PROJECT_ROOT", raising=False)
    place(monkeypatch, RuntimeLocation.HOST)
    # Private on purpose: a source checkout is never the installed wheel host init requires,
    # and the handler records the root it would initialize instead of running init.
    monkeypatch.setattr(cli, "_host_install_authority_error", lambda *_: None)
    roots = []
    monkeypatch.setitem(cli._EARLY_COMMANDS, "init", lambda _args, root: roots.append(root) or 0)
    assert cli.main() == 0
    assert roots == [tmp_path]


@pytest.mark.parametrize(
    "selection", ["explicit", "stale-env", "source-env", "cwd-without-project"]
)
def test_invalid_project_selection_is_a_clean_cli_error(selection, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.delenv("RTL_PROJECT_ROOT", raising=False)
    target = tmp_path / "selected"
    target.mkdir()
    argv = ["booley", "doctor"]
    if selection == "explicit":
        argv += ["--project", str(target)]
    elif selection == "stale-env":
        monkeypatch.setenv("BOOLEY_DIR", str(target / "missing"))
    elif selection == "source-env":
        (target / "pyproject.toml").write_text("[tool.booley]\nsource_checkout = true\n")
        monkeypatch.setenv("BOOLEY_DIR", str(target / ".booley"))
    if selection == "cwd-without-project":
        monkeypatch.chdir(target)
        # Private on purpose: prevent a base-red pass from running real Doctor probes.
        monkeypatch.setitem(cli._EARLY_COMMANDS, "doctor", lambda _args, _root: 0)
    monkeypatch.setattr(sys, "argv", argv)
    assert cli.main() == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("ERROR: ")
    assert len(captured.err.splitlines()) == 1
    assert "Traceback" not in captured.err
    assert "UserWarning" not in captured.err


def test_project_selection_permission_error_is_clean(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("RTL_PROJECT_ROOT", raising=False)
    monkeypatch.setattr(sys, "argv", ["booley", "doctor"])

    def refuse(_cls, _root):
        raise PermissionError("Booley Directory is not readable")

    # Patch Booley boundary: chmod cannot reliably trigger PermissionError on Windows or as root.
    monkeypatch.setattr("booley.core.booley_dir.BooleyPaths.for_checkout", classmethod(refuse))
    assert cli.main() == 2
    assert capsys.readouterr().err == (
        "ERROR: cannot access Booley Directory: Booley Directory is not readable\n"
    )


def _unexpected_runtime_work(*_args, **_kwargs):
    raise AssertionError("help or argument error reached runtime work")


@pytest.mark.parametrize("directory", ["plain", "git", "source", "project"])
@pytest.mark.parametrize("argv", [[], ["--project", "missing"]])
def test_bare_host_help_precedes_project_and_runtime_work(
    directory, argv, tmp_path, monkeypatch, capsys
):
    if directory != "plain":
        (tmp_path / ".git").mkdir()
        (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    if directory == "source":
        (tmp_path / "pyproject.toml").write_text("[tool.booley]\nsource_checkout = true\n")
    if directory == "project":
        (tmp_path / ".booley").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / "stale"))
    monkeypatch.setenv("RTL_PROJECT_ROOT", str(tmp_path / "missing"))
    monkeypatch.setattr(sys, "argv", ["booley", *argv])
    place(monkeypatch, RuntimeLocation.HOST)
    monkeypatch.setattr(project_context, "find_project_root", _unexpected_runtime_work)
    monkeypatch.setattr(cli.runtime_context, "ensure_proxy_env", _unexpected_runtime_work)
    with pytest.raises(SystemExit) as error:
        cli.main()  # resolving the stale selections above would refuse instead of helping
    assert error.value.code == 0
    output = capsys.readouterr()
    assert output.err == ""
    help_text = " ".join(output.out.split())  # the hint wraps to the terminal width
    for text in (
        "usage: booley",
        "board",
        "doctor",
        "booley bootstrap",
        "booley init",
        "booley session up",
        "Booley UI thread",
        f"{SITE_URL}docs/setup/",
    ):
        assert text in help_text
    assert "devcontainer" not in help_text


@pytest.mark.parametrize("inside", [False, True])
@pytest.mark.parametrize(
    ("flag", "code", "error"),
    [
        ("--help", 0, ""),
        ("--version", 0, ""),
        ("--board", 2, "unrecognized arguments"),
        ("-b", 2, "unrecognized arguments"),
        ("--cheat", 2, "unrecognized arguments"),
        ("--doctor", 2, "unrecognized arguments"),
        ("--unknown", 2, "unrecognized arguments"),
        ("--project", 2, "expected one argument"),
    ],
)
def test_top_level_options_exit_before_project_work(
    inside, flag, code, error, monkeypatch, capsys
):
    monkeypatch.setattr(sys, "argv", ["booley", flag])
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX if inside else RuntimeLocation.HOST)
    # Tripwires: no output shows that the parser exits before project or runtime work.
    monkeypatch.setattr(project_context, "find_project_root", _unexpected_runtime_work)
    monkeypatch.setattr(cli.runtime_context, "ensure_proxy_env", _unexpected_runtime_work)
    with pytest.raises(SystemExit) as exited:
        cli.main()
    assert exited.value.code == code
    output = capsys.readouterr()
    assert bool(output.out) is (code == 0)
    assert (error in output.err) if error else not output.err


@pytest.fixture
def cli_project(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / ".git").mkdir()
    (project / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (project / ".booley").mkdir()
    monkeypatch.chdir(project)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.delenv("RTL_PROJECT_ROOT", raising=False)
    monkeypatch.setattr(cli.runtime_context, "ensure_proxy_env", lambda: False)
    return project


_ISSUED, _HAND_WRITTEN = RuntimeLocation.ISSUED_SANDBOX, RuntimeLocation.HAND_WRITTEN_SANDBOX


@pytest.mark.parametrize(
    ("command", "venue", "setting"),
    [
        ("cheat", RuntimeLocation.HOST, None),
        ("cheat", _ISSUED, None),
        ("doctor", _ISSUED, None),
        ("doctor", _HAND_WRITTEN, "visitor"),
        ("doctor", _HAND_WRITTEN, "unproxied"),
    ],
    ids=[
        "cheat-host",
        "cheat-sandbox",
        "doctor-issued",
        "doctor-hand-written-visitor",
        "doctor-unproxied",
    ],
)
def test_canonical_replacements_dispatch(command, venue, setting, cli_project, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["booley", command])
    place(monkeypatch, venue)
    if setting == "visitor":  # Visitor mode: a hand-written Sandbox with no agent sign-in
        (cli_project / ".booley" / "config").mkdir(parents=True, exist_ok=True)
        (cli_project / ".booley" / "config" / "booley.toml").write_bytes(
            b'[agent]\nauth = "visitor"\n'
        )
    if setting == "unproxied":  # an Unproxied Sandbox
        monkeypatch.setenv("BOOLEY_EGRESS", "unproxied")
    calls = []
    # Private on purpose: the handler records how the command was routed; the real
    # Doctor and cheatsheet would test themselves, not this dispatch.
    monkeypatch.setitem(
        cli._EARLY_COMMANDS, command, lambda args, root: calls.append((args.command, root)) or 19
    )
    assert cli.main() == 19
    expected_root = None if command == "cheat" else cli_project
    assert calls == [(command, expected_root)]


@pytest.mark.parametrize(
    ("command", "container_host"),
    [("dashboard", False), ("doctor", False), ("doctor", True)],
    ids=["dashboard", "doctor-host", "doctor-container-host"],
)
def test_explicit_sandbox_commands_still_refuse_host(
    command, container_host, cli_project, monkeypatch, capsys
):
    monkeypatch.setattr(sys, "argv", ["booley", command])
    place(monkeypatch, RuntimeLocation.HOST, container_host=container_host)
    # Private on purpose: without the refusal the real dashboard would start its server
    # and the real Doctor would run its checks.
    monkeypatch.setitem(cli._EARLY_COMMANDS, command, _unexpected_runtime_work)
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2
    err = capsys.readouterr().err
    assert "runs inside the Booley Sandbox" in err
    assert f"booley session enter -- booley {command}" in err


@pytest.mark.parametrize("location", ["plain", "orphan-worktree"])
def test_session_without_owner_requires_project_root(tmp_path, monkeypatch, capsys, location):
    monkeypatch.chdir(tmp_path)
    if location == "orphan-worktree":
        (tmp_path / ".git").write_text("gitdir: /missing/worktrees/orphan\n")
    for key in ("BOOLEY_DIR", "RTL_PROJECT_ROOT", "BOOLEY_CONTAINER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(sys, "argv", ["booley", "session", "status"])
    result = cli.main()
    text = capsys.readouterr().err
    assert "run from the Project Root" in text, (
        "unresolvable session must direct the user to the Project Root"
    )
    assert result == 2
    assert "booley init" not in text and "Traceback" not in text


@pytest.mark.parametrize("command", ["doctor", "targets"])
@pytest.mark.parametrize(
    "placement", ["outside", "outside-unprojected-main", "outside-unreadable-main", "under-root"]
)
def test_linked_worktree_names_its_project_root(placement, command, tmp_path, monkeypatch, capsys):
    # Each command in its venue: `booley doctor` runs only in the Sandbox.
    place(
        monkeypatch,
        RuntimeLocation.ISSUED_SANDBOX if command == "doctor" else RuntimeLocation.HOST,
    )
    root, _ = _linked_project(tmp_path, monkeypatch, external=placement.startswith("outside"))
    main = root.resolve()
    hint = f"ERROR: this is a linked worktree of {main}; run from the Project Root {main}.\n"
    # In the Sandbox, the refusal sends `booley init` to the host.
    no_project = (
        _NO_PROJECT.replace("`.", "` on the host.") if command == "doctor" else _NO_PROJECT
    )
    expected = {"outside": (2, hint), "under-root": (0, "")}.get(placement, (2, no_project))
    if placement == "outside-unprojected-main":
        (root / ".booley").rmdir()
    elif placement == "outside-unreadable-main":
        # Before Python 3.14, an unreadable main checkout raises here probing `.booley`.
        exists, marker = Path.exists, main / ".booley"

        def denied(path, **kwargs):
            if path == marker:
                raise PermissionError(13, "Permission denied", str(path))
            return exists(path, **kwargs)

        monkeypatch.setattr(Path, "exists", denied)
    monkeypatch.setattr(sys, "argv", ["booley", command])
    # Private on purpose: the real commands need a full Project; only the precondition is tested.
    monkeypatch.setitem(cli._EARLY_COMMANDS, command, lambda _args, _root: 0)
    assert (cli.main(), capsys.readouterr().err) == expected
