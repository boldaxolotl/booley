"""Test-only helpers that issue Runtime specs through ``preview``/``issue_prepared``.

``install_trusted_validator`` fakes the Runtime spec validator prefix seam; the Docker
CLI is the shared fake of ``tests/fake_docker_executable.py``, which ``sandbox_image``
describes a Sandbox Image to.
"""

from __future__ import annotations

import copy
import os
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from booley.core.sandbox_layout import T3_POLICY_TARGET
from booley.runtime import devcontainer as dc
from booley.runtime import session_issuance as runtime_spec
from tests.devcontainer_spec_support import build_spec

SHIPPED_T3_POLICY = (Path(dc.__file__).parents[1] / "data/docker/t3code-policy.json").read_bytes()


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


def plain_builder(
    project: Path, app: str = dc.APP_NONE, **spec_options: Any
) -> runtime_spec.SpecBuilder:
    """Return a builder for the unlicensed Sandbox spec most tests issue."""

    def build(_inputs: runtime_spec.SessionSpecInputs) -> dict[str, Any]:
        return build_spec(
            app,
            mcp_start_command=dc.mcp_post_start_command(),
            protected_devcontainer_source=str(project / ".devcontainer"),
            **spec_options,
        )

    return build


def fixed(spec: dict[str, Any]) -> runtime_spec.SpecBuilder:
    """Return a builder that hands out a deep copy of an already built spec."""
    return lambda _inputs: copy.deepcopy(spec)


def issue_built(
    project: Path, build: runtime_spec.SpecBuilder
) -> tuple[runtime_spec.PreparedSessionSpec, Path, runtime_spec.Issuance]:
    """Preview *build* and issue it, as production does; return prepared, path and stamp."""
    prepared = runtime_spec.preview(project, build)
    stamp = runtime_spec.issue_prepared(project, prepared)
    return prepared, dc.devcontainer_path(project), stamp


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


def damaged(
    prepared: runtime_spec.PreparedSessionSpec,
    mutate: Callable[[dict[str, Any]], None],
    **prospective_overrides: Any,
) -> runtime_spec.PreparedSessionSpec:
    """Return *prepared* with its spec tampered with after pinning.

    The digest, the prospective issuance and its run-argument labels follow the damaged
    spec, so revalidation accepts it and the guard under test is the one that fires at
    issue time. Digest and label damage cannot be injected this way, and a mutation that
    changes the project-data layout must pass the matching ``project_data_layout``
    override. The label rebuild mirrors `_seal_with_requirements`.
    """
    spec = copy.deepcopy(prepared.spec)
    mutate(spec)
    # private: the seal a tampered spec must carry; `preview` would refuse the tampering.
    digest = runtime_spec._spec_digest(spec)
    prospective = replace(
        prepared.prospective_issuance, spec_sha256=digest, **prospective_overrides
    )
    assert runtime_spec.spec_project_data_layout(spec) == prospective.project_data_layout, (
        "pass the new project_data_layout: revalidation would refuse it before the guard under test"
    )
    spec["runArgs"] = runtime_spec.without_issuance_labels(spec)["runArgs"]
    for label in runtime_spec.labels(prospective):
        spec["runArgs"] += ["--label", label]
    return replace(prepared, spec=spec, digest=digest, prospective_issuance=prospective)


SANDBOX_IMAGE_ID = "sha256:" + "a" * 64


def sandbox_image(image_id: str, t3_policy: bytes | None = SHIPPED_T3_POLICY) -> dict[str, Any]:
    """The shared fake's record of a Sandbox Image holding *t3_policy* (``None``: no file)."""
    files = {} if t3_policy is None else {T3_POLICY_TARGET: t3_policy.decode("utf-8")}
    return {"Id": image_id, "Files": files}
