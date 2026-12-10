"""Migrated runtime diagnostic contracts exercised through owning interfaces."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from tests.booley_checkouts_support import isolate_git, main_project, snapshot
from tests.diagnostic_helpers import _isolate_runtime_files, _issued_runtime_state, _Rec
from tests.fake_docker_executable import install_fake_docker
from tests.harness import test_session_runtime as resolution_fixtures
from tests.sandbox_spec_support import write_hand_written_devcontainer
from tests.sandbox_venue_fake import place
from tests.session_issuance_support import store_issued_spec
from tests.sharing_error_support import hold_opens
from tests.subprocess_budget import run_bounded_child

from booley.config import gateway
from booley.config.agent import AGENT_CLIS, SANDBOX_IMAGE
from booley.config.eda import EdaConfig
from booley.core.host_shell import quote_arg
from booley.eda.provisioning.licensing.flexnet_docker import (
    RelayDockerError,
    resources_for_session,
)
from booley.harness import doctor_shared
from booley.runtime import auth_token, sandbox_spec
from booley.runtime import host_docker as idk
from booley.runtime.images import image_identity, image_inspection, project_image
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.sandbox_spec import BindMount, SandboxSpec
from booley.runtime.session import inspection, license_relay, session_admission, session_runtime
from booley.runtime.session import session_issuance as runtime_spec


@pytest.fixture(autouse=True)
def _isolate_active_inventory(monkeypatch):
    # Existing issuance tests independently inspect retained/stopped resources.
    # Active selection has its own real-inventory regressions below.
    monkeypatch.setattr(session_admission, "running_project_sandboxes", lambda *_a, **_kw: ())


@pytest.fixture(autouse=True)
def _host_side(monkeypatch):
    """Inspect as the host does; in-runtime tests override it."""
    place(monkeypatch, RuntimeLocation.HOST)


fake_docker = resolution_fixtures.fake_docker
project_sandbox_resolution = resolution_fixtures.project_sandbox_resolution
workspace = resolution_fixtures.workspace


def _issuance(root: Path, docker_exe: str | None = "docker"):
    request = inspection.RuntimeInspectionRequest(root, "booley-sandbox", docker_exe)
    return inspection.inspect_runtime(request).issuance


def _messages(report, severity: str) -> list[str]:
    return [item.message for item in report.findings if item.severity == severity]


def _typed(app: str, *, image: str = SANDBOX_IMAGE, clis: tuple[str, ...] = ()) -> SandboxSpec:
    """An issued spec for *app*, recording *clis* (default: both CLIs, as Booley issues)."""
    clis = clis or (() if app == sandbox_spec.APP_NONE else AGENT_CLIS)
    return SandboxSpec(
        image=image, agent_app=app, cli_policies=dict.fromkeys(clis, "subscription")
    )


def _write_spec(root: Path, spec: dict) -> None:
    path = root / ".devcontainer" / "devcontainer.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(spec), encoding="utf-8")


def test_host_doctor_rejects_unissued_session_spec(tmp_path) -> None:
    # The real validator refuses a Project Booley never issued; its reason reaches the FAIL.
    (message,) = _messages(_issuance(tmp_path), "fail")
    assert "host issuance is invalid" in message
    assert "Sandbox issuance was withdrawn" in message


@pytest.fixture
def docker(tmp_path, monkeypatch):
    return install_fake_docker(tmp_path / "docker-bin", monkeypatch, {}, images={})


@pytest.fixture
def live_sandbox(tmp_path, monkeypatch, docker):
    """A running, issued Sandbox `runtime-1` served by the shared Docker fake."""
    issuance, _spec, labels, state = _issued_runtime_state(tmp_path)
    spec = SandboxSpec(
        image=issuance.image,
        network="booley-egress",
        bind_mounts=(BindMount(str(tmp_path), "/work"),),
    )
    # The issuance validator needs a Booley-issued record; the stub hands it back.
    issued = runtime_spec.IssuedSandboxSpec(spec, issuance)
    monkeypatch.setattr(runtime_spec, "validate_issued", lambda _root, **_kw: issued)
    labels["booley.role"] = "interactive"  # the inventory lists Sandboxes by this label
    state.update({"Id": "id-runtime-1", "Name": "/runtime-1", "State": {"Running": True}})
    return SimpleNamespace(
        docker=docker, issuance=issuance, spec=spec, labels=labels, state=state, root=tmp_path
    )


def _live_issuance(live):
    """Publish the Sandbox document as it now stands, then inspect the issuance."""
    state = live.state
    record = {"Image": state["Image"], "Labels": state["Config"]["Labels"]}
    live.docker.containers["runtime-1"] = record
    template = ("{{json", ".}}")  # the whole document, as given: it may lack ``State``
    live.docker.answer("container", "inspect", "runtime-1", *template, stdout=json.dumps(state))
    return _issuance(live.root)


@pytest.mark.parametrize(
    ("drift", "mutate"),
    [
        ("image", lambda s: s.update(Image="sha256:" + "d" * 64)),
        ("workspace-mount", lambda s: s["Mounts"][0].update(Source="/wrong-workspace")),
        ("cap-add", lambda s: s["HostConfig"].update(CapAdd=["SYS_ADMIN"])),
        ("privileged", lambda s: s["HostConfig"].update(Privileged=True)),
        ("host-pid", lambda s: s["HostConfig"].update(PidMode="host")),
        ("host-ipc", lambda s: s["HostConfig"].update(IpcMode="host")),
        ("device", lambda s: s["HostConfig"].update(Devices=[{"PathOnHost": "/dev/kvm"}])),
        (
            "published-port",
            lambda s: s["HostConfig"].update(PortBindings={"22/tcp": [{"HostPort": "2222"}]}),
        ),
        (
            "extra-security-option",
            lambda s: s["HostConfig"]["SecurityOpt"].append("label=disable"),
        ),
        ("unreported-state", lambda s: (s.pop("State"), s["HostConfig"].update(Privileged=True))),
    ],
)
def test_host_doctor_rejects_full_live_runtime_state_drift(live_sandbox, drift, mutate) -> None:
    mutate(live_sandbox.state)
    failures = _messages(_live_issuance(live_sandbox), "fail")
    assert "live Sandbox state differs from current host issuance" in failures, drift


@pytest.mark.parametrize(
    ("exported_url", "drifted"),
    [(None, False), ("https://gw.example.test", False), ("https://other.example.test", True)],
    ids=["unexported", "matching", "different"],
)
def test_host_doctor_compares_only_exported_gateway_variables(
    live_sandbox, monkeypatch, exported_url, drifted
) -> None:
    keys = (gateway.GATEWAY_URL_ENV, gateway.GATEWAY_TOKEN_ENV)
    spec = replace(
        live_sandbox.spec,
        agent_app="codex",
        cli_policies={"codex": gateway.GATEWAY_AUTH},
        forwarded_env_keys=keys,
    )
    issued = runtime_spec.IssuedSandboxSpec(spec, live_sandbox.issuance)
    monkeypatch.setattr(runtime_spec, "validate_issued", lambda _root, **_kw: issued)
    for key in gateway.GATEWAY_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    if exported_url:
        monkeypatch.setenv(gateway.GATEWAY_URL_ENV, exported_url)
        monkeypatch.setenv(gateway.GATEWAY_TOKEN_ENV, "SYNTHETIC")
    config = live_sandbox.state["Config"]
    config["Env"] = [
        *(config.get("Env") or []),
        f"{gateway.GATEWAY_URL_ENV}=https://gw.example.test",
        f"{gateway.GATEWAY_TOKEN_ENV}=SYNTHETIC",
    ]

    failures = _messages(_live_issuance(live_sandbox), "fail")

    assert ("live Sandbox state differs from current host issuance" in failures) is drifted


def test_host_doctor_ignores_a_devcontainers_container_in_drift(live_sandbox) -> None:
    state, root = live_sandbox.state, live_sandbox.root
    state["Image"] = "sha256:" + "d" * 64
    labels = live_sandbox.labels
    labels.update(
        {
            "devcontainer.local_folder": str(root),
            "devcontainer.config_file": str(root / ".devcontainer" / "devcontainer.json"),
        }
    )
    state["Config"]["Labels"] = labels
    report = _live_issuance(live_sandbox)
    assert not _messages(report, "fail")
    assert "no stale live Sandbox resources for this Project" in _messages(report, "pass")
    inventory = next(argv for argv in live_sandbox.docker.calls if argv[:2] == ["ps", "-aq"])
    assert inventory[-2:] == ["--format", '{{.Names}}\t{{.Label "devcontainer.local_folder"}}']


def test_in_runtime_doctor_does_not_require_vivado_for_disabled_fpga(
    tmp_path, monkeypatch
) -> None:
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    _isolate_runtime_files(monkeypatch, tmp_path)
    request = inspection.RuntimeInspectionRequest(
        tmp_path, "image", None, eda={"vivado": EdaConfig("vivado", "host")}, fpga_enabled=False
    )
    report = inspection.inspect_runtime(request).issuance
    assert not _messages(report, "fail")
    assert any(
        "no active host-mounted commercial EDA request" in message
        for message in _messages(report, "pass")
    )


@pytest.fixture
def retained_docker(docker):
    """Docker lists the Project's own state volume and any orphan volumes."""

    def listing(volumes: list[str] | None):
        if volumes is None:
            docker.answer("volume", "ls", code=1, stderr="daemon unavailable")
        else:
            docker.answer("volume", "ls", stdout="".join(f"{v}\n" for v in volumes))

    return listing


def test_retained_resources_skip_without_runtime(tmp_path) -> None:
    report = inspection.inspect_retained_resources(tmp_path, None)
    assert {item.severity for item in report.findings} == {"skip"}


def test_retained_resources_report_nothing_retained(tmp_path, retained_docker) -> None:
    retained_docker([])
    report = inspection.inspect_retained_resources(tmp_path, "docker")
    assert [item.message for item in report.findings] == [
        "no persistent interactive state volumes"
    ]
    assert not hasattr(inspection, "_check_issued_image_keepers")


def test_retained_resources_treat_an_unlistable_volume_inventory_as_empty(
    tmp_path, retained_docker
) -> None:
    retained_docker(None)
    report = inspection.inspect_retained_resources(tmp_path, "docker")
    assert "no persistent interactive state volumes" in _messages(report, "pass")


def test_verbose_doctor_lists_orphan_volumes(tmp_path, retained_docker, capsys) -> None:
    retained_docker(["booley-codex-state-someoldproject"])
    report = inspection.inspect_retained_resources(tmp_path, "docker")
    # Reporter: verbose detail rendering is reachable publicly only through a whole
    # Doctor run over a Project.
    doctor_shared.Reporter.create(verbose=True).diagnostics(report)
    assert "booley-codex-state-someoldproject" in capsys.readouterr().out


def test_tracked_devcontainer_is_not_a_sandbox_failure(tmp_path) -> None:
    _write_spec(tmp_path, {})
    for args in (["init", "-q"], ["add", ".devcontainer"]):
        run_bounded_child(["git", "-C", str(tmp_path), *args], check=True)
    request = inspection.RuntimeInspectionRequest(tmp_path, "booley-sandbox", None)
    assert _messages(inspection.inspect_runtime(request).configuration, "fail") == []


def test_retained_resources_recognize_this_projects_resources(tmp_path, retained_docker) -> None:
    mine = f"booley-claude-state-{sandbox_spec.canonical_project_id(tmp_path)}"
    retained_docker([mine])
    report = inspection.inspect_retained_resources(tmp_path, "docker")
    assert {item.severity for item in report.findings} == {"pass"}
    assert any(mine in message for message in _messages(report, "pass"))


def test_retained_resources_flag_other_projects_as_prunable(tmp_path, retained_docker) -> None:
    mine = f"booley-claude-state-{sandbox_spec.canonical_project_id(tmp_path)}"
    orphans = ["booley-codex-state-someoldproject", "booley-claude-state-anotherproject"]
    retained_docker([mine, *orphans])
    report = inspection.inspect_retained_resources(tmp_path, "docker")
    notes = _messages(report, "note")
    assert len(notes) == 1
    assert "2 interactive state volume(s) from other projects" in notes[0]
    assert "docker volume rm" in notes[0]
    # Verbose Doctor lists these rows after the finding that introduces them.
    assert sorted(detail.message.strip() for detail in report.details) == sorted(orphans)
    assert all(detail.after_finding is not None for detail in report.details)


def _configuration(
    root: Path,
    monkeypatch,
    spec: SandboxSpec | None,
    *,
    image: str | None = None,
    declared_provider: str | None = None,
    declared_clis: tuple[str, ...] | None = None,
    docker_exe: str | None = None,
) -> _Rec:
    """Inspect the issued *spec*, with that same spec standing in for what init would issue.

    The preconditions tested here (image, provider, CLI set) run before it is consulted.
    """
    # Isolate from the developer machine's own `booley auth` store, which the
    # credential-policy precondition reads.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root / "xdg-isolated"))
    if spec is not None:
        store_issued_spec(root, spec)
    # idk.image_id resolves the image through Docker, which these Docker-less cases lack;
    # the tag itself stands in for its ID.
    monkeypatch.setattr(idk, "image_id", lambda image: image)
    rec = _Rec()
    request = inspection.RuntimeInspectionRequest(
        root,
        image or SANDBOX_IMAGE,
        docker_exe,
        declared_provider=declared_provider,
        **({"declared_clis": declared_clis} if declared_clis else {}),
        expected_spec=lambda _image: sandbox_spec.comparable(
            runtime_spec.load_issued_record(root).spec
        ),
    )
    rec.d(inspection.inspect_runtime(request).configuration)
    return rec


_CUSTOM_IMAGE = "openc910-booley-sandbox:latest"
_OLD_ID = "sha256:" + "a" * 64


def test_image_comparison_uses_shared_dispatch(tmp_path, monkeypatch, docker):
    # No bare `docker` can be found: every recorded call went through the named executable.
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    spec = _typed(sandbox_spec.APP_CLAUDE, image=_OLD_ID)
    rec = _configuration(
        tmp_path, monkeypatch, spec, image="configured", docker_exe=str(docker.path)
    )
    inspected = [
        ["image", "inspect", i, "--format", "{{json .}}"] for i in (_OLD_ID, "configured")
    ]
    assert docker.calls == inspected
    assert not any(level == "warn" for level, _ in rec.events)


@pytest.mark.parametrize(
    ("spec", "kwargs"),
    [
        pytest.param(_typed(sandbox_spec.APP_CLAUDE), {}, id="fresh-or-undeclared-provider"),
        pytest.param(
            _typed(sandbox_spec.APP_CLAUDE, image=_CUSTOM_IMAGE),
            {"image": _CUSTOM_IMAGE},
            id="matching-custom-image",
        ),
        pytest.param(
            _typed(sandbox_spec.APP_CODEX),
            {"declared_provider": sandbox_spec.APP_CODEX},
            id="app-matches-declared-provider",
        ),
    ],
)
def test_current_spec_passes(tmp_path, monkeypatch, spec, kwargs):
    assert _configuration(tmp_path, monkeypatch, spec, **kwargs).kinds() == {"pass"}


def test_image_drift_warns_not_fails(tmp_path, monkeypatch):
    # Spec frozen on the base image while [sandbox].image now names a custom
    # project image (extra toolchain) — the openc910/Xuantie blocker shape.
    rec = _configuration(
        tmp_path, monkeypatch, _typed(sandbox_spec.APP_CLAUDE), image=_CUSTOM_IMAGE
    )
    assert rec.fails() == []
    assert any(
        lvl == "warn" and _CUSTOM_IMAGE in m and "booley session refresh" in m
        for lvl, m in rec.events
    )


def test_immutable_image_pin_is_not_stale_when_resolution_unavailable(tmp_path, monkeypatch):
    # Inside an issued Sandbox Docker is intentionally absent. The
    # spec is already pinned to an immutable ID, but the configured tag
    # cannot be resolved there; string-comparing the ID to the tag would be
    # a false stale-image warning.
    # The comparison needs a Docker image store; only its verdict matters here.
    monkeypatch.setattr(
        image_inspection,
        "compare_issued_selection",
        lambda *_args, **_kwargs: image_identity.Comparison(image_identity.Status.UNKNOWN),
    )
    managed = project_image.project_image_name(tmp_path)
    spec = _typed(sandbox_spec.APP_CLAUDE, image=_OLD_ID)
    rec = _configuration(tmp_path, monkeypatch, spec, image=managed)
    assert rec.fails() == []
    assert not any(level == "warn" for level, _ in rec.events)
    assert any(
        level == "note" and "`booley host doctor` is authoritative" in message
        for level, message in rec.events
    )


def test_same_source_immutable_image_tag_move_passes(tmp_path, monkeypatch):
    # The comparison needs a Docker image store; only its verdict matters here.
    monkeypatch.setattr(
        image_inspection,
        "compare_issued_selection",
        lambda *_args, **_kwargs: image_identity.Comparison(image_identity.Status.MATCH),
    )
    managed = project_image.project_image_name(tmp_path)
    spec = _typed(sandbox_spec.APP_CLAUDE, image=_OLD_ID)
    rec = _configuration(tmp_path, monkeypatch, spec, image=managed)
    assert rec.fails() == []
    assert not any(level == "warn" for level, _message in rec.events)


@pytest.mark.parametrize(
    ("comparator", "image"),
    [("compare_issued_selection", "managed"), ("compare_issued_reference", "custom-sandbox")],
)
def test_changed_image_warns_stale(tmp_path, monkeypatch, comparator, image):
    mismatch = image_identity.Comparison(image_identity.Status.MISMATCH)
    # image_inspection's comparators are patched because they need a live Docker image store; only
    # the one the image kind selects answers MISMATCH, so a swapped dispatch finds no warn.
    monkeypatch.setattr(image_inspection, comparator, lambda *_a, **_kw: mismatch)
    selected = project_image.project_image_name(tmp_path) if image == "managed" else image
    spec = _typed(sandbox_spec.APP_CLAUDE, image=_OLD_ID)
    rec = _configuration(tmp_path, monkeypatch, spec, image=selected)
    assert any(level == "warn" and "stale" in message for level, message in rec.events), comparator


def test_agent_app_drift_fails(tmp_path, monkeypatch):
    # The picorv32 shape, hit live 2026-07-27: the project switched to
    # `[agent] provider = "codex"` long after seeding, so the issued spec
    # still said claude. incontainer_register then wrote the Booley MCP
    # entry into ~/.claude.json while the Codex session — the only agent
    # actually running — saw no Booley MCP tools at all.
    rec = _configuration(
        tmp_path,
        monkeypatch,
        _typed(sandbox_spec.APP_CLAUDE),
        declared_provider=sandbox_spec.APP_CODEX,
    )
    assert rec.fails() and all("BOOLEY_AGENT_APP" in m and "codex" in m for m in rec.fails())
    assert not any(lvl == "warn" for lvl, _ in rec.events)


@pytest.mark.parametrize(
    ("app", "fragments", "clis"),
    [
        pytest.param(
            sandbox_spec.APP_CLAUDE,
            ["['claude']", "['claude', 'codex']"],
            ("claude",),
            id="other-cli-set",
        ),
        pytest.param(sandbox_spec.APP_NONE, ["BOOLEY_AGENT_APP 'none'"], (), id="none-spec"),
    ],
)
def test_cli_record_failures_name_the_problem(tmp_path, monkeypatch, app, fragments, clis):
    rec = _configuration(
        tmp_path,
        monkeypatch,
        _typed(app, clis=clis),
        declared_provider="claude",
        declared_clis=("claude", "codex"),
    )
    assert any(all(fragment in m for fragment in fragments) for m in rec.fails())
    assert not any(lvl == "warn" for lvl, _ in rec.events)


def _hand_written_failures(root: Path, monkeypatch, spec: dict) -> list[str]:
    """Configuration failures for *spec* as a Sandbox Booley did not create ships it."""
    place(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)
    write_hand_written_devcontainer(root, spec)
    request = inspection.RuntimeInspectionRequest(
        root, SANDBOX_IMAGE, None, declared_provider="claude"
    )
    return _messages(inspection.inspect_runtime(request).configuration, "fail")


def test_hand_written_malformed_cli_record_fails(tmp_path, monkeypatch):
    spec = {
        "image": SANDBOX_IMAGE,
        "remoteEnv": {
            "BOOLEY_AGENT_APP": "claude",
            "BOOLEY_AGENT_CLIS": "claude=subscription,bogus=subscription",
        },
    }

    (failure,) = _hand_written_failures(tmp_path, monkeypatch, spec)

    assert "record is malformed" in failure


def test_handwritten_spec_primary_auth_auto_is_not_malformed(tmp_path, monkeypatch):
    # A hand-written spec has no issued record: ``BOOLEY_PRIMARY_AUTH=auto`` is the
    # env-only visitor mode, never a retired record.
    spec = {
        "image": SANDBOX_IMAGE,
        "remoteEnv": {"BOOLEY_AGENT_APP": "claude", "BOOLEY_PRIMARY_AUTH": "auto"},
    }
    assert sandbox_spec.spec_cli_policies(spec) == {"claude": auth_token.VISITOR_AUTH}

    failures = _hand_written_failures(tmp_path, monkeypatch, spec)

    assert not [m for m in failures if "malformed" in m]


def test_hand_written_sandbox_inspects_only_its_listed_clis(tmp_path, monkeypatch):
    # Codex's unusable key does not matter to a Sandbox that seeds Claude only.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-isolated"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "SYNTHETIC OPENAI")
    (tmp_path / ".booley").mkdir()
    (tmp_path / ".booley" / "booley.toml").write_bytes(
        b'[agent]\nclis = ["claude"]\nauth = "api_key"\n'
    )
    spec = {
        "image": SANDBOX_IMAGE,
        "remoteEnv": {"BOOLEY_AGENT_APP": "claude", "BOOLEY_AGENT_CLIS": "claude=api_key"},
    }

    failures = _hand_written_failures(tmp_path, monkeypatch, spec)

    assert not any("credential policy or seed could not be inspected" in m for m in failures)


def test_spec_for_allowed_cli_set_raises_no_cli_set_failure(tmp_path, monkeypatch):
    # Either listed CLI may be the registered one: the Sandbox seeds both. (The
    # rebuild uses the [agent] default, so a non-default app is drift, not a FAIL.)
    clis = ("claude", "codex")
    spec = _typed(sandbox_spec.APP_CODEX, clis=clis)
    rec = _configuration(
        tmp_path, monkeypatch, spec, declared_provider="claude", declared_clis=clis
    )
    assert rec.fails() == []


@pytest.mark.parametrize(
    ("declared", "fails"),
    [(("claude",), False), (("claude", "codex"), True)],
    ids=["as-issued-then", "clis-changed-since"],
)
def test_pre_change_one_cli_record_passes_only_while_it_matches_clis(
    tmp_path, monkeypatch, declared, fails
):
    # A record issued before every Sandbox offered both CLIs listed [agent] clis;
    # its next start reissues it, so Doctor accepts it only while clis still match.
    spec = _typed(sandbox_spec.APP_CLAUDE, clis=("claude",))
    rec = _configuration(
        tmp_path, monkeypatch, spec, declared_provider="claude", declared_clis=declared
    )
    assert any("Agent CLIs ['claude']" in m for m in rec.fails()) is fails


def test_missing_spec_warns_run_init(tmp_path, monkeypatch):
    rec = _configuration(tmp_path, monkeypatch, None)
    assert any("no issued Sandbox spec" in m for _, m in rec.events)


def _resolved_issuance(fixture, workspace):
    """Inspect the host issuance the shared Project Sandbox resolution fixture describes."""
    # The fixture's issuance is a bare namespace; the public path also reads its image.
    fixture.issuance.image = fixture.spec.image
    return _issuance_for(workspace, fixture.spec.image)


def _issuance_for(root: Path, image: str):
    request = inspection.RuntimeInspectionRequest(root, image, "docker")
    return inspection.inspect_runtime(request).issuance


def _duplicate_editor(fixture) -> None:
    other = json.loads(json.dumps(fixture.state))
    other["Id"], other["Name"] = "b" * 64, "/second-editor"
    resolution_fixtures._place(fixture.fake, "second-editor", other)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        pytest.param(lambda f: None, None, id="none"),
        pytest.param(_duplicate_editor, "multiple running Sandboxes", id="duplicate"),
        pytest.param(
            lambda f: f.state["Config"].update(User="root"),
            "active Sandbox differs from current host issuance",
            id="user-root",
        ),
        pytest.param(
            lambda f: f.state["Config"]["Labels"].pop("booley.project-id"),
            "identity disagrees",
            id="no-project-id",
        ),
    ],
)
def test_host_inspection_resolves_project_sandbox(
    workspace, project_sandbox_resolution, change, expected
):
    fixture = project_sandbox_resolution
    change(fixture)
    fixture.place()
    messages = _messages(_resolved_issuance(fixture, workspace), "fail")
    if expected is None:
        assert not any(
            "multiple running" in m or "differs" in m or "identity" in m for m in messages
        )
    else:
        assert any(expected in message for message in messages)


def test_inspection_selects_drift_remedy_once(tmp_path, monkeypatch):
    remedy = Mock(return_value="run `booley session refresh` on the host")
    # The public report shows the remedy text, not how often it was chosen.
    monkeypatch.setattr(session_runtime, "sandbox_remedy", remedy)
    # Nothing issued: the configuration warns and the issuance fails, both with the remedy.
    request = inspection.RuntimeInspectionRequest(tmp_path, "booley-sandbox", None)
    result = inspection.inspect_runtime(request)
    findings = result.configuration.findings + result.issuance.findings
    assert len(findings) == 2
    for item in findings:
        assert f"{item.message} {item.fix}".count("booley session refresh") == 1
    remedy.assert_called_once_with(tmp_path, checkout=None)


def test_hand_written_spec_sharing_error_is_retried(tmp_path, monkeypatch):
    place(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)
    _write_spec(tmp_path, {})
    spec = tmp_path / ".devcontainer" / "devcontainer.json"
    opens = hold_opens(monkeypatch, {spec: 1})
    request = inspection.RuntimeInspectionRequest(tmp_path, "booley-sandbox", None)

    findings = inspection.inspect_runtime(request).configuration.findings

    assert opens[spec] == 2
    assert not any("does not parse" in item.message for item in findings)


_RELAY_REPAIR = "run `booley session down`, then `booley session up --rebuild` on the host"


@pytest.mark.parametrize("case", ["missing", "differs"])
def test_relay_repair_names_owner_workflow(live_sandbox, monkeypatch, case):
    root, docker = live_sandbox.root, live_sandbox.docker
    issuance = replace(live_sandbox.issuance, relay_image_id="sha256:relay")
    profile = SimpleNamespace(
        server_ipv4="10.0.0.1", server_hostid="h", lmgrd_port=1, vendor_port=2
    )
    issued = runtime_spec.IssuedSandboxSpec(SandboxSpec(image=issuance.image), issuance)
    monkeypatch.setattr(runtime_spec, "validate_issued", lambda _root, **_kw: issued)
    # A licensed Sandbox needs a host EDA License Profile and a live relay that Docker validates.
    monkeypatch.setattr(runtime_spec, "requested_license", lambda _root: profile)

    def differs(*_args, **_kwargs) -> None:
        raise RelayDockerError("labels differ")

    # Only the report of a refused topology is under test, not what Docker refuses.
    monkeypatch.setattr(license_relay, "validate", differs)
    if case == "differs":
        docker.networks[resources_for_session(str(root.resolve())).private_network] = {}

    (failure,) = [i for i in _live_issuance(live_sandbox).findings if "relay" in i.message]
    assert failure.fix == _RELAY_REPAIR


@pytest.mark.parametrize("record", [None, "{"], ids=["missing", "corrupt"])
def test_spec_remedies_name_the_main_checkout_from_a_linked_worktree(
    tmp_path, monkeypatch, record
) -> None:
    isolate_git(tmp_path, monkeypatch)
    main = main_project(tmp_path)
    if record is not None:
        store_issued_spec(main, SandboxSpec(image="booley-sandbox"))
        runtime_spec.stamp_path(main).write_text(record, encoding="utf-8")
    request = inspection.RuntimeInspectionRequest(
        main, "booley-sandbox", None, checkout=snapshot(main)
    )

    [finding] = inspection.inspect_runtime(request).configuration.findings

    init = f"booley init --project {quote_arg(str(main.resolve()))}"
    assert f"no issued Sandbox spec - run `{init}` (or `--seed`)" in finding.message
    assert "`booley init`" not in finding.message
    # A never-issued Project is not told its issuance was withdrawn; a corrupt record says so.
    assert "withdrawn" not in finding.message
    assert ("stamp is corrupt" in finding.message) is (record is not None)


def test_inspection_ignores_ambiguous_host_claude_config_under_subscription(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    (home / ".claude.json").write_bytes(json.dumps({"primaryApiKey": "SYNTHETIC"}).encode())
    project = tmp_path / "proj"
    (project / ".booley").mkdir(parents=True)
    toml = project / ".booley" / "booley.toml"
    toml.write_bytes(b'[agent]\nclis = ["claude"]\n')
    store_issued_spec(project, _typed("claude", image="booley-sandbox"))

    request = inspection.RuntimeInspectionRequest(
        project, "booley-sandbox", None, booley_dir=project / ".booley"
    )
    monkeypatch.setattr(idk, "image_id", lambda image: image)  # boundary: Docker image lookup
    failures = _messages(inspection.inspect_runtime(request).configuration, "fail")
    assert not any("credential policy or seed could not be inspected" in msg for msg in failures)


def test_inspection_plans_every_agent_cli_as_issuance_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-isolated"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    project = tmp_path / "proj"
    (project / ".booley").mkdir(parents=True)
    toml = b'[agent]\nclis = ["claude"]\nauth = "api_key"\n'
    (project / ".booley" / "booley.toml").write_bytes(toml)
    store_issued_spec(project, _typed("claude", image="booley-sandbox"))
    monkeypatch.setattr(idk, "image_id", lambda image: image)  # boundary: Docker image lookup
    request = inspection.RuntimeInspectionRequest(
        project, "booley-sandbox", None, booley_dir=project / ".booley"
    )

    def unusable() -> bool:
        failures = _messages(inspection.inspect_runtime(request).configuration, "fail")
        return any("credential policy or seed could not be inspected" in m for m in failures)

    # Codex bills the string ``api_key`` too, though ``clis`` lists Claude only.
    monkeypatch.setenv("OPENAI_API_KEY", "SYNTHETIC OPENAI")
    assert unusable()
    monkeypatch.setenv("OPENAI_API_KEY", "SYNTHETIC_OPENAI")
    assert not unusable()
