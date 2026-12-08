"""Source-sync and supply-chain checks for the ``Security scans`` workflow (#7052)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

_GITHUB = Path(__file__).parents[2] / ".github"


def _load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _scans() -> dict[str, Any]:
    return _load(_GITHUB / "workflows/security-scans.yml")


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return job.get("steps") or []


def test_every_promoted_sandbox_image_is_scanned() -> None:
    publish = _load(_GITHUB / "workflows/docker-publish.yml")
    promote = "\n".join(step.get("run", "") for step in _steps(publish["jobs"]["promote"]))
    env = publish["env"]
    promoted = {
        f"{env[registry]}/{env[name]}"
        for registry, name in re.findall(r'--tag "\$\{(\w+)\}/\$\{(\w+)\}:latest"', promote)
    }

    [listed] = [
        step["env"]["SANDBOX_IMAGES"]
        for job in _scans()["jobs"].values()
        for step in _steps(job)
        if "SANDBOX_IMAGES" in step.get("env", {})
    ]

    assert promoted
    assert {entry.partition("=")[2] for entry in listed.split()} == promoted


@pytest.mark.skipif(sys.platform == "win32", reason="workflow steps run under Linux bash")
@pytest.mark.parametrize(("packages", "usable"), [([], False), ([{"Name": "synthetic"}], True)])
def test_scan_step_writes_sarif_only_for_a_usable_report(
    packages: list[dict[str, str]], usable: bool, tmp_path: Path
) -> None:
    [script] = [
        step["run"]
        for step in _steps(_scans()["jobs"]["sandbox-image-scan"])
        if step.get("name") == "Scan the image"
    ]
    report = {"ArtifactName": "synthetic", "Results": [{"Packages": packages}]}
    (tmp_path / "stub.json").write_text(json.dumps(report), encoding="utf-8")
    # Stands in for Trivy: writes the synthetic report, or an inert SARIF, to --output.
    stub = tmp_path / "trivy"
    stub.write_bytes(
        b'#!/bin/sh\nwhile [ "$1" != --output ]; do shift; done\n'
        b'cp "${RUNNER_TEMP}/stub.json" "$2"\n'
    )
    stub.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "IMAGE": "registry.invalid/sandbox@sha256:synthetic",
        "FLAVOR": "standard",
    }

    done = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        cwd=_GITHUB.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert (done.returncode == 0) is usable, done.stderr
    assert (tmp_path / "sarif/trivy.sarif").exists() is usable
    assert (f"Unusable report for {env['IMAGE']}" in done.stdout) is not usable


def test_only_the_sarif_upload_job_can_write_security_events() -> None:
    workflow = _scans()
    assert "write" not in str(workflow["permissions"])
    writers: list[str] = []
    for name, job in workflow["jobs"].items():
        permissions = job.get("permissions", workflow["permissions"])
        assert isinstance(permissions, dict), name
        granted = {scope for scope, level in permissions.items() if level == "write"}
        if granted:
            assert granted == {"security-events"}, name
            writers.append(name)
            uses = [step.get("uses", "") for step in _steps(job)]
            assert any(use.startswith("github/codeql-action/upload-sarif@") for use in uses)
            assert not any("run" in step for step in _steps(job)), name
    assert writers


def test_trivy_is_a_checksum_verified_download_not_an_action() -> None:
    downloads = [
        step["run"]
        for job in _scans()["jobs"].values()
        for step in _steps(job)
        if "aquasecurity/trivy/releases/download" in step.get("run", "")
    ]
    assert downloads
    assert all("sha256sum --check --strict" in run for run in downloads)

    for path in [*_GITHUB.glob("workflows/*.yml"), *_GITHUB.glob("actions/*/action.yml")]:
        assert not re.search(r"uses:\s*aquasecurity/", path.read_text(encoding="utf-8")), path
