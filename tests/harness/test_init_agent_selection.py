"""Agent selection and defaulting contract for ``booley init`` and ``--seed``."""

from __future__ import annotations

import argparse
import re
import sys
import warnings
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from booley.audit.diagnostic_results import Severity
from booley.core.booley_dir import BooleyPaths
from booley.harness import init_cmd
from booley.harness.setup import git_repo_policy, readiness
from booley.harness.setup.common import InitContext
from booley.projects import inventory
from booley.runtime.images.image_lifecycle import Diagnostic, ImageCleanup
from booley.runtime.session import session_runtime as sr
from tests.conftest import use_terminal_stdin
from tests.docker_cli_guard import (
    docker_cli_absent,
    docker_cli_answers,
    route_bounded_capture_through_subprocess_run,
)
from tests.fake_docker_executable import install_fake_docker
from tests.git_command_fake import GitCommandFake
from tests.harness.init_agent_support import (
    api_key,
    empty_host,
    login,
    project_config,
    seed_init,
    stub_host_images,
)
from tests.subprocess_budget import run_bounded_child

_SANDBOX_IMAGE = "sha256:" + "f" * 64
_CURRENT = init_cmd.LifecycleResult(
    "booley-sandbox-riscv", _SANDBOX_IMAGE, init_cmd.ImageLifecycleStatus.CURRENT
)


@pytest.fixture(autouse=True)
def _empty_host(tmp_path, monkeypatch):
    """Detection reads the host's credentials: run every test on an empty one."""
    return empty_host(tmp_path, monkeypatch)


def test_initial_line_ending_baseline_does_not_warn_for_uncreated_data(tmp_path):
    ctx = InitContext(project_root=tmp_path)
    with init_cmd.init_booley_dir_scope(tmp_path), warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        # private: the baseline is sampled inside host and Sandbox init before any write,
        # and the warning it must not raise does not reach init's records.
        assert init_cmd._sample_line_ending_baseline(ctx) == {}
    assert caught == []
    assert not BooleyPaths.for_init(tmp_path).checkout_dir.exists()


def test_seed_retains_ancestor_project_resolution(tmp_path, monkeypatch):
    parent_config = project_config(tmp_path, b'[agent]\nprovider = "claude"\n')
    child = tmp_path / "ticket-checkout"
    child.mkdir()
    stub_host_images(monkeypatch)

    seed_init(child, auth="api_key")

    assert parent_config.read_bytes() == b'[agent]\nprovider = "claude"\nauth = "api_key"\n'
    assert not (child / ".booley").exists()


def test_seed_ignores_other_project(tmp_path, monkeypatch):
    other_config = project_config(tmp_path / "other", b'[agent]\nprovider = "codex"\n')
    uninit = tmp_path / "uninit"
    uninit.mkdir()
    stub_host_images(monkeypatch)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.chdir(tmp_path / "other")

    rc = init_cmd.run_init(argparse.Namespace(seed=True, auth=None), uninit)

    assert rc == 2
    assert other_config.read_bytes() == b'[agent]\nprovider = "codex"\n'
    assert not (uninit / ".booley").exists()


@pytest.mark.parametrize("child_guidance", [False, True])
def test_nested_child_run_init_isolates_every_project_write(tmp_path, monkeypatch, child_guidance):
    parent_booley_dir = tmp_path / ".booley"
    parent_config = parent_booley_dir / "config" / "booley.toml"
    parent_config.parent.mkdir(parents=True)
    original = '[agent]\nprovider = "claude"\nauth = "auto"\n\n[interactive]\nidle_timeout_seconds = 600\n'
    parent_config.write_text(original, encoding="utf-8")
    parent_guidance = parent_booley_dir / "config" / "AGENTS.md"
    parent_guidance.write_bytes(b"# Parent Project\r\n")
    child = tmp_path / "child"
    child.mkdir()
    if child_guidance:
        (child / "AGENTS.md").write_bytes(b"# Child Project\n")
    parent_git_config = _initialize_nested_git_repositories(parent_booley_dir, child)
    parent_entries = set(parent_booley_dir.iterdir())
    monkeypatch.setenv("BOOLEY_DIR", str(parent_booley_dir))
    assert BooleyPaths.from_ambient().checkout_dir == parent_booley_dir.resolve()

    sandbox_calls, docker_calls = _stub_nested_init_services(tmp_path, monkeypatch)

    args = argparse.Namespace(seed=False, auth="api_key", skip_credentials=True)
    assert init_cmd.run_init(args, child) == 0

    child_config = child / ".booley" / "config" / "booley.toml"
    content = child_config.read_text(encoding="utf-8")
    assert 'auth = "api_key"' in content
    assert not (child_config.parent / "tickets").exists()
    assert parent_config.read_text(encoding="utf-8") == original
    assert set(parent_booley_dir.iterdir()) == parent_entries
    assert (parent_booley_dir / ".git" / "config").read_bytes() == parent_git_config
    assert parent_guidance.read_bytes() == b"# Parent Project\r\n"
    assert not (child / "CLAUDE.md").exists()
    if child_guidance:
        assert (child / "AGENTS.md").read_bytes() == b"# Child Project\n"
    else:
        assert not (child / "AGENTS.md").exists()
    assert BooleyPaths.from_ambient().checkout_dir == parent_booley_dir.resolve()
    assert docker_calls == [
        ["run", "--rm", "--pull=never", "--entrypoint=git", _SANDBOX_IMAGE, "--version"]
    ]
    assert sandbox_calls == [
        {
            "nangate_pdk_root": tmp_path / "pdk",
            "runtime_image_id": _SANDBOX_IMAGE,
            "init_will_create_booley_dir": True,
            "sandbox_image_available": True,
            "sandbox_image_pending": False,
        }
    ]
    assert str(child.resolve()) in inventory.known_roots()


def _stub_nested_init_services(tmp_path, monkeypatch, image=_CURRENT, *, intents=None):
    """Stand in for the Docker-backed services; return the Sandbox and Docker calls made."""
    stub_host_images(monkeypatch, image, intents=intents)
    sandbox_calls = []
    # private: Sandbox Issuance needs Docker.
    monkeypatch.setattr(
        init_cmd, "_step_sandbox", lambda _ctx, **kwargs: sandbox_calls.append(kwargs)
    )
    # No public entry point reaches these without the host's PDK cache and Docker
    # lifecycle lock, which sit outside Booley's logic under test.
    monkeypatch.setattr(init_cmd.nangate_pdk, "cache_root", lambda: tmp_path / "pdk")

    from booley.runtime import lifecycle_lock
    from booley.runtime.session import issuance_invalidation

    monkeypatch.setattr(lifecycle_lock, "host_lifecycle_lock", lambda _purpose: nullcontext())
    monkeypatch.setattr(
        issuance_invalidation, "shared_recovery_blocks_command", lambda *, read_only: False
    )
    return sandbox_calls, docker_cli_absent(monkeypatch)


def test_full_init_without_a_verified_image_probes_no_git_version(tmp_path, monkeypatch, capsys):
    """A stale Sandbox Image has no verified ID: Sandbox Issuance gets none and Docker is not asked."""
    stale = init_cmd.LifecycleResult(
        "booley-sandbox-riscv", _SANDBOX_IMAGE, init_cmd.ImageLifecycleStatus.STALE
    )
    sandbox_calls, docker_calls = _stub_nested_init_services(tmp_path, monkeypatch, stale)
    args = argparse.Namespace(seed=False, auth="subscription", skip_credentials=True)

    init_cmd.run_init(args, tmp_path)

    assert docker_calls == []
    assert [call["runtime_image_id"] for call in sandbox_calls] == [None]
    assert [call["sandbox_image_available"] for call in sandbox_calls] == [True]
    assert "trackability inspection incomplete" in capsys.readouterr().out


_S, _I = init_cmd.ImageLifecycleStatus, init_cmd.ImageLifecycleIntent
_UNK = "worktree_link_policy — unknown until the Sandbox Image is reconciled"
_FALSE = "worktree_link_policy: would set false"
_G253 = "git version 2.53.0"


@pytest.mark.parametrize(
    ("status", "host_git", "sandbox_answer", "intent", "verdict"),
    [
        pytest.param(
            init_cmd.ImageLifecycleStatus.STALE,
            (2, 53, 0),
            "git version 2.53.0",
            _I.CHECK,
            "worktree_link_policy: unknown until the Sandbox Image is reconciled",
            id="stale-image",
        ),
        pytest.param(
            init_cmd.ImageLifecycleStatus.CURRENT,
            (2, 53, 0),
            "git version 2.47.9",
            _I.CHECK,
            "worktree_link_policy: would set false",
            id="known-old-sandbox-git",
        ),
        pytest.param(
            init_cmd.ImageLifecycleStatus.STALE,
            (2, 47, 9),
            "git version 2.53.0",
            _I.CHECK,
            "worktree_link_policy: would set false",
            id="known-old-host-git",
        ),
        pytest.param(_S.EXTERNAL, (2, 53, 0), _G253, _I.CHECK, _FALSE, id="external-image"),
        pytest.param(None, (2, 53, 0), _G253, _I.ENSURE, _UNK, id="failed-image-init"),
        pytest.param(None, (2, 53, 0), _G253, _I.REFRESH, _UNK, id="failed-image-init-force"),
    ],
)
def test_init_link_policy_requires_a_known_git(
    tmp_path, monkeypatch, capsys, status, host_git, sandbox_answer, intent, verdict
):
    """An unreconciled image's Git is unknown, so init must not downgrade worktree links from it."""
    for command in (("init", "-q"), ("config", "worktree.useRelativePaths", "true")):
        run_bounded_child(["git", *command], cwd=tmp_path, check=True)
    image = status and init_cmd.LifecycleResult("booley-sandbox-riscv", _SANDBOX_IMAGE, status)
    intents: list[object] = []
    _stub_nested_init_services(tmp_path, monkeypatch, image, intents=intents)
    docker_cli_answers(monkeypatch, sandbox_answer)
    # Private seam: the host Git version is the real `git --version`; no run_init input sets it.
    monkeypatch.setattr(git_repo_policy, "_host_git_version", lambda: host_git)
    flags = {"check_only": intent is _I.CHECK, "force": intent is _I.REFRESH}
    args = argparse.Namespace(seed=False, auth="subscription", skip_credentials=True, **flags)

    assert init_cmd.run_init(args, tmp_path) == (1 if intent is _I.CHECK else 2)

    assert intents == [intent]
    output = capsys.readouterr().out
    assert verdict in output
    assert ("docker_image — no Sandbox Image in tests" in output) is (status is None)
    assert "absolute-link fallback" not in output
    assert ("cannot verify" in output) is (intent is not _I.CHECK)
    assert ("would set worktree.useRelativePaths=false" in output) is verdict.endswith(
        "would set false"
    )
    configured = run_bounded_child(
        ["git", "config", "--local", "--get", "worktree.useRelativePaths"],
        cwd=tmp_path,
        check=True,
    )
    assert configured.stdout.strip() == "true"


def _initialize_nested_git_repositories(parent_booley_dir, child):
    """Use real Git so an escaped repair would alter the parent's policy or files."""
    commands = (
        (parent_booley_dir, "init", "-q"),
        (child, "init", "-q"),
        (parent_booley_dir, "config", "core.autocrlf", "true"),
        (parent_booley_dir, "add", "-A"),
        (
            parent_booley_dir,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-qm",
            "parent project",
        ),
    )
    for root, *args in commands:
        run_bounded_child(["git", "-C", str(root), *args], check=True)
    return (parent_booley_dir / ".git" / "config").read_bytes()


_AGENT_GIT = b'[agent]\nprovider = "claude"\n\n[agent.git]\nname = "Expected Developer"\nemail = "developer-identity.invalid"\n'
_TABLE_COMMENTS = (
    b'[agent]\nclis = ["claude", "codex"]\ndefault = "claude"\n\n'
    b'[agent.auth]\n# billing\nclaude = "api_key"  # keep\ncodex = "auto"\n\n[flows]\nx = 1\n'
)
_AUTH_TABLE = b'[agent.auth]\nclaude = "subscription"\ncodex = "api_key"\n'
_API_KEY = {"auth": "api_key"}


@pytest.mark.parametrize(
    ("before", "flags", "after"),
    [
        pytest.param(None, {}, None, id="missing-file"),
        pytest.param(None, _API_KEY, b'[agent]\nauth = "api_key"\n', id="auth-flag-fresh"),
        pytest.param(
            b"# c\n[flows.sim]\nenabled = false\n",
            _API_KEY,
            b'# c\n[flows.sim]\nenabled = false\n\n[agent]\nauth = "api_key"\n',
            id="no-agent-table",
        ),
        pytest.param(
            b'[agent]\nprovider = "claude"\n',
            _API_KEY,
            b'[agent]\nprovider = "claude"\nauth = "api_key"\n',
            id="provider-only",
        ),
        pytest.param(
            b'[agent]\nauth = "subscription"\n',
            {},
            b'[agent]\nauth = "subscription"\n',
            id="auth-kept",
        ),
        pytest.param(
            b"[sandbox]\nenabled = true\n",
            {"auth": "subscription"},
            b"[sandbox]\nenabled = true\n",
            id="subscription-flag-writes-nothing",
        ),
        pytest.param(_AUTH_TABLE, {}, _AUTH_TABLE, id="auth-table-kept"),
        pytest.param(
            b'[agent]\nprovider = "claude"\n\n[sandbox]\nenabled = true\n',
            _API_KEY,
            b'[agent]\nprovider = "claude"\nauth = "api_key"\n\n[sandbox]\nenabled = true\n',
            id="trailing-blank",
        ),
        pytest.param(
            b'[agent]\nprovider = "claude"\n[sandbox]\nenabled = true\n',
            _API_KEY,
            b'[agent]\nprovider = "claude"\nauth = "api_key"\n[sandbox]\nenabled = true\n',
            id="no-blank",
        ),
        pytest.param(
            b'[sandbox]\nenabled = true\n\n[agent]\nprovider = "claude"\n\n',
            _API_KEY,
            b'[sandbox]\nenabled = true\n\n[agent]\nprovider = "claude"\nauth = "api_key"\n\n',
            id="last-table",
        ),
        pytest.param(
            b'[agent]\nprovider = "claude"\nnotes = [\n  ["a", "b"],\n]\n\n[sandbox]\n',
            _API_KEY,
            b'[agent]\nprovider = "claude"\nnotes = [\n  ["a", "b"],\n]\n'
            b'auth = "api_key"\n\n[sandbox]\n',
            id="nested-array",
        ),
        pytest.param(
            b'[agent]\nprovider = "claude"\n\n# sandbox settings\n[sandbox]\nenabled = true\n',
            _API_KEY,
            b'[agent]\nprovider = "claude"\n\n# sandbox settings\nauth = "api_key"\n'
            b"[sandbox]\nenabled = true\n",
            id="comment-before-header",
        ),
        pytest.param(
            b'[agent.git]\nname = "E"\n',
            _API_KEY,
            b'[agent]\nauth = "api_key"\n\n[agent.git]\nname = "E"\n',
            id="agent-git-only",
        ),
        pytest.param(
            _AGENT_GIT,
            _API_KEY,
            _AGENT_GIT.replace(b'"claude"\n\n', b'"claude"\nauth = "api_key"\n\n', 1),
            id="agent-git-identity",
        ),
        pytest.param(
            _TABLE_COMMENTS,
            {},
            _TABLE_COMMENTS.replace(b'codex = "auto"', b'codex = "subscription"'),
            id="auth-table-comments",
        ),
        pytest.param(
            b'[agent]\nauth = "auto"  # billing\ndefault = "claude"\n',
            {},
            b'[agent]\nauth = "subscription"  # billing\ndefault = "claude"\n',
            id="auto-string-comment",
        ),
        pytest.param(
            b'[agent]\ndefault = "claude"\n',
            _API_KEY,
            b'[agent]\ndefault = "claude"\nauth = "api_key"\n',
            id="auth-flag",
        ),
    ],
)
def test_init_records_missing_agent_keys(tmp_path, monkeypatch, before, flags, after):
    """Init writes ``auth`` only for ``--auth api-key`` or a retired ``auto``; every other byte stays.

    A new key lands after the table's last non-blank line (40e468e49); a missing or explicit
    policy is never written, so a recorded ``[agent.auth]`` table is kept as is (ADR 0110); the
    file keeps LF line endings (#609); a retired ``auto`` is replaced in place, keeping its comment.
    """
    config = project_config(tmp_path, before)
    stub_host_images(monkeypatch)

    seed_init(tmp_path, **flags)

    assert (config.read_bytes() if config.exists() else None) == after


@pytest.mark.parametrize(
    ("declared", "flags", "message"),
    [
        pytest.param(
            b'[agent]\nclis = ["claude", "codex"]\ndefault = "claude"\n\n'
            b'[agent.auth]\nclaude = "api_key"\ncodex = "auto"\n',
            {"auth": "subscription"},
            "--auth=subscription conflicts with booley.toml [agent] auth=",
            id="auth-table",
        ),
        pytest.param(
            b'[agent]\nauth = "api_key"\n',
            {"auth": "subscription"},
            "--auth=subscription conflicts with booley.toml [agent] auth='api_key'",
            id="auth-string",
        ),
    ],
)
def test_conflicting_flag_is_refused(tmp_path, monkeypatch, capsys, declared, flags, message):
    """The conflict error names the config key `[agent] auth` and leaves the file alone."""
    config = project_config(tmp_path, declared)
    reached = stub_host_images(monkeypatch)

    seed_init(tmp_path, **flags)

    captured = capsys.readouterr()
    assert message in captured.out + captured.err
    assert config.read_bytes() == declared
    assert reached == []


@pytest.mark.parametrize("check_only", [False, True], ids=["write", "check-only"])
def test_seed_reaches_the_sandbox_step(tmp_path, monkeypatch, capsys, check_only):
    from booley.presentation import colors

    monkeypatch.setattr(colors, "COLORS_ENABLED", False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    stub_host_images(monkeypatch, _CURRENT)
    if not check_only:
        project_config(tmp_path)
    reached = []

    def sandbox_step(_ctx, **_kwargs):
        reached.append((tmp_path / ".booley" / "config" / "booley.toml").exists())

    # private: Sandbox Issuance needs Docker.
    monkeypatch.setattr(init_cmd, "_step_sandbox", sandbox_step)

    seed_init(tmp_path, check_only=check_only)

    out = capsys.readouterr().out
    assert reached == [False]  # nothing to record, so no config is created
    assert not check_only or not (tmp_path / ".booley").exists()
    assert "no [agent] auth to record" in out
    assert check_only or f"Seeding the Sandbox for {tmp_path}\n" in out


@pytest.mark.parametrize("inspection", ["fails", "passes"])
def test_seed_stops_when_existing_guidance_cannot_be_inspected(
    tmp_path, monkeypatch, capsys, inspection
):
    booley_dir = project_config(tmp_path, b'[agent]\ndefault = "claude"\n').parents[1]
    (booley_dir / "config" / "AGENTS.md").write_bytes(b"# Project\n")
    reached = stub_host_images(monkeypatch)
    if inspection == "fails":

        def unreadable(*_args):
            raise OSError("unreadable")

        # No portable file state makes the guidance inspection raise.
        monkeypatch.setattr(init_cmd, "plan_guidance_links", unreadable)

    seed_init(tmp_path, auth="api_key")

    config = (booley_dir / "config" / "booley.toml").read_bytes()
    if inspection == "fails":
        assert "initialization filesystem inspection failed: unreadable" in capsys.readouterr().out
        assert config == b'[agent]\ndefault = "claude"\n'
        assert reached == []
    else:
        assert config == b'[agent]\ndefault = "claude"\nauth = "api_key"\n'
        assert reached == [tmp_path]


_AUTO_CLAUDE = b'[agent.auth]\nclaude = "auto"\n'


def _select_at_terminal(root, monkeypatch, capsys, *answers, body=_AUTO_CLAUDE):
    """Run ``booley init --seed`` at a terminal holding *answers*; return its output."""
    use_terminal_stdin(monkeypatch, *answers)
    project_config(root, body)
    stub_host_images(monkeypatch)
    seed_init(root)
    return capsys.readouterr().out


def _claude_auth(policy: str) -> bytes:
    return b'[agent.auth]\nclaude = "%s"\n' % policy.encode()


@pytest.mark.parametrize(
    ("credentials", "answers", "prompts", "written"),
    [
        pytest.param(("login", "key"), ("",), 1, _claude_auth("subscription"), id="auth-default"),
        pytest.param(
            ("login", "key"), ("api-key",), 1, _claude_auth("api_key"), id="auth-api-key"
        ),
        pytest.param(("login", "key"), (), 1, None, id="auth-aborted"),
        pytest.param(
            ("login", "key"), ("other", "still-other", "nope"), 3, None, id="three-invalid-answers"
        ),
        pytest.param(
            ("login", "key"),
            ("visitor", ""),
            2,
            _claude_auth("subscription"),
            id="auth-visitor-refused",
        ),
        pytest.param(("key",), (), 0, _claude_auth("api_key"), id="single-credential"),
        pytest.param((), (), 0, _claude_auth("subscription"), id="no-credential"),
    ],
)
def test_terminal_prompts_resolve_or_abort(
    tmp_path, monkeypatch, capsys, _empty_host, credentials, answers, prompts, written
):
    if "login" in credentials:
        login(_empty_host, "claude")
    if "key" in credentials:
        api_key(monkeypatch, "claude")

    output = _select_at_terminal(tmp_path, monkeypatch, capsys, *answers)
    asked = re.findall(r"Select agent [^\]]*\]", output)

    assert len(asked) == prompts
    assert all("auth for claude" in prompt for prompt in asked)
    assert not [prompt for prompt in asked if "visitor" in prompt]
    config = tmp_path / ".booley" / "config" / "booley.toml"
    if written is None:
        assert "agent_config — agent selection aborted" in output
        assert config.read_bytes() == _AUTO_CLAUDE
    else:
        assert config.read_bytes() == written
    if written is None and len(answers) == 3:
        assert "agent auth for claude selection aborted after 3 invalid answers" in output


@pytest.mark.parametrize(
    ("body", "credentials", "label"),
    [
        pytest.param(
            b'[agent]\nprovider = "claude"\nauth = "subscription"\n',
            (),
            "claude=subscription,codex=subscription",
            id="retired-key-and-string",
        ),
        pytest.param(
            b'[agent]\nclis = ["claude", "codex"]\ndefault = "claude"\n\n'
            b'[agent.auth]\nclaude = "api_key"\ncodex = "subscription"\n',
            (),
            "claude=api_key,codex=subscription",
            id="per-cli-table",
        ),
        pytest.param(
            b'[agent]\ndefault = "claude"\nauth = "subscription"\n',
            ("key",),
            "claude=subscription,codex=subscription",
            id="auth-with-key",
        ),
    ],
)
def test_recorded_selection_is_kept_without_prompting(
    tmp_path, monkeypatch, capsys, body, credentials, label
):
    """A prompt would abort: the recorded selection is authoritative and not rewritten."""
    if "key" in credentials:
        api_key(monkeypatch, "claude")
    config = tmp_path / ".booley" / "config" / "booley.toml"

    output = _select_at_terminal(tmp_path, monkeypatch, capsys, body=body)

    assert f"agent_config — {label}" in output
    assert config.read_bytes() == body


@pytest.mark.parametrize(
    ("result", "records"),
    [
        pytest.param(
            init_cmd.LifecycleResult(
                "booley-sandbox", _SANDBOX_IMAGE, init_cmd.ImageLifecycleStatus.EXTERNAL
            ),
            [("project_image", "skip", "user-managed image")],
            id="external",
        ),
        pytest.param(
            init_cmd.LifecycleResult(
                "booley-sandbox", _SANDBOX_IMAGE, init_cmd.ImageLifecycleStatus.STALE
            ),
            [("docker_image", "warn", "Sandbox Image provenance is stale")],
            id="stale",
        ),
        pytest.param(
            init_cmd.LifecycleResult(
                "booley-sandbox", _SANDBOX_IMAGE, init_cmd.ImageLifecycleStatus.CURRENT
            ),
            [("docker_image", "current", "current")],
            id="current",
        ),
        pytest.param(
            init_cmd.LifecycleResult(
                "booley-sandbox-riscv",
                _SANDBOX_IMAGE,
                init_cmd.ImageLifecycleStatus.CHANGED,
                cleanup=ImageCleanup(removed=("ghcr.io/boldaxolotl/booley-sandbox-riscv:0.2.5",)),
            ),
            [("docker_image", "ok", "removed obsolete Sandbox Image tags")],
            id="release-tags-removed",
        ),
        pytest.param(
            init_cmd.LifecycleResult(
                "booley-sandbox-riscv",
                _SANDBOX_IMAGE,
                init_cmd.ImageLifecycleStatus.CURRENT,
                cleanup=ImageCleanup(pending=("ghcr.io/boldaxolotl/booley-sandbox-riscv:0.2.5",)),
            ),
            [("docker_image", "warn", "obsolete Sandbox Image tags remain")],
            id="cleanup-pending",
        ),
        pytest.param(
            init_cmd.LifecycleResult(
                "booley-sandbox-riscv",
                _SANDBOX_IMAGE,
                init_cmd.ImageLifecycleStatus.STALE,
                diagnostics=(Diagnostic("stale", "flavor provenance is stale"),),
                cleanup=ImageCleanup(
                    pending=("ghcr.io/boldaxolotl/booley-sandbox-riscv:0.2.5",),
                    retained_required=("ghcr.io/boldaxolotl/booley-sandbox-riscv:0.2.4",),
                ),
            ),
            [
                ("docker_image", "warn", "obsolete Sandbox Image tags remain"),
                ("docker_image", "warn", "obsolete Sandbox Image tags are in use"),
                ("docker_image", "warn", "Sandbox Image provenance is stale"),
            ],
            id="stale-with-cleanup",
        ),
        pytest.param(
            init_cmd.LifecycleResult(
                "booley-sandbox-riscv",
                _SANDBOX_IMAGE,
                init_cmd.ImageLifecycleStatus.CHANGED,
                changed_images=("booley-sandbox-riscv",),
                cleanup=ImageCleanup(removed=("ghcr.io/boldaxolotl/booley-sandbox-riscv:0.2.5",)),
            ),
            [
                ("docker_image", "ok", "removed obsolete Sandbox Image tags"),
                ("docker_image", "ok", "selected booley-sandbox-riscv"),
            ],
            id="rebuilt",
        ),
    ],
)
def test_image_lifecycle_step_records(tmp_path, monkeypatch, result, records):
    monkeypatch.setattr(
        init_cmd.image_lifecycle, "reconcile_planned", lambda *_args, **_kwargs: result
    )
    # A changed image probes live Sandboxes through the real Docker CLI.
    monkeypatch.setattr(sr, "sessions_on_stale_image", lambda _root, _image: [])
    ctx = InitContext(project_root=tmp_path)

    # private: every caller goes on to Sandbox Issuance, which needs Docker.
    init_cmd._step_image_lifecycle(ctx)
    assert [(r.name, r.status, r.detail) for r in ctx.results] == records


def test_unchanged_sandbox_is_recorded_as_current(tmp_path):
    ctx = InitContext(project_root=tmp_path)

    # private: only `_step_sandbox` reports Sandbox changes, after a Sandbox Issuance
    # that needs Docker.
    init_cmd._report_sandbox_changes(ctx, SimpleNamespace(changed=False))

    assert ctx.results[-1] == init_cmd.StepResult("interactive", "current", "current")


_CONFIGURED_PROJECT_HEADER = (
    b'[project]\nname = "demo"\n\n'
    b"[flows.sim]\nenabled = false\n"
    b"[flows.lint]\nenabled = false\n"
    b"[flows.synth]\nenabled = false\n"
    b"[flows.fpga]\nenabled = false\n\n"
)


def _configured_project(tmp_path, agent_toml: bytes):
    project = tmp_path / "project"
    project.mkdir()
    run_bounded_child(["git", "-C", str(project), "init", "-q"], check=True)
    config = project_config(project, _CONFIGURED_PROJECT_HEADER + agent_toml)
    (project / ".booley" / "config" / "AGENTS.md").write_bytes(b"# Project guidance\n")
    return project, config


@pytest.mark.parametrize(
    ("mode", "agent_toml", "expected_snippets"),
    [
        pytest.param(
            "full",
            b'[agent]\nclis = ["codex", "claude"]\ndefault = "codex"\nauth = "auto"\n',
            (
                "booley.toml uses retired [agent] clis, default:",
                "[models]",
                "coverage_analyst",
                "reviewer",
                "then delete [agent] clis, default.",
            ),
            id="full-init-codex-default",
        ),
        pytest.param(
            "check_only",
            b'[agent]\nclis = ["codex"]\n',
            (
                "booley.toml uses retired [agent] clis:",
                "[models]",
                "Checked initialization: failed",
            ),
            id="check-only-clis-without-claude",
        ),
        pytest.param(
            "seed",
            b'[agent]\nprovider = "codex"\n'
            b'[models]\ncoverage_analyst = "gpt-6.1-sol"\nreviewer = "gpt-6.1-sol"\n',
            ("booley.toml uses retired [agent] provider:", "Delete [agent] provider."),
            id="seed-provider-codex-all-pinned",
        ),
    ],
)
def test_init_refuses_retired_agent_cli_keys(
    tmp_path, monkeypatch, capsys, mode, agent_toml, expected_snippets
):
    project, config = _configured_project(tmp_path, agent_toml)
    original = config.read_bytes()
    if mode == "seed":
        reached = stub_host_images(monkeypatch)
        rc = seed_init(project)
        assert reached == []
    else:
        _stub_nested_init_services(tmp_path, monkeypatch)
        args = argparse.Namespace(
            seed=False, check_only=mode == "check_only", auth=None, skip_credentials=True
        )
        rc = init_cmd.run_init(args, project)

    output = capsys.readouterr().out
    assert rc == 2
    for snippet in expected_snippets:
        assert snippet in output
    assert "Booley setup complete" not in output
    assert "this project is ready" not in output
    assert config.read_bytes() == original


def test_init_allows_harmless_retired_agent_keys_and_repairs_auth(tmp_path, monkeypatch, capsys):
    agent_toml = b'[agent]\nclis = ["claude", "codex"]\ndefault = "claude"\nauth = "auto"\n'
    project, config = _configured_project(tmp_path, agent_toml)
    _stub_nested_init_services(tmp_path, monkeypatch)

    rc = init_cmd.run_init(
        argparse.Namespace(seed=False, auth=None, skip_credentials=True), project
    )

    output = capsys.readouterr().out
    assert rc == 0
    assert "Booley setup complete — this project is ready." in output
    updated = config.read_text(encoding="utf-8")
    assert 'clis = ["claude", "codex"]' in updated
    assert 'default = "claude"' in updated
    assert 'auth = "subscription"' in updated


@pytest.mark.parametrize(
    ("status", "probe_stdout", "expected_rc", "expected_policy"),
    [
        pytest.param(
            init_cmd.ImageLifecycleStatus.EXTERNAL,
            "git version 2.53.0\n",
            0,
            "true",
            id="external-capable",
        ),
        pytest.param(
            init_cmd.ImageLifecycleStatus.EXTERNAL, None, 0, "false", id="external-probe-fails"
        ),
        pytest.param(
            init_cmd.ImageLifecycleStatus.EXTERNAL,
            "git version 2.47.9\n",
            0,
            "false",
            id="external-old-git",
        ),
        pytest.param(None, None, 2, "false", id="external-missing"),
    ],
)
def test_external_image_git_probe_reconciles_worktree_policy(
    tmp_path, monkeypatch, status, probe_stdout, expected_rc, expected_policy
):
    """Status.EXTERNAL images are probed without pulling so relative worktrees converge."""
    project = tmp_path / "proj"
    project.mkdir()
    run_bounded_child(["git", "-C", str(project), "init", "-q"], check=True)
    project_config(
        project,
        b'[agent]\nprovider = "claude"\nauth = "api_key"\n\n'
        b'[sandbox]\nimage = "custom/sandbox:v1"\n',
    )
    image = (
        None
        if status is None
        else init_cmd.LifecycleResult("custom/sandbox:v1", _SANDBOX_IMAGE, status)
    )
    sandbox_calls, docker_calls = _stub_nested_init_services(tmp_path, monkeypatch, image)
    if probe_stdout is not None:
        docker_calls = docker_cli_answers(monkeypatch, probe_stdout)
    fake_git = GitCommandFake.install(monkeypatch)
    fake_git.answer("git", "--version", returncode=0, stdout=b"git version 2.53.0\n")
    route_bounded_capture_through_subprocess_run(monkeypatch, readiness)

    args = argparse.Namespace(seed=False, auth="api_key", skip_credentials=True)
    assert init_cmd.run_init(args, project) == expected_rc

    expected_probe = (
        []
        if status is None
        else [["run", "--rm", "--pull=never", "--entrypoint=git", _SANDBOX_IMAGE, "--version"]]
    )
    assert docker_calls == expected_probe
    assert [call["runtime_image_id"] for call in sandbox_calls] == [
        None if status is None else _SANDBOX_IMAGE
    ]
    assert (
        git_repo_policy.read_local_config(project, "worktree.useRelativePaths") == expected_policy
    )

    audit = readiness.ProjectAudit(project, project / ".booley", {}, "")
    if expected_policy == "true":
        report = readiness.inspect_worktree_portability(
            readiness.WorktreePortabilityRequest(audit, None, "custom/sandbox:v1", True)
        )
        assert [f for f in report.findings if f.severity in (Severity.WARN, Severity.FAIL)] == []
    elif status is None:
        install_fake_docker(tmp_path / "docker-bin", monkeypatch, {"": (1, "")})
        report = readiness.inspect_worktree_portability(
            readiness.WorktreePortabilityRequest(audit, "docker", "custom/sandbox:v1", False)
        )
        warns = [f for f in report.findings if f.check_id == "git.worktree-portability"]
        assert warns and all("booley init" not in f.fix for f in warns)
