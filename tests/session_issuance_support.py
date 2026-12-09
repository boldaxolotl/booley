"""Test-only helpers that issue Runtime specs through ``issue`` and edit their stamps.

The Docker CLI is the shared fake of ``tests/fake_docker_executable.py``, which
``sandbox_image`` describes a Sandbox Image to.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from booley.core import docker_cli
from booley.core.private_store import PrivateStore, ProjectStore
from booley.core.project_identity import project_label_id
from booley.core.sandbox_layout import T3_POLICY_TARGET
from booley.core.user_paths import config_dir
from booley.eda.provisioning.policies.vivado import wrapper_path
from booley.runtime import sandbox_spec
from booley.runtime.session import devcontainer as dc
from booley.runtime.session import session_issuance as runtime_spec
from booley.runtime.session.private_store import session_store_repair

SHIPPED_T3_POLICY = (Path(dc.__file__).parents[2] / "data/docker/t3code-policy.json").read_bytes()


def issue_project(
    project: Path, *, sandbox_image_id: str | None = None, **options: Any
) -> tuple[sandbox_spec.SandboxSpec, runtime_spec.Issuance]:
    """Issue *project* as production does; return the issued spec and its stamp.

    *options* are the other `IssuanceRequest` fields (``agent_app``, ...).
    """
    request = runtime_spec.IssuanceRequest(project, sandbox_image_id, **options)
    preview = runtime_spec.preview_issuance(request)
    outcome = runtime_spec.issue(request, expected=preview)
    return preview.spec, outcome.issuance


def write_v5_spec_file(project: Path, mounts: list[str]) -> bytes:
    """Write the version-5 spec file of *project*; its reader takes only *mounts*."""
    path = dc.devcontainer_path(project)
    path.parent.mkdir(exist_ok=True)
    content = (json.dumps({"mounts": mounts}) + "\n").encode("utf-8")
    path.write_bytes(content)
    return content


_PREVIOUS_HOOK = "python -m booley.runtime.incontainer_live_preview"
_PREVIOUS_CUSTOMIZATIONS: dict[str, Any] = {
    "vscode": {
        "extensions": [
            "/usr/local/libexec/booley/veriloghdl-1.29.1.vsix",
            "/usr/local/libexec/booley/live-server-0.4.20.vsix",
        ],
        "settings": {
            "remote.restoreForwardedPorts": False,
            "livePreview.portNumber": 61000,
            "python-envs.terminal.autoActivationType": "off",
            "python.terminal.activateEnvironment": False,
        },
    }
}
# The editor keys of a spec as the last Booley to bundle VS Code extensions issued them.
PREVIOUS_EDITOR_KEYS: dict[str, Any] = {
    "postAttachCommand": _PREVIOUS_HOOK,
    "customizations": _PREVIOUS_CUSTOMIZATIONS,
}


def rewrite_stamp(project: Path, mutate: Callable[[dict[str, Any]], None]) -> None:
    """Rewrite the persisted stamp document in place, keeping its private mode."""
    path = runtime_spec.stamp_path(project)
    document = json.loads(path.read_text(encoding="utf-8"))
    mutate(document)
    path.write_text(json.dumps(document), encoding="utf-8")
    path.chmod(0o600)


def store_issued_spec(
    project: Path, spec: sandbox_spec.SandboxSpec, **fields: Any
) -> runtime_spec.Issuance:
    """Persist *spec* as the Project's issued record, sealed as issuance seals it.

    *fields* override the `Issuance` fields.
    """
    root = str(project.resolve())
    identity = {docker_cli.PROJECT_ID_LABEL: project_label_id(root)}
    spec = replace(spec, labels={**spec.labels, **identity})
    base = runtime_spec.Issuance(
        version=runtime_spec.STAMP_VERSION,
        project_root=root,
        spec_sha256=sandbox_spec.spec_digest(spec),
        image=spec.image,
        image_id=SANDBOX_IMAGE_ID,
        policy_revision=1,
        installation=None,
        license_profile=None,
        wrapper_sha256=None,
        relay_image_id=None,
        project_data_source=str(project.resolve() / ".booley"),
    )
    issuance = replace(base, **fields)
    sealed = replace(
        spec,
        env={**spec.env, sandbox_spec.SPEC_DIGEST_ENV: issuance.spec_sha256},
        labels={
            **spec.labels,
            **dict(label.split("=", 1) for label in runtime_spec.labels(issuance)),
        },
    )
    document = {**asdict(issuance), "sandbox_spec": sealed.to_dict()}
    runtime_spec.stamp_store().write(root, json.dumps(document, indent=2) + "\n")
    return issuance


SANDBOX_IMAGE_ID = "sha256:" + "a" * 64


def sandbox_image(
    image_id: str, t3_policy: bytes | None = SHIPPED_T3_POLICY, *, vivado: bool = False
) -> dict[str, Any]:
    """The shared fake's record of a Sandbox Image holding *t3_policy* (``None``: no file).

    *vivado* adds the files of the built-in Vivado compatibility contract.
    """
    files = {} if t3_policy is None else {T3_POLICY_TARGET: t3_policy.decode("utf-8")}
    if vivado:
        files["/usr/local/bin/vivado"] = wrapper_path().read_bytes().decode("utf-8")
        files["/usr/lib/x86_64-linux-gnu/libudev.so.1"] = "\x7fELFfixture"
        files["/usr/lib/x86_64-linux-gnu/libpixman-1.so.0"] = "\x7fELFfixture"
        files["/usr/lib/locale/locale-archive"] = "archive:en_US.utf8"
    return {"Id": image_id, "Files": files}


def write_leftover_start_claim(project: Path) -> None:
    """Write the editor start claim an earlier Booley version left for *project*."""
    private = PrivateStore(
        config_dir() / "runtime" / "session-start-claims",
        config_dir().parent,
        "Sandbox admission claim",
        RuntimeError,
    )
    root = str(project.resolve())
    claim = {
        "schema_version": 2,
        "project_root": root,
        "claimed_at": "2026-09-27T08:00:00.000000Z",
        "baseline": {},
    }
    ProjectStore(private, session_store_repair).write(root, json.dumps(claim, sort_keys=True))
