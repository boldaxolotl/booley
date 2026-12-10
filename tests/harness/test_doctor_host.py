"""Cases from ``test_doctor.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from booley.audit.diagnostic_results import DiagnosticFinding, Severity
from booley.core import doctor_selftest
from booley.core.booley_dir import BooleyPaths
from booley.core.host_shell import quote_arg
from booley.harness import doctor
from booley.harness.setup import readiness
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.session import session_runtime
from tests.booley_checkouts_support import LAYOUTS, RUNTIMES, isolate_git, linked_worktree
from tests.conftest import add_git_command_config
from tests.docker_host_support import fake_sandbox_meminfo
from tests.harness import test_session_runtime as resolution_fixtures
from tests.harness.doctor_environment_support import patch_doctor_environment
from tests.harness.doctor_run_support import (
    enter_sandbox,
    finding_messages,
    git_init,
    run_doctor,
    runtime_setup,
    write_bad_overlay,
    write_project,
)
from tests.harness.test_doctor import (
    _LF_FILE,
    _answer_command,
    _deep_synth_writes_complete_report,
    _docker_helper_uses_subprocess_run,  # noqa: F401  autouse fixture
    _doctor_project,
    _findings,
    _inspect_line_endings,
    _line_endings_repo,
    _prepared_worktree,
    _recheckout,
    _stale_findings,
    _stale_output_project,
)
from tests.runtime.test_sandbox_remedy_workflows import EXTERNAL, HEADLESS_RESEED
from tests.sandbox_venue_fake import place
from tests.subprocess_budget import run_bounded_child

pytestmark = pytest.mark.usefixtures("isolated_git_attributes")


def _seed_remedy_naming(main: Path) -> str:
    """The reseed steps for an external image, as a linked worktree reads them."""
    seed = f"booley init --seed --project {quote_arg(str(main.resolve()))}"
    return EXTERNAL + HEADLESS_RESEED.replace("booley init --seed", seed)


_CONTAINER_POINTERS = {
    "container-pointer": ("worktrees", "goal"),
    "t3-container-pointer": ("t3-worktrees", "thread"),
}


def _venue_checkout(venue: str, tmp_path: Path, main: Path) -> Path:
    """Return the checkout Doctor runs in for *venue*."""
    if venue == "main":
        return main
    if venue in ("outside", "sandbox"):
        return _prepared_worktree(main, tmp_path / "thread")
    if venue == "unprepared":
        root = main / ".booley" / "t3-worktrees" / "thread"
        run_bounded_child(["git", "worktree", "add", "-q", "-b", "t3", str(root)], cwd=main)
        return root
    if venue not in _CONTAINER_POINTERS:
        return _prepared_worktree(main, main / ".booley" / "t3-worktrees" / "thread")
    namespace, name = _CONTAINER_POINTERS[venue]
    root = _prepared_worktree(main, main / ".booley" / namespace / name)
    # A Sandbox-created worktree records both Git pointers as container paths.
    admin = (root / (root / ".git").read_text().removeprefix("gitdir:").strip()).resolve()
    resolution_fixtures._replace_file(root / ".git", f"gitdir: /work/.git/worktrees/{name}\n")
    resolution_fixtures._replace_file(admin / "gitdir", f"/work/.booley/{namespace}/{name}/.git\n")
    return root


def _divergent_checkout(venue: str, tmp_path: Path, main: Path) -> Path:
    """Build the Project, then give *main* its own settings and the checkout its own Target."""
    toml = _doctor_project(main)
    root = _venue_checkout(venue, tmp_path, main)
    config = toml.read_text(encoding="utf-8")
    config = config.replace('memory = "16g"', 'memory = "8g"\nswap = "3g"\nimage = "main-sandbox"')
    toml.write_text(
        config + '[flows.fpga]\n[eda.vivado]\nprovisioning = "image"\n', encoding="utf-8"
    )
    core = root / "unit.core"
    core.write_text(
        core.read_text(encoding="utf-8")
        + "  sim_cocotb:\n    flow: sim\n"
        + "    flow_options: {tool: verilator, cocotb_module: test_dut, booley: {doctor: [sim]}}\n"
        + "    filesets: [rtl]\n    toplevel: dut\n",
        encoding="utf-8",
    )
    return root


def _sandbox_boundaries(monkeypatch, venue: str) -> tuple[list[Path], list[Path]]:
    """Record the Project Roots whose Sandbox Doctor starts and asks Docker about."""
    started: list[Path] = []
    inspected: list[Path] = []

    def start(project_root):
        started.append(project_root)
        if venue == "start-failure":
            raise session_runtime.SessionError("sandbox did not start")
        return "booley-session-test"

    runtime = session_runtime
    monkeypatch.setattr(runtime, "up_without_recovery", start)  # boundary: starts the container
    # Records which Project Root Doctor asks Docker about; Doctor's fakes answer no inventory.
    monkeypatch.setattr(runtime, "resolve_running_sandbox", inspected.append)
    return started, inspected


def _option(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1]


_MOUNTED = {
    "main": "/work",
    "worktree": "/work/.booley/t3-worktrees/thread",
    "container-pointer": "/work/.booley/worktrees/goal",
    "t3-container-pointer": "/work/.booley/t3-worktrees/thread",
}


_SKIPPED = {
    "outside": ("outside the issued Sandbox mounts", "on the main checkout"),
    "unprepared": ("has no Booley Directory of its own", "`booley worktree prepare`"),
}


@pytest.mark.parametrize("venue", [*_MOUNTED, *_SKIPPED, "start-failure", "sandbox"])
def test_linked_worktree_runs_the_main_sandbox_with_its_own_git_state_and_targets(
    tmp_path, monkeypatch, venue
):
    isolate_git(tmp_path, monkeypatch)
    main = tmp_path / "main"
    root = _divergent_checkout(venue, tmp_path, main)
    # An unprepared worktree resolves, and the fake Git answers for, the main checkout.
    owner = main if venue == "unprepared" else root
    booley_dir = owner / ".booley"
    commands = patch_doctor_environment(monkeypatch, owner, booley_dir)
    started, inspected = _sandbox_boundaries(monkeypatch, venue)
    if venue == "sandbox":
        enter_sandbox(monkeypatch)
        fake_sandbox_meminfo(monkeypatch, tmp_path)
    else:
        write_bad_overlay(booley_dir)
        _deep_synth_writes_complete_report(monkeypatch, booley_dir)

    result = run_doctor(root, deep=venue != "sandbox")

    # The memory, swap and Seat Cap settings are the main checkout's, not the worktree's.
    messages = "\n".join(finding_messages(result))
    assert "memory = '8g'" in messages or "memory = 8g" in messages
    assert "up to 3g beyond" in messages
    assert "vivado has no Seat Cap" in messages
    flows = [c for c in commands if any(part.startswith("booley.flows.") for part in c)]
    if venue == "sandbox":
        helpers = [c for c in commands if r"^credential\.(.+\.)?helper$" in c]
        assert [c[c.index("-C") + 1] for c in helpers] == [str(root)]
        assert not any(c[1:2] == ["exec"] for c in commands)
        assert {_option(c, "--work-dir") for c in flows} == {str(root)}
        return
    probes = [c[c.index("main-sandbox") + 1] for c in commands if "main-sandbox" in c[1:-1]]
    assert {"verilator", "cocotb-config", "t3"} <= set(probes)
    # A linked worktree never needs a Sandbox spec of its own.
    texts = [text for f in result.findings for text in (f.message, f.fix)]
    assert venue == "main" or not any("booley init" in t and str(root) in t for t in texts)
    if venue == "start-failure":
        # The remedy is the main checkout's: only it configures an external image.
        failed = [f for f in result.findings if "could not enter the Sandbox" in f.message]
        assert {f.fix for f in failed} == {_seed_remedy_naming(main) + ", then retry"}
        assert any("sim self-test" in f.message for f in failed)
        return
    assert not any("could not enter the Sandbox" in text for text in texts)
    if venue in _SKIPPED:
        assert (started, flows, set(inspected)) == ([], [], {main})
        assert not (main / ".booley" / "tmp" / "doctor" / "checks").exists()
        _assert_flow_checks_skipped(result, *_SKIPPED[venue])
        return
    assert started == [main]
    assert set(inspected) <= {main}
    _assert_commands_run_in(commands, flows, venue)


def _assert_flow_checks_skipped(result, reason: str, remedy: str) -> None:
    skips = [f.message for f in result.findings if f.severity is Severity.SKIP]
    for label in ("sim", "lint", "synth"):
        assert any(m.startswith(label) and reason in m and remedy in m for m in skips)
    assert any(m.startswith(".core resolvability") and reason in m for m in skips)
    assert any("on the Sandbox PATH skipped" in m and reason in m for m in skips)


def _assert_commands_run_in(commands, flows, venue: str) -> None:
    mapped = _MOUNTED[venue]
    data = "/work/.booley" if venue == "main" else f"{mapped}/.booley"
    resolve = [c for c in commands if "CORE_RESOLVE_JSON" in " ".join(c)]
    bad_kind = f"{doctor_selftest.INTERNAL_KIND_ENV}=bad"
    assert resolve and any(bad_kind in c for c in flows)
    assert any("--dry-run" not in c for c in flows)
    probes = [c for c in commands if any(part.startswith("command -v ") for part in c)]
    assert probes
    assert {_option(c, "--workdir") for c in flows + resolve + probes} == {mapped}
    assert {_option(c, "--work-dir") for c in flows} == {mapped}
    for report_dir in {_option(c, "--report-dir") for c in flows}:
        assert report_dir.startswith(f"{data}/tmp/doctor/checks/")
        assert report_dir.endswith("/flow-reports")
    targets = {_option(c, "--target") for c in flows if "--dry-run" in c}
    assert "sim_cocotb" in targets


_SHADOW_CORE = "CAPI=2:\nname: ::demo:0\n"


@pytest.mark.parametrize("row", ["marker", "no-worktree", "stale-core", "left-in-cores"])
def test_worktree_core_shadow_guard(row, tmp_path, monkeypatch):
    """A .core under .booley/ can shadow the root source unless FUSESOC_IGNORE is set."""
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    core_dirs = {"stale-core": "worktrees/scalar_1bfe1733", "left-in-cores": "cores"}
    if row == "marker":
        (booley_dir / "FUSESOC_IGNORE").write_text("", encoding="utf-8")
    if row in core_dirs:
        core_dir = booley_dir / core_dirs[row]
        core_dir.mkdir(parents=True)
        (core_dir / "design.core").write_text(_SHADOW_CORE, encoding="utf-8")

    result = run_doctor(tmp_path)

    if row == "marker":
        assert any(
            m.startswith("FUSESOC_IGNORE present") and "FuseSoC runs started by hand" in m
            for m in finding_messages(result, Severity.PASS)
        )
        assert (
            finding_messages(result, Severity.WARN, check_id="fusesoc.worktree-core-shadow") == []
        )
    else:
        (warning,) = finding_messages(
            result, Severity.WARN, check_id="fusesoc.worktree-core-shadow"
        )
        assert ("can shadow the source at the Project Root" in warning) is (row in core_dirs)
        assert ("future worktree" in warning) is (row not in core_dirs)
        assert "FuseSoC runs started by hand" in warning


@pytest.fixture
def git_versions(monkeypatch):
    """Set the Git versions the host and the Sandbox Image report.

    The installed host and Sandbox Image Git versions are host state no test can set.
    One answer repeats; several are returned in order (host, then Sandbox Image).
    """

    def set_versions(*answers):
        queue = iter(answers)
        monkeypatch.setattr(readiness, "_git_version_at", lambda *_a: next(queue, answers[-1]))

    return set_versions


def _git_config(repository: Path, key: str, value: str | None) -> None:
    """Set a repository-local Git key; a ``None`` value sets nothing."""
    if value is not None:
        run_bounded_child(
            ["git", "-C", str(repository), "config", "--local", key, value], check=True
        )


def _git_file_config(config_file: Path, key: str, value: str) -> None:
    run_bounded_child(["git", "config", "--file", str(config_file), key, value], check=True)


_RELATIVE = "worktree.useRelativePaths"


_OPT_IN = {"core.repositoryFormatVersion": "1", "extensions.relativeWorktrees": "true"}


def _git_configs(repository: Path, configs: dict[str, str]) -> None:
    for key, value in configs.items():
        _git_config(repository, key, value)


def _register_worktree(worktree: Path, administration: Path, *, absolute: bool = False) -> None:
    """Write the two metadata files linking *worktree* and its administration directory."""
    worktree.mkdir(parents=True, exist_ok=True)
    administration.mkdir(parents=True, exist_ok=True)
    pointer = administration if absolute else Path(os.path.relpath(administration, worktree))
    reverse = (
        worktree / ".git" if absolute else Path(os.path.relpath(worktree / ".git", administration))
    )
    # Git writes forward slashes on every platform and finds a worktree by the "/.git" suffix.
    (worktree / ".git").write_bytes(f"gitdir: {pointer.as_posix()}\n".encode())
    (administration / "gitdir").write_bytes(f"{reverse.as_posix()}\n".encode())


class TestWorktreePortability:
    def _project(self, root: Path):
        booley_dir = root / ".booley"
        booley_dir.mkdir(exist_ok=True)
        return SimpleNamespace(
            project_root=root, booley_dir=booley_dir, common_booley_dir=booley_dir
        )

    def _inspect(self, project, docker, runtime) -> list[DiagnosticFinding]:
        request = readiness.WorktreePortabilityRequest(project, docker, "image", runtime)
        return list(readiness.inspect_worktree_portability(request).findings)

    @pytest.mark.parametrize("runtime", RUNTIMES)
    @pytest.mark.parametrize("layout", LAYOUTS)
    def test_lists_main_registry_from_linked_worktree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout, runtime
    ):
        """The worktree registry is Common Booley State: a worktree sees main's."""
        main, worktree = linked_worktree(tmp_path, monkeypatch, layout=layout, runtime=runtime)
        registered = {main / ".booley" / "worktrees" / ("s1" if layout == "snapshot" else "p1")}
        project = readiness.ProjectAudit(
            project_root=worktree,
            booley_dir=BooleyPaths.for_checkout(worktree).checkout_dir,
            booley_toml={},
            first_target="",
        )

        findings = self._inspect(project, None, False)

        listed = {
            Path(item.message.split(": ", 1)[0])
            for item in findings
            if "worktree metadata" in item.message
        }
        assert registered <= listed

    @pytest.mark.parametrize(
        ("configs", "versions", "docker", "fails", "warns"),
        [
            ({_RELATIVE: "true"}, [(2, 53, 0)], "docker", 0, ()),
            (
                {_RELATIVE: "false"},
                [(2, 53, 0), (2, 47, 9)],
                "docker",
                0,
                ("container-only", "do not run host `git worktree prune`"),
            ),
            (_OPT_IN, [(2, 53, 0), (2, 47, 9)], "docker", 1, ("repository format",)),
            (_OPT_IN, [(2, 53, 0)], None, 0, ("could not be verified",)),
        ],
        ids=["capable", "old-sandbox-before-opt-in", "old-side-after-opt-in", "no-docker-probe"],
    )
    def test_measured_git_versions(
        self, tmp_path, git_versions, configs, versions, docker, fails, warns
    ):
        git_init(tmp_path)
        _git_configs(tmp_path, configs)
        git_versions(*versions)

        findings = self._inspect(self._project(tmp_path), docker, False)

        failures = [item.message for item in findings if item.severity is Severity.FAIL]
        warnings = [item.message for item in findings if item.severity is Severity.WARN]
        assert len(failures) == fails
        assert bool(warnings) is bool(warns)
        for fragment in warns:
            assert any(fragment in message for message in warnings + failures)
        if not warns:
            assert any("worktree.useRelativePaths=true" in item.message for item in findings)

    @pytest.mark.parametrize("version", [(2, 48, 0), (2, 53, 0)])
    def test_runtime_true_policy_infers_historical_host_capability(
        self, tmp_path, git_versions, version
    ):
        git_init(tmp_path)
        _git_config(tmp_path, _RELATIVE, "true")
        git_versions(version)
        findings = self._inspect(self._project(tmp_path), None, True)
        assert any(
            item.severity is Severity.NOTE and "host version not rechecked" in item.message
            for item in findings
        )
        assert not [item for item in findings if item.severity is Severity.WARN]

    def test_hand_written_sandbox_notes_unknown_host_capability(
        self, tmp_path, monkeypatch, git_versions
    ):
        git_init(tmp_path)
        git_versions((2, 53, 0))
        place(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)
        findings = self._inspect(self._project(tmp_path), None, True)
        (note,) = [i for i in findings if "host Git capability is unknown" in i.message]
        assert note.severity is Severity.NOTE
        assert note.message.endswith("in a Sandbox Booley did not create")
        assert (
            note.fix == "if a host also opens this checkout, run `booley host doctor` on the host"
        )

    @pytest.mark.parametrize("policy", ["false", None, "invalid"])
    def test_runtime_nontrue_policy_remains_unknown(self, tmp_path, git_versions, policy):
        git_init(tmp_path)
        _git_config(tmp_path, _RELATIVE, policy)
        git_versions((2, 53, 0))
        findings = self._inspect(self._project(tmp_path), None, True)
        assert any("host Git capability is unknown" in item.message for item in findings)
        assert any(item.fix == "run `booley host doctor` on the host" for item in findings)
        assert any("container-only" in item.message for item in findings)
        assert not any(item.severity is Severity.NOTE for item in findings)
        if policy is None:
            assert any("Sandbox Git 2.53.0 supports" in item.message for item in findings)

    @pytest.mark.parametrize(
        "root_policy,data_policy",
        [("true", "true"), ("true", "false"), ("true", None), ("false", "true"), (None, "true")],
    )
    def test_runtime_policy_ignores_a_leftover_booley_dir_repository(
        self, tmp_path, git_versions, root_policy, data_policy
    ):
        git_init(tmp_path)
        project = self._project(tmp_path)
        git_init(project.booley_dir)
        for repository, policy in ((tmp_path, root_policy), (project.booley_dir, data_policy)):
            _git_config(repository, _RELATIVE, policy)
        git_versions((2, 53, 0))
        findings = self._inspect(project, None, True)
        warnings = [item for item in findings if item.severity is Severity.WARN]
        assert bool(warnings) is (root_policy != "true")
        assert not [item for item in warnings if item.subject == str(project.booley_dir)]

    @pytest.mark.parametrize("version", [(2, 47, 9), None])
    @pytest.mark.parametrize("extension", [False, True])
    def test_runtime_true_policy_still_checks_sandbox(
        self, tmp_path, git_versions, version, extension
    ):
        git_init(tmp_path)
        _git_config(tmp_path, _RELATIVE, "true")
        if extension:
            _git_configs(tmp_path, _OPT_IN)
        git_versions(version)
        findings = self._inspect(self._project(tmp_path), None, True)
        assert any(item.severity is Severity.NOTE for item in findings)
        assert any(
            "Sandbox Git" in item.message and item.severity is Severity.WARN for item in findings
        )
        assert bool([item for item in findings if item.severity is Severity.FAIL]) is (
            extension and version is not None
        )
        if extension and version is None:
            assert any("one Git side could not be verified" in item.message for item in findings)

    @pytest.mark.parametrize(
        "host,image",
        [
            (None, (2, 53, 0)),
            ((2, 47, 9), (2, 53, 0)),
            ((2, 53, 0), None),
            ((2, 53, 0), (2, 47, 9)),
        ],
    )
    def test_host_true_policy_never_replaces_measured_versions(
        self, tmp_path, git_versions, host, image
    ):
        git_init(tmp_path)
        _git_config(tmp_path, _RELATIVE, "true")
        git_versions(host, image)
        findings = self._inspect(self._project(tmp_path), "docker", False)
        assert any(item.severity is Severity.WARN for item in findings)
        assert not any(item.severity is Severity.NOTE for item in findings)

    def _nonlocal_policy_project(self, tmp_path, monkeypatch, source):
        project = self._project(tmp_path)
        foreign = tmp_path / "foreign"
        git_init(foreign)
        _git_config(foreign, _RELATIVE, "true")
        config = tmp_path / "foreign-config"
        config.write_text("[worktree]\nuseRelativePaths = true\n")
        if source == "global":
            monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
            monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        elif source == "environment":
            add_git_command_config(monkeypatch, "worktree.useRelativePaths", "true")
        elif source == "file":
            monkeypatch.setenv("GIT_CONFIG", str(config))
        elif source == "worktree":
            run_bounded_child(
                ["git", "-C", str(tmp_path), "config", "extensions.worktreeConfig", "true"],
                check=True,
            )
            run_bounded_child(
                ["git", "-C", str(tmp_path), "config", "--worktree", _RELATIVE, "true"], check=True
            )
        elif source == "foreign":
            monkeypatch.setenv("GIT_DIR", str(foreign / ".git"))
        else:
            checkout = tmp_path / "unreachable"
            checkout.mkdir()
            (checkout / ".git").write_text(f"gitdir: {tmp_path / 'missing-host-admin'}\n")
            project = self._project(checkout)
        return project

    @pytest.mark.parametrize(
        "source", ["global", "environment", "file", "worktree", "foreign", "unreachable"]
    )
    def test_runtime_nonlocal_true_is_not_host_evidence(
        self, tmp_path, monkeypatch, git_versions, source
    ):
        from booley.harness.setup import git_repo_policy

        git_init(tmp_path)
        project = self._nonlocal_policy_project(tmp_path, monkeypatch, source)
        assert (
            git_repo_policy.read_local_config(
                project.project_root, git_repo_policy.WORKTREE_RELATIVE_KEY
            )
            is None
        )
        git_versions((2, 53, 0))
        findings = self._inspect(project, None, True)
        assert any("host Git capability is unknown" in item.message for item in findings)

    def test_runtime_stale_manual_policy_is_historical_evidence(self, tmp_path, git_versions):
        from booley.harness.setup import git_repo_policy
        from tests.harness.setup.test_git_repo_policy import _ctx

        git_init(tmp_path)
        _git_config(tmp_path, _RELATIVE, "true")
        _git_configs(tmp_path, _OPT_IN)
        ctx = _ctx(tmp_path)
        # Reaching the refused-downgrade state through `booley init` needs two installed Git
        # versions; this call covers git_repo_policy arcs no other test reaches.
        git_repo_policy._step_worktree_link_policy(
            ctx, host_git_version=(2, 47, 9), sandbox_git_version=(2, 53, 0)
        )
        assert ctx.results[-1].detail == "incompatible Git downgrade"
        assert (
            git_repo_policy.read_local_config(tmp_path, git_repo_policy.WORKTREE_RELATIVE_KEY)
            == "true"
        )
        git_versions((2, 53, 0))
        findings = self._inspect(self._project(tmp_path), None, True)
        assert any(item.severity is Severity.NOTE for item in findings)
        assert not any(item.severity is Severity.WARN for item in findings)

    @pytest.mark.parametrize("failure", ["unparseable", "nonzero", "timeout", "oserror"])
    def test_runtime_version_failure_keeps_real_local_evidence(
        self, tmp_path, monkeypatch, failure
    ):
        from booley.harness.setup import git_repo_policy

        git_init(tmp_path)
        _git_config(tmp_path, _RELATIVE, "true")
        real_run = subprocess.run

        def run(argv, **kwargs):
            if argv == ["git", "--version"]:
                if failure == "timeout":
                    raise subprocess.TimeoutExpired(argv, 30)
                if failure == "oserror":
                    raise OSError("unavailable")
                return subprocess.CompletedProcess(
                    argv, int(failure == "nonzero"), "invalid version", ""
                )
            return real_run(argv, **kwargs)

        monkeypatch.setattr(readiness.subprocess, "run", run)
        findings = self._inspect(self._project(tmp_path), None, True)
        assert (
            git_repo_policy.read_local_config(tmp_path, git_repo_policy.WORKTREE_RELATIVE_KEY)
            == "true"
        )
        assert any(item.severity is Severity.NOTE for item in findings)
        assert any("Sandbox Git could not be verified" in item.message for item in findings)

    @pytest.mark.parametrize("hazard", ["format", "metadata", "extension-only"])
    def test_runtime_policy_does_not_hide_repository_hazards(
        self, tmp_path, monkeypatch, git_versions, hazard
    ):
        git_init(tmp_path)
        project = self._project(tmp_path)
        if hazard != "extension-only":
            _git_config(tmp_path, _RELATIVE, "true")
        if hazard in ("format", "extension-only"):
            _git_configs(tmp_path, _OPT_IN)
        if hazard == "format":
            # The format diagnostic boundary remains authoritative even when
            # a Git implementation exposes malformed format text.
            read_config = readiness.read_local_config
            monkeypatch.setattr(
                readiness,
                "read_local_config",
                lambda repository, key: (
                    "invalid"
                    if key == "core.repositoryFormatVersion"
                    else read_config(repository, key)
                ),
            )
        elif hazard == "metadata":
            _register_worktree(
                tmp_path / "t3" / "ticket",
                tmp_path / ".git" / "worktrees" / "ticket",
                absolute=True,
            )
        git_versions((2, 53, 0))
        findings = self._inspect(project, None, True)
        if hazard == "format":
            assert any(item.severity is Severity.FAIL for item in findings)
        elif hazard == "metadata":
            assert any(
                item.severity is Severity.WARN and "absolute .git pointer" in item.message
                for item in findings
            )
        else:
            assert any("host Git capability is unknown" in item.message for item in findings)

    def test_unlistable_registry_warns_with_git_error(self, tmp_path):
        report = readiness.Findings()
        readiness._inspect_live_worktrees(self._project(tmp_path), report)
        assert any("cannot list worktrees" in item.message for item in report.report().findings)

    @pytest.mark.parametrize(
        "row",
        ["absolute", "relative", "unreadable", "worktree-config", "config-unreadable", "paired"],
    )
    def test_live_worktree_metadata(self, tmp_path, monkeypatch, row):
        repo = tmp_path / "repo"
        repo.mkdir()
        git_init(repo)
        project = self._project(repo)
        monkeypatch.delenv("BOOLEY_DIR", raising=False)
        # Git's registry decides what is a worktree, wherever T3 Code put it.
        outer = tmp_path / "t3" / "ticket"
        (project.booley_dir / "worktrees" / "not-a-worktree").mkdir(parents=True)
        administration = repo / ".git" / "worktrees" / "ticket"
        _register_worktree(outer, administration, absolute=row == "absolute")
        if row == "unreadable":
            (outer / ".git").write_text("", encoding="utf-8")
        if row in ("worktree-config", "config-unreadable"):
            _git_file_config(
                administration / "config.worktree",
                "core.worktree",
                "../../../../" + outer.relative_to(tmp_path).as_posix(),
            )
        if row == "config-unreadable":
            real_run = subprocess.run

            def run(argv, **kwargs):
                if "--file" in argv:
                    raise OSError("unavailable")
                return real_run(argv, **kwargs)

            monkeypatch.setattr(readiness.subprocess, "run", run)
        paired = outer / ".booley"
        if row == "paired":
            _register_worktree(paired, tmp_path / "paired-admin")
            _git_file_config(
                tmp_path / "paired-admin" / "config.worktree",
                "core.hooksPath",
                str(tmp_path / "paired-admin" / "hooks"),
            )

        findings = self._inspect(project, None, False)

        warnings = [
            item.message
            for item in findings
            if item.severity is Severity.WARN and "worktree metadata" in item.message
        ]
        passes = [item.message for item in findings if item.severity is Severity.PASS]
        problem = {
            "absolute": "absolute .git pointer",
            "unreadable": "unreadable worktree registration",
        }.get(row)
        if problem is None:
            assert warnings == []
            assert f"{outer}: worktree metadata is relative" in passes
        else:
            assert any(problem in message for message in warnings)
        if row == "absolute":
            assert any(f"{outer}" in m and "absolute reverse gitdir" in m for m in warnings)
        if row == "paired":
            # A linked worktree of a leftover `.booley/.git` is not the Project's.
            assert not any(str(paired) in message for message in warnings)


def test_containment_report_alias_and_symlinks(tmp_path, monkeypatch):
    root, alias = tmp_path / "selected", tmp_path / "alias"
    for directory in (root, alias):
        (directory / "reports").mkdir(parents=True)
    # No test runs inside a Sandbox's /work/.booley mount: give the in-Sandbox spelling tmp_path.
    monkeypatch.setattr(doctor, "PROJECT_DATA_MOUNT_PATH", root.as_posix())
    original = Path.samefile
    calls = []

    def samefile(path, other):
        if {path, Path(other)} == {root, alias}:
            calls.append(path)
            return True
        return original(path, other)

    monkeypatch.setattr(Path, "samefile", samefile)
    project = SimpleNamespace(booley_dir=root, project_root=tmp_path)

    def hint(path):
        # Private seam: the mount alias is `Path.samefile` filesystem identity a whole run
        # cannot set up.
        return doctor._display_report_dir(project, path)

    assert hint(alias / "reports") == ".booley/reports (under the Project Root)"
    assert calls
    (root / "internal").symlink_to(root / "reports", target_is_directory=True)
    assert hint(root / "internal") == ".booley/reports (under the Project Root)"
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "escape").symlink_to(outside, target_is_directory=True)
    assert hint(root / "escape") == str(root / "escape")
    assert hint(outside) == str(outside)


def test_containment_report_rebased_alias_child_symlink(tmp_path, monkeypatch):
    root, alias = tmp_path / "root", tmp_path / "alias"
    for directory in (root, alias):
        directory.mkdir()
        (directory / "target").mkdir()
    (alias / "input").mkdir()
    (root / "input").symlink_to(alias / "target", target_is_directory=True)
    original = Path.samefile
    monkeypatch.setattr(
        Path, "samefile", lambda p, q: {p, Path(q)} == {root, alias} or original(p, q)
    )
    # No test runs inside a Sandbox's /work/.booley mount: give the in-Sandbox spelling tmp_path.
    monkeypatch.setattr(doctor, "PROJECT_DATA_MOUNT_PATH", root.as_posix())
    project = SimpleNamespace(booley_dir=root, project_root=tmp_path)

    def hint(path):
        # Private seam: the mount alias is `Path.samefile` filesystem identity a whole run
        # cannot set up.
        return doctor._display_report_dir(project, path)

    assert hint(alias / "input") == ".booley/target (under the Project Root)"
    (root / "target").rmdir()
    (root / "real").mkdir()
    (root / "target").symlink_to(root / "real", target_is_directory=True)
    assert hint(alias / "input") == ".booley/real (under the Project Root)"


@pytest.mark.parametrize("true_value", ["true", "yes", "on", "1"])
def test_autocrlf_true_warns_before_a_checkout_breaks(tmp_path: Path, true_value: str):
    # Nothing is broken yet: the next checkout is what breaks it.
    _line_endings_repo(tmp_path, true_value)

    report = _inspect_line_endings(tmp_path)

    assert [finding.severity for finding in report.findings] == [Severity.WARN]


def test_external_crlf_failure_names_the_booley_directory(tmp_path: Path):
    project, booley_dir = tmp_path / "project", tmp_path / "data"
    _line_endings_repo(project, "false", _LF_FILE)
    booley_dir.mkdir()
    hook = ("hooks/post-setup.sh", b"#!/bin/sh\nset -euo pipefail\n")
    (booley_dir / "hooks").mkdir()
    _line_endings_repo(booley_dir, "true", (hook,))
    _recheckout(booley_dir, hook[0])

    report = _inspect_line_endings(project, booley_dir)

    (failed,) = _findings(report, Severity.FAIL)
    assert "Booley Directory" in failed.message
    assert str(booley_dir) in failed.message
    assert any("Project Root" in f.message for f in _findings(report, Severity.PASS))


def test_external_autocrlf_warning_has_project_data_subject(tmp_path: Path):
    project, booley_dir = tmp_path / "project", tmp_path / "data"
    _line_endings_repo(project, "false")
    _line_endings_repo(booley_dir, "true")

    (warning,) = _findings(_inspect_line_endings(project, booley_dir), Severity.WARN)

    assert warning.check_id == "git.autocrlf-risk"
    assert warning.subject == "project-data"
    assert str(booley_dir) in warning.message


def test_unset_local_autocrlf_warning_names_project_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    global_config = tmp_path / "global.gitconfig"
    global_config.write_text("[core]\n\tautocrlf = false\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    _line_endings_repo(tmp_path, "false")
    run_bounded_child(
        ["git", "-C", str(tmp_path), "config", "--unset", "core.autocrlf"], check=True
    )

    (warning,) = _findings(_inspect_line_endings(tmp_path), Severity.WARN)

    assert warning.check_id == "git.autocrlf-risk"
    assert warning.subject == "project-checkout"
    assert "not set locally" in warning.message


def test_doctor_reports_a_t3_version_command_that_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime_setup(tmp_path, monkeypatch, inside=False)

    def time_out(cmd: list[str]) -> bool:
        if cmd[-2:] == ["t3", "--version"]:
            raise subprocess.TimeoutExpired(cmd, 30)
        return False

    _answer_command(monkeypatch, time_out)

    failures = finding_messages(run_doctor(tmp_path), Severity.FAIL)

    (message,) = [m for m in failures if m.startswith("T3 Code")]
    assert "installed check failed: t3 --version could not run: " in message


def test_doctor_ignores_retired_ticket_leftovers_and_legacy_stashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    booley_dir = write_project(project)
    patch_doctor_environment(monkeypatch, project, booley_dir)
    board_file = booley_dir / "tickets" / "board" / "T-1.md"
    board_file.parent.mkdir(parents=True, exist_ok=True)
    board_file.write_text("# Ticket\n", encoding="utf-8")
    (booley_dir / "ticket_creation.md").write_text("# Guidance\n", encoding="utf-8")
    temp = tmp_path / "temp"
    temp.mkdir()
    (temp / "booley_isolation_old.manifest.json").write_text(
        json.dumps({"work_dir": str(project.resolve()), "stash_dir": str(temp / "stash")}),
        encoding="utf-8",
    )
    monkeypatch.setattr(tempfile, "tempdir", str(temp))

    result = run_doctor(project)

    retired_ids = {
        "tickets.leftover-board",
        "tickets.leftover-guidance",
        "workspace.legacy-source-stash",
    }
    assert not [f for f in result.findings if f.check_id in retired_ids]
    assert ("project-data.unclassified-path", "ticket_creation.md") in {
        (f.check_id, f.subject) for f in result.findings
    }
    assert importlib.util.find_spec("booley.agent_workspace.legacy_stashes") is None


@pytest.mark.parametrize(
    ("tracked", "named"),
    [
        ((), "SIM.VCD, boot.hex, dump.vcd, lut[1].hex, results.xml, wave.ghw"),
        (("dump.vcd",), "SIM.VCD, boot.hex, lut[1].hex, results.xml, wave.ghw"),
    ],
    ids=["untracked", "tracked"],
)
def test_stale_top_level_sim_outputs_are_named_for_deletion(tmp_path, monkeypatch, tracked, named):
    _stale_output_project(tmp_path, monkeypatch, tracked=tracked)

    [finding] = _stale_findings(run_doctor(tmp_path))

    assert finding.severity is Severity.WARN
    assert finding.message.endswith(f": {named}")
    assert "can be deleted" in finding.fix


def test_stale_sim_output_finding_needs_run_views_and_a_stale_file(tmp_path, monkeypatch):
    config = _stale_output_project(tmp_path, monkeypatch) / "booley.toml"
    default_toml = config.read_text(encoding="utf-8")
    assert len(_stale_findings(run_doctor(tmp_path))) == 1

    config.write_text(
        default_toml.replace("[flows.sim]\n", '[flows.sim]\nrun_cwd = "runs/{attempt}"\n'),
        encoding="utf-8",
    )
    assert not _stale_findings(run_doctor(tmp_path))

    config.write_text(default_toml, encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(
            os, "symlink", lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("denied"))
        )
        assert not _stale_findings(run_doctor(tmp_path))

    for name in ["SIM.VCD", "boot.hex", "dump.vcd", "lut[1].hex", "results.xml", "wave.ghw"]:
        (tmp_path / name).unlink()
    assert not _stale_findings(run_doctor(tmp_path))
