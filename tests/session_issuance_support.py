"""Test-only helpers that issue Runtime specs through ``issue`` and reseal them.

``install_trusted_validator`` fakes the Runtime spec validator prefix seam; the Docker
CLI is the shared fake of ``tests/fake_docker_executable.py``, which ``sandbox_image``
describes a Sandbox Image to.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from booley.core import docker_cli
from booley.core.file_hash import file_sha256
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


def install_trusted_validator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create a host-owned validator without relying on the runner's install layout."""
    prefix = tmp_path / "trusted-prefix"
    executable = prefix / "bin" / ("booley.exe" if os.name == "nt" else "booley")
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(0o755)
    # private: the trusted install prefixes are host locations no test may write.
    monkeypatch.setattr(
        runtime_spec,
        "_validator_prefix_anchors",
        lambda: {executable.parent.resolve(): prefix.resolve()},
    )
    return executable


def issue_project(
    project: Path, *, sandbox_image_id: str | None = None, **options: Any
) -> tuple[dict[str, Any], Path, runtime_spec.Issuance]:
    """Issue *project* as production does; return the issued spec, its path and its stamp.

    *options* are the other `IssuanceRequest` fields (``agent_app``, ...).
    """
    request = runtime_spec.IssuanceRequest(project, sandbox_image_id, **options)
    outcome = runtime_spec.issue(request)
    path = dc.devcontainer_path(project)
    return json.loads(path.read_text(encoding="utf-8")), path, outcome.issuance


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
# The same keys as release 0.5.1 issued them: its hook also patched VaporView.
RELEASE_051_EDITOR_KEYS: dict[str, Any] = {
    "postAttachCommand": f"{_PREVIOUS_HOOK} && python -m booley.runtime.incontainer_vaporview",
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
        validator_sha256="d" * 64,
        file_sha256="c" * 64,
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


def reseal(project: Path, mutate: Callable[[dict[str, Any]], None]) -> tuple[dict[str, Any], Path]:
    """Replace the issued spec by *mutate*'s result, sealed as a Booley that issued it would.

    The digest, the run-argument labels, the document and the stamp follow the tampered
    spec, so ``validate`` reaches the guard under test, not the authentication. This mirrors
    ``_seal_with_requirements``: change them together.
    """
    path = dc.devcontainer_path(project)
    spec = json.loads(path.read_text(encoding="utf-8"))
    mutate(spec)
    # private: the seal a forged spec must carry; `issue` seals only what its own builder makes.
    digest = runtime_spec._spec_digest(spec)
    stamp = replace(runtime_spec.load_issued_snapshot(project), spec_sha256=digest)
    spec["runArgs"] = runtime_spec.without_issuance_labels(spec)["runArgs"]
    for label in runtime_spec.labels(stamp):
        spec["runArgs"] += ["--label", label]
    written = dc.write_devcontainer(project, spec)

    def restamp(document: dict[str, Any]) -> None:
        document["spec_sha256"] = digest
        document["file_sha256"] = file_sha256(written)

    rewrite_stamp(project, restamp)
    return spec, path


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
