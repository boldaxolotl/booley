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
from tests.time_budget import hang_guard_s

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


@pytest.mark.parametrize(
    "repository",
    ["aquasecurity/trivy", "EmbarkStudios/cargo-deny", "zizmorcore/zizmor"],
    ids=["trivy", "cargo-deny", "zizmor"],
)
def test_scanner_is_a_checksum_verified_download_not_an_action(repository: str) -> None:
    paths = [*_GITHUB.glob("workflows/*.yml"), *_GITHUB.glob("actions/*/action.yml")]
    jobs = [
        job
        for path in paths
        for document in [_load(path)]
        for job in [*document.get("jobs", {}).values(), document.get("runs", {})]
    ]
    downloads = [
        step["run"]
        for job in jobs
        for step in _steps(job)
        if f"{repository}/releases/download" in step.get("run", "")
    ]
    assert downloads, f"no download of {repository}"
    assert all("sha256sum --check --strict" in run for run in downloads)

    owner = repository.partition("/")[0]
    for path in paths:
        assert not re.search(rf"uses:\s*{owner}/", path.read_text(encoding="utf-8")), path


def _zizmor_audits(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for step in _steps(job) if 'zizmor/zizmor" ' in step.get("run", "")]


def test_zizmor_gates_lint_and_reports_to_code_scanning() -> None:
    lint = _load(_GITHUB / "workflows/test.yml")["jobs"]["lint"]
    audits = _zizmor_audits(lint)
    assert len(audits) == 1, "lint must run zizmor exactly once"
    [gate] = audits
    assert not {"continue-on-error", "if"} & set(gate)
    arguments = gate["run"].split()
    assert {"--offline", "--no-config", ".github/workflows", ".github/actions"} <= set(arguments)
    # Each of these would hide a finding or the exit code (the default shell has no pipefail).
    for weakening in ("--no-exit-codes", "sarif", "--min-", "--config", "|", ";"):
        assert not any(argument.startswith(weakening) for argument in arguments), weakening

    jobs = _scans()["jobs"]
    [online] = [step for job in jobs.values() for step in _zizmor_audits(job)]
    command = online["run"]
    assert "--format sarif" in command and "--no-config" in command
    assert "--offline" not in command and "GH_TOKEN" in online["env"]
    categories = [
        step.get("with", {}).get("category") for j in jobs.values() for step in _steps(j)
    ]
    assert "zizmor" in categories


_SUPPRESSION = re.compile(r"# zizmor: ignore\[[a-z-]+\] \S.{9,}$")
_UNTRUSTED = re.compile(r"github\.event\b|github\.head_ref|\binputs\.")


def test_zizmor_suppressions_name_one_rule_and_hide_no_event_data() -> None:
    for path in [*_GITHUB.glob("workflows/*.yml"), *_GITHUB.glob("actions/*/action.yml")]:
        lines = path.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines):
            if not re.search(r"zizmor:\s*ignore", line):
                continue
            assert _SUPPRESSION.search(line), f"{path.name}:{number + 1}"
            if "ignore[template-injection]" not in line:
                continue
            # One ignore covers its whole block, so it sits on the `run:` key line.
            assert re.match(r"\s*(- )?run:", line), f"{path.name}:{number + 1}"
            indent = line.index("run:")
            for inner in [line, *lines[number + 1 :]]:
                if (
                    inner is not line
                    and inner.strip()
                    and len(inner) - len(inner.lstrip()) <= indent
                ):
                    break
                assert not _UNTRUSTED.search(inner), f"{path.name}:{number + 1}"


_HIDDEN = ("RUSTSEC-0000-", "synthetic", "withdrawn", "Hypothetical title")


def _diagnostic(severity: str, code: str, crate: str, advisory: str | None) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "severity": severity,
        "code": code,
        "message": "Hypothetical title",
        "graphs": [{"Krate": {"name": crate, "version": "1.0.0"}}],
    }
    if advisory:
        fields["advisory"] = {"id": advisory, "title": "Hypothetical title"}
    return {"type": "diagnostic", "fields": fields}


_IGNORED = _diagnostic("note", "advisory-ignored", "synthetic", "RUSTSEC-0000-0002")
_SUMMARY = {"type": "summary", "fields": {"advisories": {}}}


@pytest.mark.skipif(sys.platform == "win32", reason="workflow steps run under Linux bash")
@pytest.mark.parametrize(
    ("records", "tool_status", "status", "expected"),
    [
        pytest.param(
            [
                _diagnostic("error", "vulnerability", "synthetic", "RUSTSEC-0000-0001"),
                _diagnostic("error", "yanked", "withdrawn", None),
                _IGNORED,
                _SUMMARY,
            ],
            1,
            1,
            ["2 findings", "| vulnerability | 1 |", "| yanked | 1 |"],
            id="findings",
        ),
        pytest.param([_IGNORED, _SUMMARY], 0, 0, ["No findings."], id="clean"),
        pytest.param(
            [{"type": "log", "fields": {"level": "ERROR", "message": "no synthetic"}}],
            1,
            1,
            ["did not finish"],
            id="unfinished",
        ),
        # cargo-deny only warns, and succeeds, when it cannot check for yanked crates.
        pytest.param(
            [_diagnostic("warning", "index-failure", "synthetic", None), _SUMMARY],
            0,
            1,
            ["did not finish"],
            id="index-failure",
        ),
        pytest.param([{"type": "synthetic"}], 0, 1, [], id="malformed"),
    ],
)
def test_advisories_step_fails_and_lists_only_non_ignored_findings(
    records: list[dict[str, Any]],
    tool_status: int,
    status: int,
    expected: list[str],
    tmp_path: Path,
) -> None:
    """The public summary and log carry counts by kind, never what was found."""
    jobs = _scans()["jobs"]
    assert "rust-advisories" in jobs, "no rust-advisories job"
    [script] = [
        step["run"]
        for step in _steps(jobs["rust-advisories"])
        if step.get("name") == "Check advisories and yanked crates"
    ]
    (tmp_path / "records.jsonl").write_bytes(
        "".join(f"{json.dumps(record)}\n" for record in records).encode()
    )
    # Stands in for cargo-deny, which writes its JSON records to stderr.
    stub = tmp_path / "cargo-deny"
    stub.write_bytes(
        f'#!/bin/sh\ncat "${{RUNNER_TEMP}}/records.jsonl" >&2\nexit {tool_status}\n'.encode()
    )
    stub.chmod(0o755)
    summary = tmp_path / "summary.md"
    env = {
        **os.environ,
        "PATH": os.pathsep.join(
            [str(tmp_path), str(Path(sys.executable).parent), os.environ["PATH"]]
        ),
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_STEP_SUMMARY": str(summary),
        "LOCKFILE": "crates/bwave/Cargo.lock",
    }

    done = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        cwd=_GITHUB.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=hang_guard_s(),
        check=False,
    )

    published = summary.read_text(encoding="utf-8")
    assert done.returncode == status, done.stderr
    assert all(line in published for line in expected), published
    assert not [word for word in _HIDDEN if word in published + done.stdout + done.stderr]
