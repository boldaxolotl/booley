"""Validate release-sensitive CI wiring without building a Sandbox Image."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import yaml
from ci_changes import classify

_REGRESSION_PATHS = {
    ".github/scripts/image_size_report.py": {"release_sensitive", "standard_image", "riscv_image"},
    ".github/contracts/picorv32-demo.toml": {"release_sensitive", "standard_image", "riscv_image"},
    "src/booley/flows/sim/flow.py": {"release_sensitive", "standard_image"},
    "src/booley/harness/doctor.py": {"release_sensitive", "standard_image"},
    ".github/contracts/image-size-limits.toml": {
        "release_sensitive",
        "standard_image",
        "riscv_image",
    },
    "src/booley/flows/synth/flow.py": {"release_sensitive", "standard_image"},
}
_STANDARD_RELEASE_JOBS = {
    "standard-image-contract",
    "openroad-runtime",
    "host-doctor-runtime",
    "simulation-selftest-overlay",
    "helper-image-metadata",
}
_RISCV_RELEASE_JOBS = {
    "riscv-image-contract",
    "demo-surface",
    "picorv32-demo-flows",
    "ibex-lint-demo",
}
_PERMISSION_LEVELS = {"none": 0, "read": 1, "write": 2}


def _mapping(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    return value


def _needs(job: dict[str, Any]) -> set[str]:
    raw = job.get("needs", [])
    return {raw} if isinstance(raw, str) else set(raw)


def _commands(job: dict[str, Any]) -> tuple[str, ...]:
    steps = job.get("steps", [])
    if not isinstance(steps, list):
        return ()
    return tuple(str(step.get("run", "")) for step in steps if isinstance(step, dict))


def _steps(job: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    raw = job.get("steps", [])
    if not isinstance(raw, list):
        return ()
    return tuple(step for step in raw if isinstance(step, dict))


def _named_step(job: dict[str, Any], name: str) -> dict[str, Any] | None:
    return next((step for step in _steps(job) if step.get("name") == name), None)


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, dict):
        return tuple(text for child in value.values() for text in _strings(child))
    if isinstance(value, list):
        return tuple(text for child in value for text in _strings(child))
    return ()


def _numeric_timeout(mapping: dict[str, Any]) -> int | float | None:
    raw = mapping.get("timeout-minutes")
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    return raw


def _job_timeout_errors(jobs: dict[str, Any]) -> list[str]:
    """Reject any job whose timeout-minutes is not longer than every step's."""
    errors: list[str] = []
    for name, raw_job in jobs.items():
        if not isinstance(raw_job, dict):
            continue
        job_timeout = _numeric_timeout(raw_job)
        if job_timeout is None:
            continue
        step_timeouts = [
            timeout for step in _steps(raw_job) if (timeout := _numeric_timeout(step)) is not None
        ]
        if step_timeouts and job_timeout <= max(step_timeouts):
            errors.append(
                f"{name} timeout-minutes ({job_timeout}) must exceed its longest step timeout"
                f" ({max(step_timeouts)})"
            )
    return errors


def validate_pr_topology(workflow: dict[str, Any]) -> tuple[str, ...]:
    jobs = _mapping(workflow.get("jobs"), "test workflow jobs")
    semantic = _mapping(jobs.get("release-semantic"), "release-semantic job")
    aggregate = _mapping(jobs.get("ci-required"), "ci-required job")
    errors: list[str] = []
    if _needs(semantic) != {"changes"}:
        errors.append("release-semantic must depend only on changes")
    if "release-semantic" not in _needs(aggregate):
        errors.append("ci-required must depend on release-semantic")
    if not any("--budget-seconds 60" in command for command in _commands(semantic)):
        errors.append("release-semantic must enforce a 60-second duration budget")
    errors.extend(_job_timeout_errors(jobs))
    return tuple(errors)


def _source_permission_errors(
    source_validation: dict[str, Any], source_workflow: dict[str, Any]
) -> list[str]:
    granted = _mapping(source_validation.get("permissions"), "source-validation permissions")
    source_jobs = _mapping(source_workflow.get("jobs"), "test workflow jobs")
    permissions = [_mapping(source_workflow.get("permissions"), "test workflow permissions")]
    # GitHub checks job-level requests even when the job's condition is false.
    for name, job in source_jobs.items():
        if "permissions" in job:
            permissions.append(_mapping(job["permissions"], f"{name} permissions"))
    return sorted(
        {
            f"source-validation must grant {scope}: {access} required by test.yml"
            for requested in permissions
            for scope, access in requested.items()
            if _PERMISSION_LEVELS.get(str(granted.get(scope, "none")), -1)
            < _PERMISSION_LEVELS.get(str(access), -1)
        }
    )


def validate_publication_topology(
    workflow: dict[str, Any], source_workflow: dict[str, Any]
) -> tuple[str, ...]:
    jobs = _mapping(workflow.get("jobs"), "publish workflow jobs")
    source_validation = _mapping(jobs.get("source-validation"), "source-validation job")
    build_package = _mapping(jobs.get("build-package"), "build-package job")
    test_wheel = _mapping(jobs.get("test-wheel"), "test-wheel job")
    test_sdist = _mapping(jobs.get("test-sdist"), "test-sdist job")
    errors = _source_permission_errors(source_validation, source_workflow)
    build_steps = _steps(build_package)
    tag_validation = _named_step(build_package, "Verify tag matches package version")
    package_build = _named_step(build_package, "Build sdist and wheel")
    if (
        tag_validation is None
        or package_build is None
        or build_steps.index(tag_validation) >= build_steps.index(package_build)
        or "write_build_stamp(Path.cwd(), profile=BuildProfile.OFFICIAL_RELEASE)"
        not in str(package_build.get("run", ""))
    ):
        errors.append("build-package must attest the official release wheel")
    if not any("rm -rf build/" in command for command in _commands(build_package)):
        errors.append("build-package must clean stale wheel staging")
    if not any(
        "embedded_official_release() is True" in command
        and "embedded_image_build_contracts()" in command
        for command in _commands(test_wheel)
    ):
        errors.append("test-wheel must verify the official release attestation")
    if not any(
        "embedded_official_release() is True" in command
        and "embedded_image_build_contracts()" in command
        for command in _commands(test_sdist)
    ):
        errors.append("test-sdist must verify the official release attestation")
    return tuple(errors)


def _evidence_errors(jobs: dict[str, Any], expected: set[str]) -> list[str]:
    errors: list[str] = []
    for name in expected:
        job = _mapping(jobs[name], name)
        uploads = [
            step
            for step in _steps(job)
            if str(step.get("uses", "")).startswith("actions/upload-artifact@")
        ]
        if len(uploads) != 1:
            errors.append(f"{name} must upload one evidence artifact")
        elif (
            _mapping(uploads[0].get("with"), f"{name} upload inputs").get("if-no-files-found")
            != "error"
        ):
            errors.append(f"{name} must reject missing evidence")
    return errors


def _picorv32_errors(jobs: dict[str, Any]) -> list[str]:
    picorv32 = _mapping(jobs["picorv32-demo-flows"], "picorv32-demo-flows")
    flow_step = _named_step(picorv32, "Run exact reviewed demo flows")
    if flow_step is None:
        return ["picorv32-demo-flows misses its execution step"]
    errors: list[str] = []
    environment = _mapping(flow_step.get("env"), "PicoRV32 flow environment")
    if environment.get("BOOLEY_RUN_PICORV32_FLOWS") != "1":
        errors.append("picorv32-demo-flows must enable lint and simulation")
    if "-e BOOLEY_RUN_PICORV32_FLOWS" not in str(flow_step.get("run", "")):
        errors.append("picorv32-demo-flows must pass its flow flag into the container")
    errors.extend(_measurement_errors(picorv32))
    return errors


def _measurement_errors(picorv32: dict[str, Any]) -> list[str]:
    """The release records its measurement check only after validating the round trip."""
    record = _named_step(picorv32, "Record PicoRV32 evidence")
    command = str(record.get("run", "")) if record is not None else ""
    validator = "release_validation/measurement_evidence.py"
    check = "--check picorv32.measured"
    if (
        validator not in command
        or check not in command
        or command.index(validator) > command.index(check)
    ):
        return ["picorv32-demo-flows must validate measurement evidence before recording it"]
    return []


def _provenance_errors(jobs: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    for name in ("standard-image-contract", "riscv-image-contract"):
        command = "\n".join(_commands(_mapping(jobs[name], name)))
        if "release_validation/image_provenance.py" not in command:
            errors.append(f"{name} must validate shared provenance and SBOM evidence")
    return errors


def _has_sandbox_venue_marker(job: dict[str, Any], commands: str) -> bool:
    if job.get("container") is not None:
        return True
    if "BOOLEY_IN_SANDBOX=1" in commands or "BOOLEY_CONTAINER=1" in commands:
        return True
    if any(
        "release_validation/host_doctor.py" in cmd and "docker run" in cmd
        for cmd in _commands(job)
    ):
        return True
    env_maps = [job.get("env"), *(step.get("env") for step in _steps(job))]
    for raw_env in env_maps:
        if not isinstance(raw_env, dict):
            continue
        if "BOOLEY_IN_SANDBOX" in raw_env or str(raw_env.get("BOOLEY_CONTAINER", "")) == "1":
            return True
    return False


def _doctor_venue_errors(jobs: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    host_job = _mapping(jobs["host-doctor-runtime"], "host-doctor-runtime")
    host_commands = "\n".join(_commands(host_job))
    if "release_validation/host_doctor.py" not in host_commands:
        errors.append("host-doctor-runtime must run release_validation/host_doctor.py")
    if _has_sandbox_venue_marker(host_job, host_commands):
        errors.append("host-doctor-runtime must not run inside a Sandbox venue")
    sandbox_job = _mapping(jobs["simulation-selftest-overlay"], "simulation-selftest-overlay")
    if not any(
        "docker run" in cmd
        and "BOOLEY_IN_SANDBOX=1" in cmd
        and "release_validation.simulation_selftest" in cmd
        for cmd in _commands(sandbox_job)
    ):
        errors.append(
            "simulation-selftest-overlay must run release_validation.simulation_selftest"
            " inside docker run with BOOLEY_IN_SANDBOX=1"
        )
    return errors


def validate_release_topology(workflow: dict[str, Any]) -> tuple[str, ...]:
    jobs = _mapping(workflow.get("jobs"), "release workflow jobs")
    expected = _STANDARD_RELEASE_JOBS | _RISCV_RELEASE_JOBS
    errors: list[str] = []
    missing = sorted(expected - set(jobs))
    if missing:
        errors.append(f"release workflow misses split jobs: {','.join(missing)}")
        return tuple(errors)
    for name in _STANDARD_RELEASE_JOBS:
        job = _mapping(jobs[name], name)
        if "build-and-push-riscv" in _needs(job):
            errors.append(f"{name} must not depend on build-and-push-riscv")
        if any("needs.build-and-push-riscv" in text for text in _strings(job)):
            errors.append(f"standard release job {name} references the RISC-V build output")
    for name in _RISCV_RELEASE_JOBS:
        if "build-and-push-riscv" not in _needs(_mapping(jobs[name], name)):
            errors.append(f"{name} must depend on build-and-push-riscv")
    errors.extend(_evidence_errors(jobs, expected))
    errors.extend(_picorv32_errors(jobs))
    errors.extend(_provenance_errors(jobs))
    errors.extend(_doctor_venue_errors(jobs))
    promote = _mapping(jobs.get("promote"), "promote job")
    required = expected | {"build-and-push", "build-and-push-riscv"}
    if _needs(promote) != required:
        errors.append("promote must depend on every split release validation")
    return tuple(errors)


def _classifier_errors() -> tuple[str, ...]:
    errors: list[str] = []
    for path, expected in _REGRESSION_PATHS.items():
        missing = expected - classify([path])
        if missing:
            errors.append(f"{path} misses CI categories: {','.join(sorted(missing))}")
    return tuple(errors)


def _load_workflow(path: Path) -> dict[str, Any]:
    return _mapping(yaml.safe_load(path.read_text(encoding="utf-8")), str(path))


def _check(check_id: str, errors: tuple[str, ...]) -> dict[str, object]:
    return {"id": check_id, "status": "fail" if errors else "pass", "errors": list(errors)}


def _candidate_sha(repo: Path) -> str:
    configured = os.environ.get("GITHUB_SHA")
    if configured:
        return configured
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, check=True, text=True
    )
    return result.stdout.strip()


def validate_repository(repo: Path, *, candidate_sha: str | None = None) -> dict[str, object]:
    pr = _load_workflow(repo / ".github/workflows/test.yml")
    publication = _load_workflow(repo / ".github/workflows/publish.yml")
    release = _load_workflow(repo / ".github/workflows/docker-publish.yml")
    checks = [
        _check("classifier.release-sensitive", _classifier_errors()),
        _check("workflow.pr-topology", validate_pr_topology(pr)),
        _check("workflow.publication-topology", validate_publication_topology(publication, pr)),
        _check("workflow.release-topology", validate_release_topology(release)),
    ]
    errors = [error for check in checks for error in check["errors"]]
    return {
        "schema": 1,
        "candidate_sha": candidate_sha or _candidate_sha(repo),
        "checks": checks,
        "errors": errors,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    evidence = validate_repository(args.repo)
    args.evidence.parent.mkdir(parents=True, exist_ok=True)
    args.evidence.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    for error in evidence["errors"]:
        print(f"error: {error}")
    return 1 if evidence["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
