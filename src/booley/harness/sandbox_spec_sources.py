"""The current Sandbox spec sources.

Project Initialization, Sandbox refresh and Doctor build the Sandbox spec from them,
through :func:`current_sandbox_spec_sources`.
"""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from booley.audit.resource_policy import memory_swap_limit
from booley.config.agent import AGENT_CLIS, SandboxConfig, parse_agent_section
from booley.config.gateway import GATEWAY_AUTH, GatewayConfigError, gateway_forwarded_keys
from booley.core.boundary import as_dict, as_str_list
from booley.core.config_paths import resolve_toml
from booley.harness import nangate_pdk
from booley.harness.setup.common import err
from booley.runtime import auth_token
from booley.runtime import devcontainer as dc
from booley.runtime import project_image as pi
from booley.runtime.checkout_role import is_booley_qa_skill_path
from booley.runtime.paths import skills_dir
from booley.runtime.platform_paths import docker_mount_path
from booley.runtime.session_issuance import (
    RuntimeSpecError,
    SessionSpecInputs,
    authorized_project_data_source,
)
from booley.runtime.timefmt import detect_host_timezone

NANGATE_PDK_NOT_REQUESTED = object()


def _load_sandbox_config(toml_path: Path) -> dict:
    """Read the ``[sandbox]`` table from booley.toml, or {} if unreadable."""
    if toml_path.is_file():
        try:
            with toml_path.open("rb") as f:
                return tomllib.load(f).get("sandbox", {}) or {}
        except (OSError, tomllib.TOMLDecodeError):
            return {}
    return {}


def _project_sandbox_config(
    project_root: Path, project_data_source: Path | None = None
) -> SandboxConfig:
    """Return the project's parsed ``[sandbox]`` table (defaults when absent).

    Parsed through ``_parse_sandbox_config`` so legacy tier tables /
    ``memory_tiers`` keys get their retirement warning here too.
    """
    from booley.config.agent import _parse_sandbox_config

    toml_path = resolve_toml(project_data_source or authorized_project_data_source(project_root))
    if not toml_path.is_file():
        return SandboxConfig()
    try:
        with toml_path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return SandboxConfig()
    return _parse_sandbox_config(data)


def _project_mask_paths(project_root: Path, project_data_source: Path | None = None) -> list[str]:
    """Validated ``[sandbox].mask_paths`` — workspace subtrees to hide.

    Workspace-root-relative POSIX paths the Sandbox must NOT see
    (oracle artifacts, competing lanes, private notes): each becomes a
    read-only bind of an always-empty host dir over the path's container view
    (both views, for a ``.booley/`` subtree — see
    :func:`booley.runtime.devcontainer._mask_mounts`). An invalid knob is
    reported and ignored AS A WHOLE. A partially applied mask list would leave
    the user believing a path is
    hidden when it is not, which is worse than masking nothing loudly.
    """
    toml_path = resolve_toml(project_data_source or authorized_project_data_source(project_root))
    raw = _load_sandbox_config(toml_path).get("mask_paths")
    error = dc.mask_paths_error(raw)
    if error:
        err(f"{error} — no paths will be masked from the container")
        return []
    return list(raw or [])


def mask_source_dir() -> Path:
    """Host path of the always-empty dir ``mask_paths`` binds over targets.

    Lives under Booley's per-user config dir (beside the ``booley auth``
    store) so it is host-global, never inside a workspace, and can never
    accumulate content of its own. Pure path math — ``init_cmd._step_sandbox``
    mkdirs it right before writing the spec, because docker's ``--mount``
    (unlike ``-v``) refuses a missing bind source at container create.
    """
    return auth_token.config_dir() / "empty-mask"


def _select_agent_app(project_root: Path, project_data_source: Path | None = None) -> str:
    """Return the project's declared agent app, never one inferred from the host."""
    config_path = resolve_toml(project_data_source or authorized_project_data_source(project_root))
    if config_path.is_file():
        import tomllib

        # `_credential_plans` read this file first, so an unreadable or malformed one
        # has already stopped the step.
        with config_path.open("rb") as config_file:
            config = tomllib.load(config_file)
        agent = config.get("agent", {})
        provider = parse_agent_section(agent if isinstance(agent, dict) else {}).default
        if provider in AGENT_CLIS:
            return provider
    return dc.APP_NONE


def _resolve_host_skills_sources(
    project_root: Path, project_data_source: Path | None = None
) -> list[tuple[str, str]]:
    """Return ``(name, docker_source)`` pairs for the user's HOST agent skills.

    Gated on ``[sandbox] mount_host_skills``. Scans the two host skill dirs an
    agent app reads — ``~/.claude/skills`` (Claude) and ``~/.agents/skills``
    (Codex) — and, for every entry that resolves to a real skill directory
    (has a ``SKILL.md``), returns its REAL path for a read-only bind. Symlinks
    are resolved on the host here precisely because the container never mounts
    their targets: binding ``~/.claude/skills`` (all symlinks in a typical
    install) verbatim would dangle every entry.

    Booley's own built-ins are excluded two ways — by name and by resolved
    path under the packaged skills dir — so the in-image copy is never shadowed
    by a stale host symlink, and the container's built-ins always win. Entries
    are de-duplicated by skill name (first dir scanned wins) and by real path.
    """
    raw = _load_sandbox_config(
        resolve_toml(project_data_source or authorized_project_data_source(project_root))
    )
    if not bool(raw.get("mount_host_skills", False)):
        return []

    home = Path.home()
    builtin_dir = skills_dir().resolve() if skills_dir().is_dir() else None
    builtin_names = {d.name for d in skills_dir().iterdir()} if builtin_dir else set()

    pairs: list[tuple[str, str]] = []
    seen_names: set[str] = set(builtin_names)
    seen_paths: set[Path] = set()
    # Claude's dir first, then Codex's — a name in both resolves to Claude's copy.
    for skills_dir_host in (home / ".claude" / "skills", home / ".agents" / "skills"):
        if not skills_dir_host.is_dir():
            continue
        for entry in sorted(skills_dir_host.iterdir()):
            if entry.name in seen_names:
                continue
            try:
                real = entry.resolve(strict=True)  # follows symlinks; skips dangling
            except (OSError, RuntimeError):
                continue
            if not real.is_dir() or not (real / "SKILL.md").is_file():
                continue
            # A host link into the packaged skills dir is a built-in already baked
            # into the image — never re-mount it from the host.
            if builtin_dir and (real == builtin_dir or builtin_dir in real.parents):
                continue
            if is_booley_qa_skill_path(real):
                continue
            if real in seen_paths:
                continue
            seen_names.add(entry.name)
            seen_paths.add(real)
            pairs.append((entry.name, docker_mount_path(real)))
    return pairs


@dataclass(frozen=True, slots=True)
class SandboxSpecSources:
    project_root: Path
    app: str
    nangate_pdk_root: Path | object
    runtime_image_id: str | None
    credential_plans: tuple[auth_token.CredentialPlan, ...]
    host_skills: tuple[tuple[str, str], ...]
    mask_paths: tuple[str, ...]
    project_data_source: Path
    memory: str
    memory_swap: str
    timezone: str
    legacy_subscription_clis: frozenset[str] = frozenset()

    def build(self, inputs: SessionSpecInputs) -> dict:
        if inputs.project_data_source != self.project_data_source:
            raise RuntimeError(
                "authorized Booley Directory changed during specification preparation"
            )
        trusted_eda_mounts = list(inputs.trusted_eda_mounts)
        if isinstance(self.nangate_pdk_root, Path):
            trusted_eda_mounts.append(
                (docker_mount_path(self.nangate_pdk_root), nangate_pdk.CONTAINER_ROOT)
            )
        return dc.build_devcontainer_spec(
            self.app,
            cli_seeds=[_cli_seeds(plan) for plan in self.credential_plans],
            image=self.runtime_image_id or pi.project_sandbox_image(self.project_root),
            booley_dir_source=docker_mount_path(inputs.project_data_source),
            project_id=dc.canonical_project_id(self.project_root),
            mcp_start_command=dc.mcp_post_start_command(),
            memory=self.memory,
            memory_swap=self.memory_swap,
            host_skills=list(self.host_skills),
            trusted_eda_mounts=trusted_eda_mounts,
            protected_devcontainer_source=docker_mount_path(
                self.project_root.resolve() / ".devcontainer"
            ),
            fixed_container_env=dict(inputs.fixed_container_environment) or None,
            mask_paths=list(self.mask_paths),
            mask_source=docker_mount_path(mask_source_dir()) if self.mask_paths else "",
            local_timezone=self.timezone,
            egress=inputs.egress,
            legacy_clis=self.legacy_subscription_clis,
        )


def _legacy_subscription_clis(project_root: Path) -> frozenset[str]:
    """The CLIs whose on-disk spec mounts the pre-shared ``-subscription`` state volume.

    A missing, unreadable or non-JSON spec has none.
    """
    try:
        spec = json.loads(dc.devcontainer_path(project_root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return frozenset()
    mounts = as_str_list((as_dict(spec, default={}) or {}).get("mounts"))
    return dc.legacy_subscription_clis(mounts, dc.canonical_project_id(project_root))


def _cli_seeds(plan: auth_token.CredentialPlan) -> dc.CliSeeds:
    """The docker-path sources behind one Agent CLI's credential plan."""

    def source(path: Path | None) -> str | None:
        return docker_mount_path(path) if path else None

    return dc.CliSeeds(
        plan,
        login_source=source(plan.subscription_seed),
        token_source=source(plan.token_seed),
        config_source=source(plan.config_seed),
        gateway_env=_gateway_env_keys(plan),
    )


def _gateway_env_keys(plan: auth_token.CredentialPlan) -> tuple[str, ...]:
    """The host gateway variables a Codex-on-the-gateway plan forwards; none otherwise."""
    if plan.app != "codex" or plan.policy != GATEWAY_AUTH:
        return ()
    try:
        return gateway_forwarded_keys(os.environ)
    except GatewayConfigError as exc:
        raise RuntimeSpecError(
            f"Codex uses the gateway: {exc}; export the gateway settings before issuing the Sandbox"
        ) from exc


def _credential_plans(
    app: str, project_root: Path, source: Path
) -> tuple[auth_token.CredentialPlan, ...]:
    """One plan per Agent CLI the Project allows, each under its own ``[agent.auth]`` policy.

    ``none`` gets its single plan under the default policy, which only carries that
    policy into the spec. A CLI whose host credentials conflict with its policy
    (for example an ambiguous ``~/.claude.json``) fails the whole issuance, naming it.
    """
    from booley.config.agent import project_credential_policies

    found = project_credential_policies(project_root, booley_dir=source, selected=app)
    if app in auth_token.CREDENTIALS and app not in found.clis:
        raise RuntimeSpecError(
            f"{app} is not in [agent] clis {list(found.clis)}; add it there or choose a listed CLI"
        )
    # ``none`` seeds nothing, so its single plan only carries the default policy.
    clis = found.clis if app in found.clis else (app,)
    plans = []
    for cli in clis:
        policy = found.policies.get(cli, found.policies[found.default])
        try:
            plans.append(auth_token.credential_plan(cli, policy))
        except ValueError as exc:
            raise RuntimeSpecError(
                f"{cli} credentials conflict with auth = '{policy}': {exc}; remove the conflict"
            ) from exc
    return tuple(plans)


def current_sandbox_spec_sources(
    project_root: Path,
    image_id: str | None,
    *,
    agent_app: str | None = None,
    nangate_pdk_root: Path | object | None = None,
) -> SandboxSpecSources:
    """The sources a Sandbox spec is built from today, for one Project Root and image.

    ``agent_app=None`` selects the ``[agent]`` default. ``nangate_pdk_root=None`` mounts
    the Nangate cache exactly when it is ready; a path or ``NANGATE_PDK_NOT_REQUESTED``
    is used as given.
    """
    if nangate_pdk_root is None:
        ready = nangate_pdk.is_ready()
        nangate_pdk_root = nangate_pdk.cache_root() if ready else NANGATE_PDK_NOT_REQUESTED
    source = authorized_project_data_source(project_root)
    app = agent_app or _select_agent_app(project_root, source)
    sandbox = _project_sandbox_config(project_root, source)
    memory_swap = ""
    if sandbox.memory:
        try:
            host = pi.probe_docker_host_memory(image_id or pi.project_sandbox_image(project_root))
        except pi.DockerImageError as exc:
            raise RuntimeSpecError(str(exc)) from exc
        memory_swap = memory_swap_limit(sandbox.memory, sandbox.swap, host.swap_bytes)
    return SandboxSpecSources(
        credential_plans=_credential_plans(app, project_root, source),
        project_root=project_root,
        app=app,
        nangate_pdk_root=nangate_pdk_root,
        runtime_image_id=image_id,
        host_skills=tuple(_resolve_host_skills_sources(project_root, source)),
        mask_paths=tuple(_project_mask_paths(project_root, source)),
        project_data_source=source,
        memory=sandbox.memory,
        memory_swap=memory_swap,
        timezone=detect_host_timezone(),
        legacy_subscription_clis=_legacy_subscription_clis(project_root),
    )
