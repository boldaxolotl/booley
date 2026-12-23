"""Developer Agent session smoke tests.

These tests exercise Booley Flows and MCP server entry points from a "no ticket"
context: no ``BOOLEY_SLUG``, no ``BOOLEY_STATE_FILE``, no development
state file on disk.  They protect the Developer Agent session happy path from
regressions caused by future state-file assumptions slipping into Flow
code paths, and ``booley init``'s Sandbox step that seeds such a session.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest

from booley.config.host_config import host_config_path
from booley.config.sandbox import project_image_name
from booley.core.booley_dir import BooleyPaths
from booley.core.project_identity import project_label_id
from booley.core.sandbox_layout import devcontainer_path
from booley.core.user_paths import config_dir
from booley.eda.provisioning.licensing import flexnet_docker
from booley.flows.implementation_comparison import target_pair_plans_for_handles
from booley.flows.sim.flow import SimulateFlow
from booley.flows.sim.request import SimRequest
from booley.harness import init_cmd
from booley.mcp.base import EXIT_ERROR, EXIT_SUCCESS
from booley.runtime import auth_token, sandbox_spec
from booley.runtime.endpoint_execution import ExecutionResult
from booley.runtime.platform_paths import docker_mount_path
from booley.runtime.sandbox_spec import SandboxSpec
from booley.runtime.session import session_issuance, session_runtime
from booley.runtime.session.session_issuance import labels as issuance_labels
from booley.targets.catalog import TargetCatalog
from tests.adapter_call_support import adapter_call
from tests.docker_cli_guard import docker_cli_absent
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.git_support import git, repository
from tests.harness.init_agent_support import empty_host, seed_init, stub_host_images
from tests.path_tool_fake import PathToolFake
from tests.session_issuance_support import SANDBOX_IMAGE_ID, sandbox_image
from tests.target_test_support import write_sim_preview_project

_BOOLEY_ENV_VARS = (
    "BOOLEY_CONTROL_PROJECT_ROOT",
    "BOOLEY_SLUG",
    "BOOLEY_STATE_FILE",
    "BOOLEY_LOGS_DIR",
    "BOOLEY_PROJECT_ROOT",
    "BOOLEY_DIR",
)


@pytest.fixture(autouse=True)
def _clear_ticket_env() -> None:
    """Strip ticket-mode env vars so each test runs in a clean
    Developer Agent session context — the harness sets these in Ticket Mode;
    their presence would silently re-enable state-file gating and defeat the test.

    Uses a manual save/restore (rather than ``monkeypatch.delenv``) because
    the job-logs test below mutates ``os.environ`` through the MCP server, and
    ``monkeypatch`` does not track direct ``os.environ`` writes — without this
    fixture they leaked into adjacent test modules and corrupted ``reviewer``'s
    session-file persistence path.
    """
    saved = {k: os.environ.get(k) for k in _BOOLEY_ENV_VARS}
    for k in _BOOLEY_ENV_VARS:
        os.environ.pop(k, None)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _project_with_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, targets: dict[str, list[str]]
) -> None:
    """Create a no-ticket Project with the sim *targets* and chdir into it."""
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    monkeypatch.chdir(tmp_path)
    write_sim_preview_project(tmp_path, targets)


def _execute(tmp_path: Path, **request: Any) -> ExecutionResult:
    """Run ``SimulateFlow.execute`` the way the MCP dispatch path does."""
    return SimulateFlow().execute(
        SimRequest(work_dir=tmp_path, report_dir=tmp_path / "reports", **request)
    )


def test_simulate_without_a_target_names_the_eligible_ones(tmp_path, monkeypatch) -> None:
    _project_with_targets(tmp_path, monkeypatch, {"lite": [], "full": []})
    result = _execute(tmp_path)
    assert result.exit_code == EXIT_ERROR
    assert "--target is required" in result.outcome.report_text
    assert "Eligible Targets: full, lite" in result.outcome.report_text


def test_dry_run_succeeds_without_state_file(tmp_path, monkeypatch) -> None:
    _project_with_targets(tmp_path, monkeypatch, {"lite": ["smoke", "stress"]})
    result = _execute(tmp_path, target="lite", dry_run=True)

    assert result.exit_code == EXIT_SUCCESS, result.outcome.report_text
    assert result.outcome.report_text == "lite: 2 pending work item(s)"  # one per Test
    assert result.outcome.detail["mutated"] is False
    assert not (tmp_path / "reports/sim/1").exists()


@pytest.mark.parametrize("layout", ["project", "configured", "no-project"])
def test_server_start_keeps_job_logs_in_the_booley_directory(tmp_path, monkeypatch, layout):
    from booley.mcp import server as mcp_server

    if layout != "no-project":
        (tmp_path / ".booley").mkdir()
    configured = tmp_path / "ticket_logs"
    if layout == "configured":
        monkeypatch.setenv("BOOLEY_LOGS_DIR", str(configured))
    monkeypatch.chdir(tmp_path)

    # private: the server's only entry point, `main()`, then serves MCP on stdio until EOF.
    mcp_server._maybe_configure_job_logs_dir()

    logs = os.environ.get("BOOLEY_LOGS_DIR")
    if layout == "project":
        assert Path(logs).is_dir()
        assert Path(logs).parent == (tmp_path / ".booley" / "common" / "job_logs").resolve()
    else:
        assert logs == (str(configured) if layout == "configured" else None)


@pytest.mark.parametrize("layout", ["no-project", "missing-main", "unresolvable"])
def test_probe_reports_no_log_location_without_a_usable_booley_directory(
    tmp_path, monkeypatch, request, layout
):
    from booley.config.agent import set_agent_settings
    from booley.mcp import server as mcp_server

    request.addfinalizer(lambda: set_agent_settings(None))
    monkeypatch.chdir(tmp_path)
    if layout == "missing-main":
        monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / "gone"))
    elif layout == "unresolvable":
        # An unreadable Booley Directory also stops the catalog build: only the lookup fails.
        monkeypatch.setattr(
            mcp_server,
            "BooleyPaths",
            SimpleNamespace(from_ambient=Mock(side_effect=OSError("denied"))),
        )

    payload = mcp_server.build_mcp_probe_payload()

    assert (payload["logs_dir"], payload["logs_dir_writable"]) == ("", False)


def test_baseline_uses_worktree_and_leaves_tree_untouched(tmp_path: Path) -> None:
    """`--baseline` synthesizes a past ref in a throwaway commit export, so it works in a
    Developer Agent session (no ``BOOLEY_SLUG``) without disturbing the user's tree."""
    from booley.flows.synth.flow import AsicSynthesizeFlow, SynthMetrics
    from booley.runtime.endpoint_execution import EndpointOutcome

    repo = repository(tmp_path / "repo")
    marker = repo / "rtl.v"
    marker.write_text("// baseline version\n", encoding="utf-8", newline="\n")
    (repo / ".booley").mkdir()
    (repo / "interactive.core").write_text(
        "CAPI=2:\nname: ::interactive:0\ntargets:\n  synth_default:\n"
        "    flow: generic\n    flow_options: {tool: yosys}\n    toplevel: dut\n",
        encoding="utf-8",
        newline="\n",
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "baseline")
    marker.write_text("// current version\n", encoding="utf-8", newline="\n")
    git(repo, "commit", "-qam", "current")
    # An UNCOMMITTED working-tree edit that an in-place checkout would clobber.
    marker.write_text("// uncommitted edits — MUST survive\n", encoding="utf-8", newline="\n")
    before = marker.read_text(encoding="utf-8")

    tool = adapter_call(AsicSynthesizeFlow())
    tool.parse_args(["--work-dir", str(repo), "--target", "synth_default", "--baseline", "HEAD~1"])
    seen_work_dirs: list[Path] = []

    def fake_single(target: str, *, baseline: bool = False):
        # Capture the tree the baseline run reads from (the baseline export, not repo).
        seen_work_dirs.append(Path(tool.args.work_dir))
        return SynthMetrics(returncode=0), "baseline output"

    # private: the public `execute` runs Yosys for both refs; only the baseline step, which
    # owns the baseline export, is driven here, with the Yosys run replaced.
    with patch.object(tool, "_execute_target", side_effect=fake_single):
        handle = TargetCatalog.build(repo).select("synth_default", for_flow="synth")
        plans = target_pair_plans_for_handles((handle,), flow="synth")
        tool._target_pairs = plans
        results, short_sha = tool._run_baseline_configs(plans)

    assert not isinstance(results, EndpointOutcome), results.report_text
    assert "synth_default" in results
    assert short_sha  # HEAD~1 resolved to a short sha
    assert (
        seen_work_dirs and seen_work_dirs[0] != repo and not (seen_work_dirs[0] / ".git").exists()
    )
    assert marker.read_text(encoding="utf-8") == before
    assert Path(tool.args.work_dir) == repo
    assert not seen_work_dirs[0].exists()


# booley init: the Sandbox step, with Sandbox Issuance run for real against
# the shared Docker CLI fake of `tests/fake_docker_executable.py`.


@pytest.fixture
def host(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> FakeDocker:
    """An empty host whose Docker holds the Sandbox Image and no container or network."""
    home = empty_host(tmp_path, monkeypatch)
    # Issuance stamps live in a private store: the host's config folder is private.
    auth_token.config_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
    auth_token.config_dir().chmod(0o700)
    auth_token.config_dir().parent.chmod(0o700)
    launcher = home / ".local" / "bin" / ("booley")
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_bytes(b"#!/bin/sh\nexit 0\n")
    launcher.chmod(0o755)
    host_path = os.environ["PATH"]  # Git for `repository()`; the fake shadows any `docker`
    image = sandbox_image(SANDBOX_IMAGE_ID)
    # Outside `tmp_path`: every call rewrites the fake's log and state.
    docker = install_fake_docker(
        tmp_path_factory.mktemp("docker"),
        monkeypatch,
        {"run --rm --entrypoint=python3": (0, "directory")},
        images={SANDBOX_IMAGE_ID: image, project_image_name(tmp_path / "project"): image},
    )
    path = os.pathsep.join((str(launcher.parent), str(docker.path.parent), host_path))
    monkeypatch.setenv("PATH", path)
    return docker


@pytest.fixture
def project(host: FakeDocker, tmp_path: Path) -> Path:
    """A Git checkout with its Booley Directory."""
    root = repository(tmp_path / "project")
    (root / ".booley" / "config").mkdir(parents=True)
    return root


def _sandbox(project: Path, *, check_only: bool = False, **options: Any) -> init_cmd.StepResult:
    """Run ``booley init``'s Sandbox step once and return what it recorded."""
    ctx = init_cmd.InitContext(project_root=project, check_only=check_only, interactive=False)
    # private: `run_init` reaches this step only behind Host Bootstrap, the Sandbox Image
    # and the agent-selection write, reports it only as printed lines, and passes full init's
    # `init_will_create_booley_dir` only on a full run; the two `run_init` tests below
    # drive it whole.
    init_cmd._step_sandbox(ctx, **options)
    return ctx.results[-1]


def _spec(project: Path) -> SandboxSpec:
    return session_issuance.load_issued_record(project).spec


def _binds(project: Path) -> set[str]:
    return {
        f"source={m.source},target={m.target},type=bind{',readonly' if m.readonly else ''}"
        for m in _spec(project).bind_mounts
    }


def _tree(root: Path) -> dict[Path, tuple[bytes, int, int] | None]:
    """Every file (content, mode, mtime) and directory under *root*."""
    tree: dict[Path, tuple[bytes, int, int] | None] = {}
    for path in root.rglob("*"):
        info = path.stat()
        tree[path] = (
            (path.read_bytes(), info.st_mode, info.st_mtime_ns) if path.is_file() else None
        )
    return tree


def test_sandbox_writes_no_spec_file_and_excludes_claude(project: Path, monkeypatch) -> None:
    # Only the host's `booley` launcher and the fake Docker stay on PATH: no Git.
    monkeypatch.setenv("PATH", os.pathsep.join(os.environ["PATH"].split(os.pathsep)[:2]))

    result = _sandbox(project)

    assert (result.status, result.detail) == ("ok", "app=claude")
    assert _spec(project).remote_user == "agent"
    assert not (project / ".devcontainer").exists()
    assert not (project / ".gitignore").exists()
    exclude = (project / ".git" / "info" / "exclude").read_text(encoding="utf-8").split()
    assert "/.claude" in exclude and "/.devcontainer" not in exclude
    assert "/.booley" not in exclude
    assert not (project / ".mcp.json").exists()


def test_spec_mounts_the_setup_pdk_cache_read_only(project: Path) -> None:
    session_issuance.stamp_store().private.ensure_directory()  # the private config chain comes first
    pdk = config_dir() / "pdk" / "nangate45-test"  # where the real cache lives
    pdk.mkdir(parents=True)

    _sandbox(project, nangate_pdk_root=pdk)

    mount = f"source={docker_mount_path(pdk)},target={session_issuance.NANGATE_PDK_TARGET},type=bind,readonly"
    assert mount in _binds(project)


def test_spec_applies_the_host_egress_mode(project: Path) -> None:
    host_config_path().parent.mkdir(parents=True, exist_ok=True)
    host_config_path().write_text(
        '[sandbox]\negress = "unproxied"\n', encoding="utf-8", newline="\n"
    )

    _sandbox(project)

    spec = _spec(project)
    assert spec.network == sandbox_spec.UNPROXIED_NETWORK
    assert spec.env["BOOLEY_EGRESS"] == "unproxied"
    assert "HTTP_PROXY" not in spec.env


def test_mask_paths_become_read_only_empty_binds(project: Path) -> None:
    # Each entry hides its /work view, so a .booley subtree has exactly one mask mount;
    # issuance creates the empty source dir (docker --mount refuses a missing bind source).
    (project / ".booley" / "config" / "booley.toml").write_text(
        '[sandbox]\nmask_paths = ["secret/oracle", ".booley/lanes/b"]\n',
        encoding="utf-8",
        newline="\n",
    )

    _sandbox(project)

    empty = auth_token.config_dir() / "empty-mask"
    assert empty.is_dir() and not any(empty.iterdir())
    source = docker_mount_path(empty)
    masks = {bind for bind in _binds(project) if bind.startswith(f"source={source},")}
    assert masks == {
        f"source={source},target={target},type=bind,readonly"
        for target in ("/work/secret/oracle", "/work/.booley/lanes/b")
    }


def test_invalid_mask_paths_reported_and_ignored(project: Path, capsys) -> None:
    # Whole-knob rejection: a partially applied
    # mask list would leave the user believing a path is hidden.
    (project / ".booley" / "config" / "booley.toml").write_text(
        '[sandbox]\nmask_paths = ["ok/path", "../escape"]\n', encoding="utf-8", newline="\n"
    )

    _sandbox(project)

    out = capsys.readouterr().out
    assert "mask_paths" in out and "no paths will be masked" in out
    assert not any("empty-mask" in mount for mount in _binds(project))


@pytest.mark.parametrize("check_only", [False, True])
def test_tracked_devcontainer_is_issued(project: Path, check_only: bool) -> None:
    (project / ".devcontainer").mkdir()
    (project / ".devcontainer" / "devcontainer.json").write_bytes(b"{}\n")
    git(project, "add", ".devcontainer")

    result = _sandbox(project, check_only=check_only)

    assert result.status == ("warn" if check_only else "ok")
    assert (project / ".devcontainer" / "devcontainer.json").read_bytes() == b"{}\n"


def _remove_spec(project: Path, _docker: FakeDocker) -> None:
    devcontainer_path(project).unlink(missing_ok=True)


def _stale_spec(project: Path, _docker: FakeDocker) -> None:
    path = devcontainer_path(project)
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"{}\n")


def _drop_exclusion(project: Path, _docker: FakeDocker) -> None:
    exclude = project / ".git" / "info" / "exclude"
    exclude.write_bytes(exclude.read_bytes().replace(b"/.claude\n", b""))


def _stopped_runtime(project: Path, docker: FakeDocker) -> None:
    canonical = str(project.resolve())
    labels = {"booley.role": "interactive", "booley.project-id": project_label_id(canonical)}
    mount = {"Type": "bind", "Source": canonical, "Destination": "/work"}
    record = {"Image": SANDBOX_IMAGE_ID, "Running": False, "Labels": labels, "Mounts": [mount]}
    docker.containers[session_runtime.session_container_name(project)] = record


def _orphaned_relay(project: Path, docker: FakeDocker) -> None:
    relay = flexnet_docker.resources_for_session(str(project.resolve()))
    docker.networks[relay.private_network] = {}


def _mutations(calls: list[list[str]]) -> list[list[str]]:
    """Calls that would change Docker state: tags, removals, stops and new containers.

    The Claude spec's image-contract probe creates an inert container and removes it in
    the same inspection; that pair leaves nothing behind.
    """
    changing = {"tag", "rm", "stop", "kill", "create", "start", "connect"}

    def is_create(args: list[str]) -> bool:
        return args[:2] == ["container", "create"] and "/bin/false" in args

    def is_remove(args: list[str]) -> bool:
        return args[:4] == ["container", "rm", "-f", "-v"]

    # Exempt the probe only when every creation has its removal.
    paired = sum(map(is_create, calls)) == sum(map(is_remove, calls))
    return [
        args
        for args in calls
        if (changing & set(args[:2]) or (args[0] == "run" and "--rm" not in args))
        and not (paired and (is_create(args) or is_remove(args)))
    ]


@pytest.mark.parametrize(
    ("issued", "damage", "check_only", "status", "detail"),
    [
        (True, None, False, "current", "current"),
        (True, None, True, "current", "current"),
        (False, None, True, "warn", "specification/issuance"),
        (True, _remove_spec, True, "current", "current"),
        (True, _stale_spec, True, "current", "current"),
        (True, _drop_exclusion, True, "warn", "Git exclusions"),
        (True, _stopped_runtime, True, "warn", "stopped Sandbox resources"),
        (True, _orphaned_relay, True, "warn", "orphaned license relay"),
    ],
    ids=["rerun", "current", "never-issued", "no-spec", "stale", "exclusion", "runtime", "relay"],
)
def test_rerun_reports_pending_work_and_check_only_does_none_of_it(
    host, project, tmp_path, monkeypatch, issued, damage, check_only, status, detail
):
    (project / ".booley" / "config" / "booley.toml").write_bytes(
        b'[sandbox]\nmask_paths = ["secret"]\n'
    )
    if issued:
        _sandbox(project)
    if damage is not None:
        damage(project, host)
    for path in tmp_path.rglob("*"):  # an old timestamp, so any rewrite shows
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
    host.forget_calls()
    before = _tree(tmp_path)
    containers = dict(host.containers)

    result = _sandbox(project, check_only=check_only)

    assert result.status == status and detail in result.detail
    assert _tree(tmp_path) == before
    assert dict(host.containers) == containers
    assert _mutations(host.calls) == []


_NEW_IMAGE_ID = "sha256:" + "b" * 64


def _running_sandbox(project: Path, docker: FakeDocker, *, foreign: bool = False) -> None:
    """Leave this Project's Sandbox running on its issuance, or another Project's container."""
    issuance = session_issuance.load_issued_record(project).issuance
    labels = dict(label.split("=", 1) for label in issuance_labels(issuance))
    labels["booley.role"] = "interactive"
    if foreign:
        labels["booley.project-id"] = "another-project"
    mount = {"Type": "bind", "Source": str(project.resolve()), "Destination": "/work"}
    record = {"Image": issuance.image_id, "Running": True, "Labels": labels, "Mounts": [mount]}
    docker.containers[session_runtime.session_container_name(project)] = record


def _init_sandbox(project: Path, *, check_only: bool, force: bool = False, image: str) -> int:
    """Run ``booley init``'s Sandbox step and summary; return the exit code."""
    ctx = init_cmd.InitContext(
        project_root=project, check_only=check_only, force=force, interactive=False
    )
    # private: `run_init` reaches this step only behind Host Bootstrap and the image chain.
    init_cmd._step_sandbox(ctx, runtime_image_id=image)
    return init_cmd._print_summary(ctx)


@pytest.mark.parametrize("scenario", ["force-new-image", "changed-settings"])
def test_init_leaves_a_running_sandbox_for_session_refresh(host, project, capsys, scenario):
    """Init reissues the spec, keeps the running Sandbox and names the refresh."""
    config = project / ".booley" / "config" / "booley.toml"
    host.images[_NEW_IMAGE_ID] = sandbox_image(_NEW_IMAGE_ID)
    _init_sandbox(project, check_only=False, image=SANDBOX_IMAGE_ID)
    _running_sandbox(project, host)
    _orphaned_relay(project, host)  # a license the Sandbox still uses; refresh removes it
    relay = flexnet_docker.resources_for_session(str(project.resolve())).private_network
    capsys.readouterr()
    if scenario == "changed-settings":
        config.write_bytes(b'[sandbox]\nmask_paths = ["secret"]\n')
    image = _NEW_IMAGE_ID if scenario == "force-new-image" else SANDBOX_IMAGE_ID
    name = session_runtime.session_container_name(project)
    host.forget_calls()

    forced = scenario == "force-new-image"

    assert _init_sandbox(project, check_only=False, force=forced, image=image) == 0

    out = capsys.readouterr().out
    assert name in host.containers and host.containers[name]["Running"]
    assert _mutations(host.calls) == []
    assert "booley session refresh" in out
    assert relay in host.networks and "orphaned license relay" not in out
    assert _init_sandbox(project, check_only=True, image=image) == 1
    out = capsys.readouterr().out
    assert "booley session refresh" in out and "orphaned license relay" not in out

    issuance = session_issuance.load_issued_record(project).issuance
    _running_sandbox(project, host)  # what `booley session refresh` leaves behind
    del host.networks[relay]
    assert host.containers[name]["Image"] == issuance.image_id
    assert _init_sandbox(project, check_only=True, image=image) == 0
    assert "booley session refresh" not in capsys.readouterr().out

    _running_sandbox(project, host, foreign=True)
    assert _init_sandbox(project, check_only=False, image=image) == 2
    assert name in host.containers and _mutations(host.calls) == []


def _current_image(project: Path) -> init_cmd.LifecycleResult:
    from booley.config.sandbox import project_image_name

    return init_cmd.LifecycleResult(
        selected_reference=project_image_name(project),
        selected_id=SANDBOX_IMAGE_ID,
        status=init_cmd.ImageLifecycleStatus.CURRENT,
    )


@pytest.mark.parametrize(
    ("seed", "image", "rc", "verdict"),
    [
        (False, True, 1, "pending or unresolved"),
        (False, False, 2, "failed"),
        (True, None, 2, None),
    ],
    ids=["check-only", "check-only-without-image", "seed-on-a-refused-host"],
)
def test_init_on_a_fresh_checkout_writes_nothing(
    tmp_path, monkeypatch, capsys, seed, image, rc, verdict
):
    """Check-only reports the Sandbox as pending on the Directory; a refused seed stops.

    The seed row keeps the real Host Bootstrap, which refuses this host (a source
    checkout without Docker) before any write.
    """
    empty_host(tmp_path, monkeypatch)
    docker_cli_absent(monkeypatch)
    project = repository(tmp_path / "project")
    if image is not None:
        stub_host_images(monkeypatch, _current_image(project) if image else None)

    assert seed_init(project, seed=seed, check_only=not seed) == rc

    assert [path.name for path in project.iterdir()] == [".git"]
    out = capsys.readouterr().out
    if verdict is not None:
        assert "interactive — Booley Directory would be created first" in out
        assert f"Checked initialization: {verdict}" in out


@pytest.mark.parametrize("check_only", [False, True], ids=["init", "check-only"])
def test_init_skips_sandbox_probes_when_image_step_fails(
    tmp_path, monkeypatch, capsys, check_only
):
    empty_host(tmp_path, monkeypatch)
    err = "docker: Error response from daemon: No such image\n\nRun 'docker run --help'\n"
    docker = install_fake_docker(tmp_path / "docker", monkeypatch, {"run": (125, err)})
    project = repository(tmp_path / "project")
    (project / ".booley" / "config").mkdir(parents=True)
    (project / ".booley" / "config" / "booley.toml").write_bytes(b'[sandbox]\nmemory = "8g"\n')
    stub_host_images(monkeypatch, None)

    assert seed_init(project, seed=False, check_only=check_only, skip_credentials=True) == 2

    out = capsys.readouterr().out
    assert docker.calls == []
    assert "Sandbox not seeded because the Sandbox Image is unavailable" in out
    assert "interactive — Sandbox Image unavailable" in out
    assert "No such image" not in out and "docker run --help" not in out
    assert check_only or (project / ".booley" / "config" / "tests.toml").is_file()


@pytest.mark.parametrize("check_only", [False, True])
@pytest.mark.parametrize("explicit_override", [False, True])
def test_seed_without_project_data_fails_closed(
    host, tmp_path, monkeypatch, capsys, explicit_override, check_only
):
    project = repository(tmp_path / "project")
    booley_dir = BooleyPaths.for_init(project).checkout_dir
    if explicit_override:
        monkeypatch.setenv("BOOLEY_DIR", str(booley_dir))
    monkeypatch.setattr(init_cmd.nangate_pdk, "is_ready", lambda: True)
    monkeypatch.setattr(init_cmd.nangate_pdk, "cache_root", lambda: tmp_path / "pdk")
    stub_host_images(monkeypatch, _current_image(project))

    assert seed_init(project, check_only=check_only, auth="api_key") == 2
    failed = "interactive — " if check_only else "agent_config — Booley Directory missing"
    assert f"✗  {failed}" in capsys.readouterr().out
    assert not booley_dir.exists()
    assert not devcontainer_path(project).exists()


def test_an_unnamed_sandbox_app_is_claude_never_an_installed_cli(project, tmp_path, monkeypatch):
    """booley.toml names no Agent CLI (ADR 0110): an unnamed app is Claude, whatever is installed."""
    PathToolFake.install(tmp_path / "bin", "codex", monkeypatch)

    assert _sandbox(project).detail == "app=claude"


def test_init_reports_removing_an_orphaned_relay_without_a_sandbox(host, project, capsys):
    """The relay of a dropped license is reported as the relay, not as stopped resources."""
    _init_sandbox(project, check_only=False, image=SANDBOX_IMAGE_ID)
    _orphaned_relay(project, host)
    capsys.readouterr()

    assert _init_sandbox(project, check_only=False, image=SANDBOX_IMAGE_ID) == 0

    out = capsys.readouterr().out
    assert "removed orphaned license relay" in out
    assert "reconciled stopped Sandbox resources" not in out
