"""Tests for booley.py."""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import sys
import types
from argparse import Namespace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import booley
from booley import __version__
from booley.harness import booley as tlr
from booley.harness import bootstrap_cli, project_context, sandbox_stop_warning, session_cmd
from booley.runtime import health, host_install, job_records
from booley.runtime.lifecycle_lock import LifecycleLockError
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.sandbox_apply import UNKNOWN_SANDBOX_STEPS
from booley.runtime.session.session_runtime import SessionError
from booley.runtime.version_attribution import VersionAttribution, VersionOrigin
from tests.fake_docker_executable import install_fake_docker
from tests.sandbox_venue_fake import place, point_mounts
from tests.subprocess_budget import run_bounded_child

TICKETS_REL = Path(".booley") / "tickets"


@pytest.fixture(autouse=True)
def _outside_any_job(monkeypatch):
    """CLI dispatch tests never record a Standalone Job into a real Project (e.g. inside a Sandbox)."""
    for name in ("BOOLEY_DIR", "BOOLEY_RUN_ID", "_BOOLEY_CLI_INVOCATION_ORIGIN"):
        monkeypatch.delenv(name, raising=False)


# ===========================================================================
# Parser flags
# ===========================================================================


def _parse_argv(monkeypatch, *argv):
    # Kept private: the parser's only public entry point, main(), also dispatches the command.
    monkeypatch.setattr(sys, "argv", ["booley", *argv])
    return tlr._parse_cli()


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["doctor", "--deep"], {"command": "doctor", "deep": True}),
        (["doctor", "--concise"], {"concise": True}),
        (["doctor", "--deep", "--skip-agent-checks"], {"skip_agent_checks": True}),
        (["doctor", "--agent-checks"], {"agent_checks": True, "deep": False}),
        (["init", "--auth", "api-key"], {"auth": "api_key"}),
        (["init", "--scaffold", "demo"], {"style_lint": None}),
        (["init", "--scaffold", "demo", "--no-style-lint"], {"style_lint": False}),
        (["init", "--scaffold", "demo", "--style-lint"], {"style_lint": True}),
        (["init", "--skip-credentials"], {"skip_credentials": True}),
        (
            ["bootstrap", "--update", "--verbose"],
            {"command": "bootstrap", "update": True, "verbose": True, "project_root": "absent"},
        ),
        (["bootstrap", "--upgrade"], {"update": True}),
        (["bootstrap", "--with-qa-skills", "--force"], {"with_qa_skills": True, "force": True}),
        (["bootstrap", "--without-qa-skills"], {"without_qa_skills": True}),
        (["bootstrap"], {"egress": None}),
        (["bootstrap", "--egress", "unproxied"], {"egress": "unproxied"}),
        (["bootstrap", "--check-only", "--egress", "proxy"], {"egress": "proxy"}),
        pytest.param(
            ["bootstrap"], {"source_checkout": None}, id="bootstrap-source-checkout-default"
        ),
        pytest.param(
            ["bootstrap", "--source-checkout", "candidate-src"],
            {"source_checkout": Path("candidate-src")},
            id="bootstrap-source-checkout-path",
        ),
    ],
)
def test_parser_reads_command_flags(argv, expected, monkeypatch):
    args = vars(_parse_argv(monkeypatch, *argv))
    assert {key: args.get(key, "absent") for key in expected} == expected


def test_bare_booley_in_the_sandbox_prints_help(monkeypatch, capsys):
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    with pytest.raises(SystemExit) as raised:
        _parse_argv(monkeypatch)
    assert raised.value.code == 0
    out = capsys.readouterr().out
    assert "usage: booley" in out
    assert "Getting started" not in out


def test_session_enter_help_names_the_booley_ui_terminal(monkeypatch, capsys):
    with pytest.raises(SystemExit):
        _parse_argv(monkeypatch, "session", "-h")
    assert "in Booley UI, use a thread's terminal" in " ".join(capsys.readouterr().out.split())


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (
            ["doctor", "--concise", "--verbose"],
            "--verbose/-v: not allowed with argument --concise",
        ),
        (["doctor", "--skip-agent-checks"], "--skip-agent-checks requires --deep"),
        (["doctor", "--agent-checks", "--deep"], "--agent-checks is not allowed with --deep"),
        (["init", "--sim-tool", "verilator"], "unrecognized arguments: --sim-tool verilator"),
        (["init", "--lint-tool", "verilator"], "unrecognized arguments: --lint-tool verilator"),
        pytest.param(
            ["init", "--repin-booley-dir"],
            "unrecognized arguments: --repin-booley-dir",
            id="repin-booley-dir",
        ),
        pytest.param(
            ["init", "--provider", "codex"],
            "unrecognized arguments: --provider codex",
            id="removed-provider",
        ),
        (["init", "--auth", "auto"], "choose subscription or api-key"),
        (["init", "--auth", "visitor"], "choose subscription or api-key"),
        (["bootstrap", "--check-only", "--force"], "not allowed with argument"),
        (["bootstrap", "--with-qa-skills", "--without-qa-skills"], "not allowed with argument"),
        (["bootstrap", "--egress", "open"], "invalid choice"),
        pytest.param(
            ["bootstrap", "--source-checkout", ""],
            "source-checkout path must not be empty",
            id="bootstrap-source-checkout-empty",
        ),
        *(
            ([removed], "invalid choice")
            for removed in ["mcp-tool", "link-guidance", "tool", "chat"]
        ),
        pytest.param(["feedback"], "invalid choice", id="removed-feedback"),
        pytest.param(["setup"], "invalid choice", id="removed-setup"),
        pytest.param(["setup", "scan"], "invalid choice", id="removed-setup-scan"),
        pytest.param(
            ["init", "--scaffold", "demo", "--stealth"],
            "unrecognized arguments: --stealth",
            id="removed-stealth",
        ),
    ],
)
def test_usage_errors_exit_two_naming_the_problem(argv, message, monkeypatch, capsys):
    with pytest.raises(SystemExit) as raised:
        _parse_argv(monkeypatch, *argv)
    assert raised.value.code == 2
    assert message in capsys.readouterr().err


def test_auth_cli_and_hidden_app_alias_parse_identically(monkeypatch, capsys):
    by_cli = _parse_argv(monkeypatch, "auth", "--cli", "codex", "--status")
    by_app = _parse_argv(monkeypatch, "auth", "--app", "codex", "--status")

    assert vars(by_cli) == vars(by_app)
    assert by_cli.app == "codex"
    with pytest.raises(SystemExit):
        _parse_argv(monkeypatch, "auth", "--help")
    auth_help = capsys.readouterr().out
    assert "--cli" in auth_help
    assert "--app" not in auth_help
    words = " ".join(auth_help.split())
    assert (
        "status reports this CLI only, else every Agent CLI the Sandbox offers, Claude first"
        in words
    )


# ===========================================================================
# Dispatch before Project discovery
# ===========================================================================


@pytest.fixture
def host_main(tmp_path, monkeypatch):
    """Run `booley <argv>` through main() on the host, from a fresh Project checkout."""
    (tmp_path / ".git").mkdir()
    (tmp_path / ".booley" / "config").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("RTL_PROJECT_ROOT", raising=False)
    place(monkeypatch, RuntimeLocation.HOST)
    monkeypatch.setattr(tlr.runtime_context, "ensure_proxy_env", lambda: False)
    monkeypatch.setattr(host_install, "host_install_error", lambda _source: None)

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["booley", *argv])
        return tlr.main()

    return run


def _no_project_discovery():
    raise AssertionError("Project discovery must not run")


def test_source_checkout_refuses_project_commands(host_main, tmp_path, capsys):
    shutil.rmtree(tmp_path / ".booley")
    (tmp_path / "pyproject.toml").write_text("[tool.booley]\nsource_checkout = true\n")

    assert host_main("doctor") == 2
    assert "cannot be initialized or used as a Project" in capsys.readouterr().err


def test_bootstrap_dispatch_precedes_project_discovery(host_main, monkeypatch):
    monkeypatch.setattr(bootstrap_cli, "run_bootstrap", lambda _args: 17)
    monkeypatch.setattr(project_context, "find_project_root", _no_project_discovery)
    assert host_main("bootstrap", "--check-only") == 17


def test_projects_dispatch_precedes_active_project_discovery(host_main, monkeypatch):
    from booley.harness import projects_view
    from booley.projects import cli as project_inventory_cli
    from booley.runtime.session import keeper_operations

    seen = {}
    monkeypatch.setattr(project_inventory_cli, "run", lambda _args, **kw: seen.update(kw) or 19)
    monkeypatch.setattr(project_context, "find_project_root", _no_project_discovery)

    assert host_main("projects", "--json") == 19
    assert seen == {
        "keeper_operations": keeper_operations,
        "leftovers_view": projects_view.render_leftovers,
    }


def test_noncanonical_host_installation_stops_before_dispatch(host_main, monkeypatch, capsys):
    from booley.projects import cli as project_inventory_cli
    from booley.runtime import paths

    sources = []
    monkeypatch.setattr(paths, "skills_dir", lambda: Path("/installed/skills"))
    monkeypatch.setattr(
        host_install,
        "host_install_error",
        lambda source: sources.append(source) or "not the canonical host installation",
    )
    monkeypatch.setattr(project_inventory_cli, "run", lambda *_a, **_kw: pytest.fail("dispatched"))

    assert host_main("projects", "--json") == 2
    assert sources == [Path("/installed/skills")]
    assert "not the canonical" in capsys.readouterr().err


def _fail_bootstrap(monkeypatch, failure):
    monkeypatch.setattr(bootstrap_cli, "run_bootstrap", MagicMock(side_effect=failure))


def _fail_init(monkeypatch, failure):
    from booley.harness import init_cmd

    monkeypatch.setattr(init_cmd, "run_init", MagicMock(side_effect=failure))


def _fail_auth(monkeypatch, failure):
    from booley.harness import auth_cmd

    # Kept private: the public run_auth probes Docker first and mints through a live Agent CLI.
    monkeypatch.setattr(auth_cmd, "_preflight", lambda *_args: True)
    monkeypatch.setattr(auth_cmd, "_acquire", MagicMock(side_effect=failure))


def _fail_eda(monkeypatch, failure):
    # Importing the coordinator first keeps modules that bind the lock by
    # name (session_refresh) from capturing the patched callable.
    from booley.harness import eda_grants

    monkeypatch.setattr(
        eda_grants.lifecycle_lock, "host_lifecycle_lock", MagicMock(side_effect=failure)
    )


@pytest.mark.parametrize(
    ("argv", "fail"),
    [
        (["bootstrap"], _fail_bootstrap),
        (["init"], _fail_init),
        (["auth", "--cli", "codex"], _fail_auth),
        (["eda", "grant", "revoke", "/project", "--kind", "vivado"], _fail_eda),
    ],
    ids=["bootstrap", "init", "auth", "eda"],
)
def test_lifecycle_timeout_reaches_main_once_without_traceback(
    argv, fail, host_main, monkeypatch, capsys
):
    failure = LifecycleLockError("host Docker lifecycle timed out after waiting 120s")
    fail(monkeypatch, failure)

    assert host_main(*argv) == 2
    captured = capsys.readouterr()
    assert captured.err == f"ERROR: {failure}\n"
    assert str(failure) not in captured.out  # `auth` prints its own heading first


# ===========================================================================
# Session health and upgrade reports at `booley session up`
# ===========================================================================


_JOB_WARNINGS = (
    "warning: Standalone Job flow sim (run_id r1, Target sim_fifo, Test tx_basic, "
    "worktree /workspace/wt) has run for 1h 02m and stops with the Sandbox\n",
    "warning: Standalone Job flow sim (run_id r2, Target sim_fifo, worktree /workspace/wt) "
    "has run for 1h 02m and stops with the Sandbox\n",
)


def _serve_concurrent_standalone_jobs(fake, monkeypatch):
    """The Sandbox probe reports two concurrent Jobs that started 1h 02m ago."""
    base = ["booley", "flow", "sim", "--target", "sim_fifo"]
    specs = [("r1", [*base, "--test", "tx_basic"]), ("r2", base)]
    running = [
        job_records.JobRecord(
            rid, "sim", "2027-01-15T06:58:00Z", 60, argv, work_dir="/workspace/wt"
        ).to_dict()
        for rid, argv in specs
    ]
    stdout = json.dumps({"running": running, "unreadable": []})
    fake.answer("exec", "TERM=dumb", "python3", stdout=stdout)
    monkeypatch.setattr(
        sandbox_stop_warning, "wall_clock", lambda: 1_800_000_000.0
    )  # boundary: clock


@pytest.fixture
def stub_session(tmp_path, monkeypatch):
    """`session up` against a stub Sandbox; records upgrade observation and Sandbox start."""
    from booley.harness import doctor_deep, upgrade_review
    from booley.runtime.session import session_runtime

    (tmp_path / ".booley").mkdir()
    events = []
    current = SimpleNamespace(condition=upgrade_review.ReviewCondition.CURRENT)
    monkeypatch.setattr(
        upgrade_review, "observe", lambda _dir: events.append("observe") or current
    )

    def ensure(*_a, **kw):
        events.append("up")
        if kw["rebuild"]:
            kw["before_stop"](SimpleNamespace(container_id="c1"))
        return session_runtime.EnsureResult("s", True)

    monkeypatch.setattr(session_runtime, "ensure", ensure)
    monkeypatch.setattr(
        doctor_deep, "observe_deep_status", lambda *_a, **_kw: MagicMock(render=lambda: "deep")
    )
    monkeypatch.setattr(
        health, "consume_changed_snapshot", lambda *_a, **_kw: pytest.fail("summary consumed")
    )
    # Kept private: main() would resolve the host Session context through Docker first.
    return SimpleNamespace(
        events=events,
        up=lambda rebuild=False: session_cmd._session_up(Namespace(rebuild=rebuild), tmp_path),
    )


@pytest.mark.parametrize("rebuild", [False, True])
def test_session_up_observes_upgrade_before_runtime_start(
    rebuild, stub_session, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(health, "due_reason", lambda _root: None)
    monkeypatch.setattr(health, "consume_changed_snapshot", lambda *_a, **_kw: None)
    fake = install_fake_docker(tmp_path / "docker-bin", monkeypatch, {})
    _serve_concurrent_standalone_jobs(fake, monkeypatch)

    assert stub_session.up(rebuild) == 0
    assert stub_session.events == ["observe", "up"]
    assert capsys.readouterr().err == ("".join(_JOB_WARNINGS) if rebuild else "")


@pytest.mark.parametrize(
    "due_reasons",
    [("Doctor inputs changed", None), (None, "Doctor inputs changed")],
    ids=["due-at-startup", "due-after-startup"],
)
def test_due_doctor_is_announced_instead_of_persisted_findings(
    due_reasons, stub_session, monkeypatch, capsys
):
    reasons = iter(due_reasons)
    monkeypatch.setattr(health, "due_reason", lambda _root: next(reasons))

    assert stub_session.up() == 0
    assert (
        "Automatic Doctor is running in the Sandbox (Doctor inputs changed); "
        "persisted findings from before startup will not be reported as current."
    ) in capsys.readouterr().err


def _health_project_views(tmp_path: Path, *, force_copy: bool) -> tuple[Path, Path, Path]:
    host = tmp_path / "host-project"
    directory = host / ".booley"
    (directory / "config").mkdir(parents=True, exist_ok=True)
    (directory / "config" / "booley.toml").write_text("[project]\nname = 'unit'\n")
    (host / "design.core").write_text("authored core")
    sandbox = tmp_path / "work"
    try:
        if force_copy:
            raise PermissionError("exercise hosts without symlink privileges")
        sandbox.symlink_to(host, target_is_directory=True)
    except OSError:
        shutil.copytree(host, sandbox)
    return host, sandbox, directory


def _healthy_session_probe(calls):
    from booley.audit.diagnostic_results import DiagnosticFinding, Severity
    from booley.harness import doctor

    calls.append("probe")
    print("healthy probe")
    return doctor.DoctorRunResult(
        counts={"pass": 1, "fail": 0, "warn": 0, "waived": 0, "note": 0, "skip": 0},
        findings=(DiagnosticFinding(Severity.PASS, "healthy"),),
        exit_code=0,
    )


def _fix_session_health_clock(monkeypatch):
    import booley

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 16, 12, tzinfo=UTC)

    monkeypatch.setattr(booley, "__version__", "1.2.3")
    monkeypatch.setattr(health, "datetime", FixedClock)
    monkeypatch.setattr(health, "utc_now_rfc3339", lambda: "2026-10-16T12:00:00Z")


@pytest.fixture
def mounted_health_project(tmp_path, monkeypatch, request):
    from booley.harness import auto_doctor, doctor, doctor_deep
    from booley.runtime.session import session_runtime

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    host, sandbox, directory = _health_project_views(
        tmp_path, force_copy=getattr(request, "param", False)
    )
    _fix_session_health_clock(monkeypatch)
    calls, starts = [], []

    def run(trigger):
        if not sandbox.is_symlink():
            shutil.copytree(
                directory,
                sandbox / ".booley",
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("doctor"),
            )
        result = auto_doctor.run_if_due(sandbox, trigger=trigger)
        if result is not None and not sandbox.is_symlink():
            for path_fn in (health.report_path, health.transcript_path):
                target = path_fn(directory)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path_fn(sandbox / ".booley"), target)
        return result

    def ensure(*_args, **_kwargs):
        started = not starts
        starts.append(started)
        if started:
            assert run("session-start") is not None
        return session_runtime.EnsureResult("session", started)

    monkeypatch.setattr(
        doctor, "run_doctor_result", lambda *_a, **_kw: _healthy_session_probe(calls)
    )
    monkeypatch.setattr(
        doctor_deep, "observe_deep_status", lambda *_a, **_kw: MagicMock(render=lambda: "deep")
    )
    monkeypatch.setattr(session_runtime, "ensure", ensure)
    yield host, sandbox, directory, calls, starts, run


@pytest.mark.parametrize(
    "mounted_health_project", [False, True], ids=["symlinked", "copied"], indirect=True
)
def test_session_up_does_not_repeat_doctor_for_unchanged_mount_view(
    mounted_health_project, capsys
):
    host, sandbox, directory, calls, starts, run = mounted_health_project

    def session_up():
        # Kept private: main() would resolve the host Session context through Docker first.
        return session_cmd._session_up(Namespace(), host)

    assert session_up() == 0
    capsys.readouterr()
    upgrade_before = (directory / "common" / "runtime" / "upgrade_review.json").read_bytes()
    paths = (health.report_path(directory), health.transcript_path(directory))
    before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths]
    assert session_up() == 0
    assert "Doctor inputs changed" not in capsys.readouterr().err, (
        "unchanged second session up must not report input drift"
    )
    assert calls == ["probe"]
    assert starts == [True, False]
    assert [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths] == before
    assert (
        directory / "common" / "runtime" / "upgrade_review.json"
    ).read_bytes() == upgrade_before
    assert run("adapter-current") is None
    assert calls == ["probe"]
    for view in (host, sandbox):
        (view / ".booley" / "config" / "booley.toml").write_text("[project]\nname = 'edited'\n")
    assert "booley.toml" in health.due_reason(host)
    assert "booley.toml" in health.due_reason(sandbox)
    assert session_up() == 0
    assert "booley.toml" in capsys.readouterr().err
    assert run("config-change") is not None
    assert calls == ["probe", "probe"]
    assert health.due_reason(host) is None


# ===========================================================================
# `booley --version` build identity
# ===========================================================================


def _version_line(monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "20")
    with pytest.raises(SystemExit) as exc:
        _parse_argv(monkeypatch, "--version")
    assert exc.value.code == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1, "the version line is never wrapped to the terminal width"
    return lines[0]


def _attribute(monkeypatch, origin, **fields):
    attribution = VersionAttribution(version="4.5.6", origin=origin, **fields)
    monkeypatch.setattr(booley, "version_attribution", attribution)


def _stamp(monkeypatch, **values):
    """Install the generated build-stamp module with *values*.

    Kept private: build.sh generates `booley._build_commit` only inside a wheel build.
    """
    stamp = types.ModuleType("booley._build_commit")
    stamp.__dict__.update(values)
    monkeypatch.setattr(booley, "_build_commit", stamp, raising=False)
    monkeypatch.setitem(sys.modules, "booley._build_commit", stamp)


def test_absent_stamp_module_yields_none(monkeypatch, capsys):
    # build.sh and build_stamp name this test: a build must not leave the stamp in the
    # checkout, where a wheel-attributed import would read it.
    assert not hasattr(booley, "_build_commit")
    _attribute(monkeypatch, VersionOrigin.DISTRIBUTION, distribution_name="booley-rtl")
    assert _version_line(monkeypatch, capsys) == f"booley {__version__}"


class TestVersionCommitDate:
    """`booley --version` shows the commit and its UTC commit date when known (#2235)."""

    @pytest.mark.parametrize(
        ("metadata", "suffix"),
        [
            (("abc1234", "2026-10-26T10:00:00Z"), " (abc1234, 2026-10-26)"),
            # 23:30 at UTC-7 is already the next day in UTC.
            (("abc1234", "2026-10-26T23:30:00-07:00"), " (abc1234, 2026-10-27)"),
            (("abc1234", ""), " (abc1234)"),
            (("", "2026-10-26T10:00:00Z"), ""),
        ],
    )
    def test_source_version_shows_only_the_live_commit(
        self, metadata, suffix, monkeypatch, capsys
    ):
        """A checkout never borrows a baked stamp, even when its own Git cannot answer (#177)."""
        _attribute(monkeypatch, VersionOrigin.SOURCE, source_root=Path("/unused"))
        monkeypatch.setattr(VersionAttribution, "source_git_metadata", lambda _self: metadata)
        _stamp(monkeypatch, COMMIT="stale00", COMMIT_TIME="2026-01-01T00:00:00Z")
        assert _version_line(monkeypatch, capsys) == f"booley {__version__}{suffix}"

    @pytest.mark.parametrize(
        ("stamp", "suffix"),
        [
            ({"COMMIT": "cafe123"}, " (cafe123)"),
            ({"COMMIT": "cafe123", "COMMIT_TIME": ""}, " (cafe123)"),
            (
                {"COMMIT": "abcd123+dirty", "COMMIT_TIME": "2026-10-26T12:00:00Z"},
                " (abcd123+dirty, 2026-10-26)",
            ),
            ({"COMMIT": ""}, ""),
        ],
    )
    def test_wheel_version_shows_the_baked_commit_without_git(
        self, stamp, suffix, monkeypatch, capsys
    ):
        _attribute(monkeypatch, VersionOrigin.DISTRIBUTION, distribution_name="booley-rtl")
        monkeypatch.setattr(
            VersionAttribution,
            "source_git_metadata",
            lambda _self: pytest.fail("wheel attribution must not inspect Git"),
        )
        _stamp(monkeypatch, **stamp)
        assert _version_line(monkeypatch, capsys) == f"booley {__version__}{suffix}"

    def test_fallback_version_prints_bare_version(self, monkeypatch, capsys):
        _attribute(monkeypatch, VersionOrigin.FALLBACK)
        _stamp(monkeypatch, COMMIT="stale00")
        assert _version_line(monkeypatch, capsys) == f"booley {__version__}"

    def test_dirty_checkout_shows_dirty_commit_and_date(self, tmp_path, monkeypatch, capsys):
        repo = tmp_path / "checkout"
        repo.mkdir()

        def git(*args, **env):
            return run_bounded_child(
                ["git", "-C", str(repo), *args],
                check=True,
                # Ignore the developer's global git config (signing, hooks).
                env={
                    **os.environ,
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_NOSYSTEM": "1",
                    **env,
                },
            ).stdout.strip()

        git("init")
        git("config", "user.email", "t@example.com")
        git("config", "user.name", "T")
        (repo / "file.txt").write_text("one\n", encoding="utf-8")
        git("add", ".")
        # Distinct author and committer days prove the committer date is shown.
        git(
            "commit",
            "-m",
            "init",
            GIT_COMMITTER_DATE="2026-10-26T12:00:00+00:00",
            GIT_AUTHOR_DATE="2026-09-01T12:00:00+00:00",
        )
        short = git("rev-parse", "--short", "HEAD")
        _attribute(monkeypatch, VersionOrigin.SOURCE, source_root=repo)
        assert _version_line(monkeypatch, capsys) == f"booley {__version__} ({short}, 2026-10-26)"
        (repo / "file.txt").write_text("two\n", encoding="utf-8")

        assert (
            _version_line(monkeypatch, capsys)
            == f"booley {__version__} ({short}+dirty, 2026-10-26)"
        )


# ===========================================================================
# Venue rules: where `booley init` runs, and the top-level help
# ===========================================================================


@pytest.mark.parametrize(
    ("location", "container_host", "message"),
    [
        (RuntimeLocation.HAND_WRITTEN_SANDBOX, False, "`booley init --seed` is host-side setup"),
        (RuntimeLocation.ISSUED_SANDBOX, False, "cannot run inside a Booley-issued Sandbox"),
        # BOOLEY_CONTAINER=0 makes a container the host (#5584), unless it is an issued Sandbox.
        (RuntimeLocation.HOST, True, "[project].dir"),
        (RuntimeLocation.ISSUED_SANDBOX, True, "cannot run inside a Booley-issued Sandbox"),
    ],
    ids=["hand-written", "issued", "container-host", "container-host-in-issued"],
)
def test_init_seed_follows_the_venue(
    tmp_path, monkeypatch, capsys, location, container_host, message
):
    from booley.harness import init_cmd

    # An unsupported [project].dir layout: host init refuses it with the [project].dir error.
    (tmp_path / "booley.toml").write_bytes(b'[project]\ndir = "state"\n')
    if container_host:
        place(monkeypatch, RuntimeLocation.HOST, container_host=True)
        point_mounts(monkeypatch, location)
    else:
        place(monkeypatch, location)
    assert init_cmd.run_init(Namespace(seed=True), tmp_path) == 2
    output = capsys.readouterr()
    assert message in output.out + output.err


def test_top_level_help_drops_per_command_location_tags(monkeypatch, capsys):
    """The group header carries the location; command rows carry none."""
    with pytest.raises(SystemExit):
        _parse_argv(monkeypatch, "--help")
    help_text = capsys.readouterr().out
    assert not re.search(r"\[(Sandbox|either|host|mixed)\]", help_text)
    assert "Locations:" not in help_text
    assert "VS Code" not in help_text
    probe = argparse.ArgumentParser().add_subparsers()
    tlr._add_session_subparser(probe)
    assert "VS Code" not in (probe._choices_actions[0].help or "")


# ===========================================================================
# `booley shell` -- host-only fresh-sandbox shell
# ===========================================================================


def test_shell_parser_accepts_net_and_command(monkeypatch):
    args = _parse_argv(monkeypatch, "shell", "--net", "--", "verilator", "-V")
    assert (args.command, args.net) == ("shell", True)
    # REMAINDER keeps the leading `--`; the handler strips it.
    assert args.shell_cmd == ["--", "verilator", "-V"]


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    """Hide the developer's own credentials and Agent CLI config; return the empty HOME."""
    from booley.runtime import auth_token

    for key in (*auth_token.CREDENTIAL_ENV_KEYS, "CODEX_HOME"):
        monkeypatch.delenv(key, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return home


_MEMINFO = "MemTotal: 16777216 kB\nSwapTotal: 2097152 kB"


@pytest.mark.parametrize(
    ("config", "meminfo", "rc", "message", "memory"),
    [
        # A declared [sandbox].memory reaches the shell: it once hardcoded 4g, and C910's
        # sv2v pass over 485 files was OOM-killed (rc=137) with no way to widen it.
        ('[sandbox]\nmemory = "8g"\nswap = "0"\n', (0, _MEMINFO), 0, None, ["8g", "8g"]),
        # Regression: an invalid [agent] provider crashed `booley shell` with a traceback.
        ('[agent]\nprovider = "nope"\n', (0, _MEMINFO), 0, "could not load project config", None),
        ("", (1, "probe failed"), 2, "probe failed", None),
        ('[sandbox]\nmemory = "8 gigs"\n', (0, _MEMINFO), 2, "unparseable", None),
        ("[sandbox]\nmemory = 8\n", (0, _MEMINFO), 2, "is not a string", None),
        ('[sandbox]\nmemory = "8g"\nswap = 0\n', (0, _MEMINFO), 2, "is not a string", None),
    ],
    ids=[
        "memory-knob",
        "broken-config",
        "swap-unreadable",
        "bad-memory",
        "non-string-memory",
        "non-string-swap",
    ],
)
def test_shell_runs_one_sandbox_container(
    host_main, isolated_home, tmp_path, monkeypatch, capsys, config, meminfo, rc, message, memory
):
    (tmp_path / ".booley" / "config" / "booley.toml").write_text(config)
    docker = install_fake_docker(
        tmp_path / "docker", monkeypatch, {"--entrypoint=cat /proc/meminfo": meminfo}
    )

    assert host_main("shell", "--", "true") == rc
    err = capsys.readouterr().err
    assert message is None or message in err
    runs = [call for call in docker.calls if call[0] == "run" and call[-1] == "true"]
    assert len(runs) == (rc == 0)
    if memory:
        flags = runs[0]
        assert [
            flags[flags.index("--memory") + 1],
            flags[flags.index("--memory-swap") + 1],
        ] == memory


def test_shell_refuses_inside_the_sandbox(host_main, monkeypatch, capsys):
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    assert host_main("shell") == 2
    assert "cannot run inside the Booley container" in capsys.readouterr().err


# ===========================================================================
# `booley flow <name> [args...]` -- direct Booley Flow invocation
# ===========================================================================

_LONG_LEAD = "Lead sentence " + "that keeps going " * 12 + "to the very end"


@pytest.fixture
def flow_main(host_main, tmp_path, monkeypatch):
    """`booley <argv>` in an issued Sandbox whose Project defines the Flow `fakeflow`.

    `fakeflow` writes the argv it was handed to `argv.json` and exits with `FAKEFLOW_RC`.
    """
    tools = tmp_path / ".booley" / "config" / "mcp_tools"
    tools.mkdir()
    (tools / "fakeflow.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "from booley.flows.base import BooleyFlow\n\n"
        "class FakeFlow(BooleyFlow):\n"
        '    name = "fakeflow"\n'
        # The newline inside the lead sentence must be listed as a single space.
        f'    description = "{_LONG_LEAD.replace(" ", chr(92) + "n  ", 1)}. '
        'Second sentence that must not be shown."\n\n'
        "    def _add_args(self, parser):\n"
        "        pass\n\n"
        "    def main(self, argv=None):\n"
        '        Path(__file__).with_name("argv.json").write_text(json.dumps(argv))\n'
        '        return int(os.environ.get("FAKEFLOW_RC", "0"))\n'
    )
    # The registry reads `name`, so the import finds no class: an unloadable endpoint.
    (tools / "unloadable.py").write_text(
        "BooleyFlow = object\n\n"
        'class Unloadable(BooleyFlow):\n    name = "unloadable"\n    description = "x"\n'
    )
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    return SimpleNamespace(
        run=host_main, argv=lambda: json.loads((tools / "argv.json").read_text())
    )


@pytest.mark.parametrize(
    ("argv", "rc"),
    [(["--target", "sim"], 0), (["--", "--target", "sim"], 1), (["--target", "sim"], 2)],
    ids=["argv", "leading-double-dash", "findings-exit"],
)
def test_flow_runs_the_named_flow_with_its_argv(flow_main, monkeypatch, argv, rc):
    """lint exit 2 means "findings", not "crash" -- the exit code passes through verbatim."""
    monkeypatch.setenv("FAKEFLOW_RC", str(rc))
    assert flow_main.run("flow", "fakeflow", *argv) == rc
    assert flow_main.argv() == ["--target", "sim"]


@pytest.mark.parametrize("kind", ["flow", "specialist"])
def test_bare_command_lists_endpoints_on_stdout(flow_main, capsys, kind):
    """Bare `booley flow` is a listing, exit 0 (#856); piped text is whole (#2433)."""
    assert flow_main.run(kind) == 0
    streams = capsys.readouterr()
    lines = streams.out.splitlines()
    assert lines[0] == ("Available Flows" if kind == "flow" else "Available Specialists")
    assert lines[1].split() == ["Name", "Description"]
    assert streams.err == ""
    names = [line.split()[0] for line in lines[3:] if line.strip()]
    assert names == sorted(names)
    if kind == "flow":
        row = next(line.strip() for line in lines if line.strip().startswith("fakeflow"))
        assert row.split(None, 1)[1] == _LONG_LEAD
        assert "…" not in streams.out


@pytest.mark.parametrize("name", ["nosuchtool", ""])
def test_unknown_flow_name_lists_available_flows(flow_main, capsys, name):
    assert flow_main.run("flow", name) == 2
    streams = capsys.readouterr()
    assert streams.out == ""
    assert streams.err.startswith(
        f"ERROR: {name!r} is not a flow for booley flow.\n\nAvailable Flows\n"
    )
    assert "fakeflow" in streams.err
    assert "\x1b[" not in streams.err  # colour follows stdout; the stderr listing is plain


@pytest.mark.parametrize("name", ["asic_synthesize", "fpga_impl", "simulate"])
def test_retired_flow_name_is_an_unknown_flow(flow_main, capsys, name):
    assert flow_main.run("flow", name, "--help") == 2
    err = capsys.readouterr().err
    assert err.startswith(f"ERROR: '{name}' is not a flow for booley flow.\n\nAvailable Flows\n")


def test_unloadable_flow_errors_without_running(flow_main, capsys):
    assert flow_main.run("flow", "unloadable") == 2
    assert "could not load endpoint 'unloadable'" in capsys.readouterr().err


def test_cli_refuses_disabled_custom_flow_and_runs_when_reenabled(
    host_main, tmp_path, monkeypatch, capsys
):
    tools = tmp_path / ".booley" / "config" / "mcp_tools"
    tools.mkdir(parents=True, exist_ok=True)
    marker = tools / "ran.txt"
    (tools / "custom_check.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        "from booley.flows.base import BooleyFlow\n"
        "from booley.runtime.endpoint_execution import EndpointOutcome\n\n"
        "class CustomCheck(BooleyFlow):\n"
        '    name = "custom_check"\n    description = "Custom check"\n    target_required = False\n'
        "    def _add_args(self, parser): pass\n"
        "    def _build_command(self):\n"
        '        return [sys.executable, "-c", f"from pathlib import Path; '
        "Path({str(Path(__file__).with_name('ran.txt'))!r}).write_text('ran', encoding='utf-8')\"]\n"
        "    def _interpret_result(self, result): return EndpointOutcome(exit_code=result.returncode)\n",
        encoding="utf-8",
        newline="\n",
    )
    config = tmp_path / ".booley" / "config" / "booley.toml"
    config.write_text("[flows.custom_check]\nenabled = false\n", encoding="utf-8", newline="\n")
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)

    assert host_main("flow", "custom_check") == 2
    assert (
        capsys.readouterr().err.strip()
        == "custom_check is disabled ([flows.custom_check].enabled = false)."
    )
    assert not marker.exists()

    config.write_text("[flows.custom_check]\nenabled = true\n", encoding="utf-8", newline="\n")
    assert host_main("flow", "custom_check") == 0
    assert marker.read_text(encoding="utf-8") == "ran"


def test_cli_refuses_disabled_override_custom_flow_and_runs_when_reenabled(
    flow_main, tmp_path, capsys
):
    config = tmp_path / ".booley" / "config" / "booley.toml"
    config.write_text("[flows.fakeflow]\nenabled = false\n", encoding="utf-8", newline="\n")

    for extra in ((), ("--host", "prod"), ("-vh",), ("--", "--help")):
        assert flow_main.run("flow", "fakeflow", *extra) == 2
        assert (
            capsys.readouterr().err.strip()
            == "fakeflow is disabled ([flows.fakeflow].enabled = false)."
        )
    assert not (tmp_path / ".booley" / "config" / "mcp_tools" / "argv.json").exists()

    config.write_text('[flows.fakeflow]\nenabled = "false"\n', encoding="utf-8", newline="\n")
    assert flow_main.run("flow", "fakeflow") == 2
    assert "enabled" in capsys.readouterr().err

    config.write_text("[flows.fakeflow]\nenabled = true\n", encoding="utf-8", newline="\n")
    assert flow_main.run("flow", "fakeflow") == 0
    assert flow_main.argv() == []


# ===========================================================================
# find_project_root()
# ===========================================================================


@pytest.mark.parametrize("start", ["a/b", ".booley/scripts"], ids=["subdirectory", "booley-dir"])
def test_find_project_root_is_the_enclosing_checkout(tmp_path, monkeypatch, start):
    """A `.booley` with its own `.git` is never the Project Root."""
    for checkout in (tmp_path, tmp_path / ".booley"):
        (checkout / ".git").mkdir(parents=True)
        (checkout / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (tmp_path / start).mkdir(parents=True)
    monkeypatch.chdir(tmp_path / start)
    assert project_context.find_project_root() == tmp_path


# ===========================================================================
# `booley session` dispatch
# ===========================================================================


@pytest.fixture
def session_main(host_main, tmp_path, monkeypatch):
    """`booley session <argv>` through main() on the host; returns the shared Docker CLI fake."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    docker = install_fake_docker(tmp_path / "docker-bin", monkeypatch, {}, images={})
    return SimpleNamespace(run=lambda *argv: host_main("session", *argv), docker=docker)


@pytest.mark.parametrize(
    ("command", "failure"),
    [
        ("up", SessionError("Sandbox start refused: host is at sandbox.max_sessions=1")),
        ("up", RuntimeError("image refresh failed")),
    ],
    ids=["at-cap-up", "plain-runtime-error"],
)
def test_session_start_failure_is_one_error_line(
    session_main, monkeypatch, capsys, command, failure
):
    """At the cap (#728) or on a runtime failure (#785): exit 2, one line, no `Sandbox ready`."""
    from booley.runtime.session import session_runtime

    def fail(*_args, **_kwargs):
        raise failure

    # The Session runtime starts the Sandbox through Docker; the failure is its answer.
    monkeypatch.setattr(session_runtime, "ensure" if command == "up" else command, fail)
    assert session_main.run(command) == 2
    captured = capsys.readouterr()
    assert f"ERROR: {failure}\n" in captured.err
    assert captured.err.count("ERROR") == 1
    assert "Sandbox ready" not in captured.out


def test_session_leaves_lifecycle_timeout_to_the_main_boundary(session_main, monkeypatch):
    """#785: `session` re-raises lock contention instead of its RuntimeError handling."""
    from booley.runtime.session import session_runtime

    def contend(*_args, **_kwargs):
        raise LifecycleLockError("host Docker lifecycle timed out")

    # Docker-backed Sandbox start; its answer is the contention.
    monkeypatch.setattr(session_runtime, "ensure", contend)
    # Private: main() renders this error exactly as the handler's RuntimeError branch
    # would, so only the handler itself shows that it leaves the error to main().
    with pytest.raises(LifecycleLockError, match="lifecycle timed out"):
        tlr._cmd_session(_parse_argv(monkeypatch, "session", "up"), Path.cwd())


@pytest.mark.parametrize("option", ["--project-root", "-p"])
def test_removed_project_root_alias_is_a_usage_error(session_main, tmp_path, capsys, option):
    with pytest.raises(SystemExit) as error:
        session_main.run("down", option, str(tmp_path))
    assert error.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err


def test_session_refresh_capacity_refusal_precedes_spec_and_sandbox_change(
    session_main, tmp_path, monkeypatch, capsys
):
    from booley.harness import session_refresh as harness_refresh
    from booley.runtime.images import DockerCapacityError

    spec = tmp_path / ".devcontainer/devcontainer.json"
    spec.parent.mkdir()
    spec.write_text('{"image":"sha256:running"}\n')
    before = spec.read_bytes()
    reconciles = []

    def refuse(scope, *_args, **_kwargs):
        reconciles.append(scope.project_root)
        raise DockerCapacityError("Project overlay needs 10 GiB; only 1 GiB available")

    # Host image state needs Docker images: the running image is unknown, and the
    # reconcile answers with the capacity refusal under test.
    from booley.harness import init_cmd

    monkeypatch.setattr(init_cmd, "inspect_refreshable_runtime_image", lambda *_a, **_k: None)
    monkeypatch.setattr(harness_refresh.image_lifecycle, "reconcile_planned", refuse)
    assert session_main.run("refresh") == 2
    captured = capsys.readouterr()
    assert captured.err.endswith(
        "ERROR: image-capacity: Project overlay needs 10 GiB; only 1 GiB available\n"
    )
    assert "Refreshed Sandbox" not in captured.out
    assert reconciles == [tmp_path.resolve()]
    assert spec.read_bytes() == before
    changes = {"run", "rm", "stop", "start", "create", "rename"}
    assert not [call for call in session_main.docker.calls if changes & set(call[0:1])]


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ("kept", "kept: already current"),
        ("replaced", "replaced old → new"),
        ("created", "created new"),
    ],
    ids=["kept", "replaced", "created"],
)
def test_refresh_reports_the_verified_container_outcome(
    session_main, monkeypatch, capsys, outcome, expected
):
    """`session refresh` reports what happened to the container, not a fixed success (#1552)."""
    from booley.harness import session_refresh
    from booley.runtime.session.session_refresh import RefreshImage, RefreshResult

    result = RefreshResult(
        RefreshImage("sha256:image", None, None, False),
        outcome,
        None if outcome == "created" else "old",
        "new",
    )

    def refresh(*_a, **kw):
        if outcome == "replaced":
            kw["before_stop"](SimpleNamespace(container_id="c1"))
        return result

    # The replacement itself runs Docker; test_session_refresh.py covers its outcome messages.
    monkeypatch.setattr(session_refresh, "refresh", refresh)
    _serve_concurrent_standalone_jobs(session_main.docker, monkeypatch)
    assert session_main.run("refresh") == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines()[-1] == expected
    warnings = [line for line in captured.err.splitlines() if "Standalone Job" in line]
    assert warnings == ([w.rstrip("\n") for w in _JOB_WARNINGS] if outcome == "replaced" else [])


# ===========================================================================
# Project binding at dispatch: source checkouts and the selected Project
# ===========================================================================


def _source_checkout(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text("[tool.booley]\nsource_checkout = true\n")
    (root / ".git").mkdir(exist_ok=True)
    return root


@pytest.mark.parametrize("argv", [["eda", "installation", "list"], ["cheat"], ["cheat", "--list"]])
def test_project_independent_commands_run_in_a_source_checkout(
    host_main, tmp_path, monkeypatch, argv
):
    """Independent commands never discover or refuse a Project (#1107)."""
    monkeypatch.chdir(_source_checkout(tmp_path / "source"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    # A discovery that these commands swallow or skip leaves no trace in their output.
    monkeypatch.setattr(project_context, "find_project_root", _no_project_discovery)
    assert host_main(*argv) == 0


@pytest.mark.parametrize(
    "layout", ["project", "source", "uninitialized", "unreadable", "ambiguous"]
)
def test_cheat_renders_committed_cheatsheet_without_runtime_splicing(
    host_main, tmp_path, monkeypatch, capsys, layout
):
    """`cheat --all` renders the committed cheatsheet without importing or splicing project endpoints."""
    checkout = tmp_path / "checkout"
    tools = checkout / ".booley" / "config" / "mcp_tools"
    tools.mkdir(parents=True)
    (checkout / ".git").mkdir()
    # host_main's own checkout must not own `elsewhere`: that directory is in no Project.
    shutil.rmtree(tmp_path / ".git")
    shutil.rmtree(tmp_path / ".booley")
    sentinel = tmp_path / "custom-endpoint-imported"
    (tools / "custom_sentinel.py").write_text(
        "from pathlib import Path\n"
        "from booley.flows.base import BooleyFlow\n"
        f"Path({str(sentinel)!r}).write_text('imported')\n"
        "class CustomSentinelFlow(BooleyFlow):\n"
        "    name = 'custom_sentinel'\n"
        "    description = 'Custom endpoint sentinel'\n"
    )
    (tools / "custom_helper.py").write_text(
        "from booley.specialists.specialist import Specialist\n"
        "class CustomHelper(Specialist):\n"
        "    name = 'custom_helper'\n"
        "    description = 'Custom Specialist'\n"
    )
    if layout == "source":
        _source_checkout(checkout)
    nested = checkout / "nested"
    nested.mkdir()
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(nested if layout in {"project", "source"} else tmp_path / "elsewhere")
    if layout == "ambiguous":
        # A Booley Directory that no checkout owns makes discovery refuse to guess.
        monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / "elsewhere"))
    elif layout == "unreadable":

        def discover():
            raise PermissionError("unreadable Project metadata")

        # No portable on-disk layout makes discovery hit a permission error.
        monkeypatch.setattr(project_context, "find_project_root", discover)
    assert host_main("cheat", "--all") == 0
    output = capsys.readouterr().out
    assert "sim" in output
    assert "reviewer" in output
    for endpoint in ("custom_sentinel", "custom_helper"):
        assert endpoint not in output
    assert not sentinel.exists()


@pytest.mark.parametrize("command", ["doctor", "session", "cleanup"])
@pytest.mark.parametrize("selected_source", [True, False])
def test_selected_source_checkout_is_refused(
    host_main, tmp_path, monkeypatch, command, selected_source
):
    source = _source_checkout(tmp_path / "source")
    project = tmp_path / "project"
    (project / ".booley").mkdir(parents=True)
    selected, cwd = (source, project) if selected_source else (project, source)
    monkeypatch.chdir(cwd)
    if command == "doctor":
        place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)  # `booley doctor` runs only there
    roots = []
    # The handler's argument is the one witness of the selected root; the commands run Docker.
    monkeypatch.setitem(tlr._EARLY_COMMANDS, command, lambda _args, root: roots.append(root) or 0)
    suffix = {"doctor": [], "session": ["down"], "cleanup": ["prepare"]}[command]
    assert host_main("--project", str(selected), command, *suffix) == (2 if selected_source else 0)
    assert roots == ([] if selected_source else [project])


# ===========================================================================
# `booley auth`
# ===========================================================================


@pytest.fixture
def auth_main(host_main, isolated_home, monkeypatch):
    """`booley auth <argv>` on the host, with credentials stored under *tmp_path*."""
    monkeypatch.setattr(sys, "stdin", io.StringIO("sk-ant-oat01-synthetic-cli\n"))
    return lambda *argv: host_main("auth", *argv)


def _checkout(path: Path, config: str | None = None) -> Path:
    (path / ".git").mkdir(parents=True)
    if config is not None:
        (path / ".booley" / "config").mkdir(parents=True, exist_ok=True)
        (path / ".booley" / "config" / "booley.toml").write_text(config)
    return path


@pytest.mark.parametrize(
    ("layout", "argv", "selected"),
    [
        ("source", ["--status"], None),  # #1551: status keeps the source checkout's context
        ("subdirectory", ["--token-stdin"], "project"),  # #1571
        ("nested", ["--token-stdin"], None),  # #1571: a nested checkout is not the ancestor's
    ],
)
def test_auth_selects_only_the_owning_project(
    auth_main, tmp_path, monkeypatch, layout, argv, selected
):
    project = tmp_path / "project"
    if layout == "source":
        cwd = _source_checkout(project)
    else:
        _checkout(project, '[agent]\nprovider="claude"\nauth="subscription"\n')
        cwd = _checkout(project / "nested") if layout == "nested" else project / "src"
    cwd.mkdir(exist_ok=True)
    monkeypatch.chdir(cwd)
    roots = []
    # `auth` prints no root; the handler's argument is the only witness of the selection.
    monkeypatch.setitem(tlr._EARLY_COMMANDS, "auth", lambda _args, root: roots.append(root) or 0)
    assert auth_main(*argv) == 0
    assert roots == [None if selected is None else project]


@pytest.mark.parametrize(
    ("in_project", "app", "expected_apps", "expected_rc"),
    # A string ``api_key`` bills Claude too, and no Anthropic key is exported: rc 1.
    [(False, None, (), 0), (True, None, ("claude", "codex"), 0), (True, "claude", ("claude",), 1)],
)
def test_auth_status_reports_the_selected_clis(
    auth_main, tmp_path, monkeypatch, capsys, in_project, app, expected_apps, expected_rc
):
    """An omitted selection reports every Agent CLI (#1551)."""
    ancestor = tmp_path / "ancestor"
    (ancestor / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    project = _checkout(ancestor / "project")
    monkeypatch.chdir(project)
    monkeypatch.setenv("OPENAI_API_KEY", "SYNTHETIC_CODEX_KEY")
    argv = ["--status"]
    if in_project:
        (project / ".booley" / "config").mkdir(parents=True, exist_ok=True)
        (project / ".booley" / "config" / "booley.toml").write_text('[agent]\nauth="api_key"\n')
        argv += ["--project", str(project)]
    if app:
        argv += ["--cli", app]
    assert auth_main(*argv) == expected_rc
    output = capsys.readouterr().out
    if in_project:
        for client in ("claude", "codex"):
            assert (f"{client}:" in output) == (client in expected_apps)
    else:
        assert "checked inside the Sandbox" in output
    assert "SYNTHETIC_CODEX_KEY" not in output


def test_auth_clear_refuses_removed_claude_and_allows_codex(auth_main, tmp_path, capsys):
    (tmp_path / ".booley" / "config" / "booley.toml").write_text(
        '[agent]\nprovider="codex"\nauth="api_key"\n'
    )
    assert auth_main("--clear", "--project", str(tmp_path)) == 1
    assert "Sign in to Claude" in capsys.readouterr().out
    assert auth_main("--clear", "--project", str(tmp_path), "--cli", "codex") == 0
    assert "no stored codex credential" in capsys.readouterr().out


@pytest.mark.parametrize(
    "configuration", ['[agent]\nauth="invalid"\n', '[agent]\nprovider="unknown"\n', "[agent\n"]
)
def test_auth_status_refuses_a_corrupt_owned_project(auth_main, tmp_path, capsys, configuration):
    (tmp_path / ".booley" / "config" / "booley.toml").write_text(configuration)
    assert auth_main("--status", "--project", str(tmp_path)) == 1
    captured = capsys.readouterr()
    assert "agents run on" not in captured.out
    assert "✗" in captured.out


def test_auth_token_stdin_outside_a_project_stores_codex_and_explains_pickup(
    auth_main, tmp_path, capsys
):
    """Storing needs no Project (#1571) and names the Sandbox steps that pick it up (#4204)."""
    from booley.runtime import auth_token

    shutil.rmtree(tmp_path / ".booley")
    assert auth_main("--cli", "codex", "--token-stdin") == 0, "auth incorrectly requires a Project"
    assert auth_token.token_path("codex").read_text().strip() == "sk-ant-oat01-synthetic-cli"
    assert " ".join(capsys.readouterr().out.split()).count(UNKNOWN_SANDBOX_STEPS) == 1
    assert not (tmp_path / ".booley").exists(), "outside auth must not initialize"


def test_auth_status_runs_inside_sandbox(tmp_path, monkeypatch, capsys):
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")
    monkeypatch.setenv("BOOLEY_AGENT_CLIS", "claude=subscription,codex=subscription")
    home = tmp_path / "home"
    home.mkdir()
    for var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(var, str(home))
    for var in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    project = _checkout(tmp_path / "project")
    (project / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (project / ".booley" / "config" / "booley.toml").write_bytes(
        b'[agent]\nclis = ["claude"]\nauth = "subscription"\n'
    )
    monkeypatch.setattr(sys, "argv", ["booley", "-C", str(project), "auth", "--status"])
    rc = tlr.main()
    captured = capsys.readouterr()
    assert rc == 1
    assert "Sign in to Claude" in captured.out
    assert "host-only" not in captured.err


def test_auth_mutating_command_stays_host_only_inside_sandbox(tmp_path, monkeypatch, capsys):
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    project = _checkout(tmp_path / "project")
    (project / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (project / ".booley" / "config" / "booley.toml").write_bytes(
        b'[agent]\nclis = ["codex"]\nauth = "api_key"\n'
    )
    monkeypatch.setattr(
        sys, "argv", ["booley", "-C", str(project), "auth", "--cli", "codex", "--clear"]
    )
    with pytest.raises(SystemExit) as exc:
        tlr.main()
    captured = capsys.readouterr()
    assert exc.value.code == 2
    assert "host-side command" in captured.err
