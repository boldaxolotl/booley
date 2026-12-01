"""Test-only helpers that issue Runtime specs through ``preview``/``issue_prepared``.

``install_trusted_validator`` fakes the Runtime spec validator prefix seam; the Docker
CLI is the shared fake of ``tests/fake_docker_executable.py``, which ``sandbox_image``
describes a Sandbox Image to.
"""

from __future__ import annotations

import copy
import json
import os
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from booley.core.private_store import PrivateStore, ProjectStore
from booley.core.sandbox_layout import T3_POLICY_TARGET
from booley.core.user_paths import config_dir
from booley.eda.provisioning.policies.vivado import wrapper_path
from booley.runtime import devcontainer as dc
from booley.runtime import session_issuance as runtime_spec
from booley.runtime.private_store import session_store_repair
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
