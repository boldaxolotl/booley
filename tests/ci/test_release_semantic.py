from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[2]
SCRIPTS = ROOT / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from release_validation import semantic


def _test_workflow() -> dict:
    return yaml.safe_load((ROOT / ".github/workflows/test.yml").read_text(encoding="utf-8"))


def test_repository_release_semantics_are_valid() -> None:
    evidence = semantic.validate_repository(ROOT, candidate_sha="candidate-sha")

    assert evidence["schema"] == 1
    assert evidence["candidate_sha"] == "candidate-sha"
    assert evidence["errors"] == []
    assert {check["id"] for check in evidence["checks"]} >= {
        "classifier.release-sensitive",
        "workflow.pr-topology",
        "workflow.publication-topology",
        "workflow.release-topology",
    }
    assert all(check["status"] == "pass" for check in evidence["checks"])


def test_pr_topology_requires_fast_semantic_job_in_stable_aggregate() -> None:
    workflow = _test_workflow()
    workflow["jobs"]["ci-required"]["needs"].remove("release-semantic")

    errors = semantic.validate_pr_topology(workflow)

    assert errors == ("ci-required must depend on release-semantic",)


def test_pr_topology_requires_one_minute_semantic_budget() -> None:
    workflow = _test_workflow()
    semantic_job = workflow["jobs"]["release-semantic"]
    budget = next(step for step in semantic_job["steps"] if step.get("name") == "Enforce budget")
    budget["run"] = budget["run"].replace("--budget-seconds 60", "--budget-seconds 120")

    errors = semantic.validate_pr_topology(workflow)

    assert errors == ("release-semantic must enforce a 60-second duration budget",)


def test_pr_topology_rejects_job_timeout_not_exceeding_step_timeout() -> None:
    workflow = _test_workflow()
    workflow["jobs"]["release-semantic"]["timeout-minutes"] = 3

    errors = semantic.validate_pr_topology(workflow)

    assert errors == (
        "release-semantic timeout-minutes (3) must exceed its longest step timeout (3)",
    )


@pytest.mark.parametrize("scope", ["actions", "pull-requests"])
def test_publication_topology_grants_reusable_workflow_permissions(scope: str) -> None:
    publication = yaml.safe_load(
        (ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
    )
    publication["jobs"]["source-validation"]["permissions"].pop(scope, None)

    errors = semantic.validate_publication_topology(publication, _test_workflow())

    assert errors == (f"source-validation must grant {scope}: read required by test.yml",)


def test_publication_topology_requires_official_release_attestation() -> None:
    publication = yaml.safe_load(
        (ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
    )
    build = next(
        step
        for step in publication["jobs"]["build-package"]["steps"]
        if step.get("name") == "Build sdist and wheel"
    )
    build["run"] = build["run"].replace(", profile=BuildProfile.OFFICIAL_RELEASE", "")

    errors = semantic.validate_publication_topology(publication, _test_workflow())

    assert "build-package must attest the official release wheel" in errors


def test_publication_attestation_must_be_in_post_tag_build_step() -> None:
    publication = yaml.safe_load(
        (ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
    )
    steps = publication["jobs"]["build-package"]["steps"]
    tag_check = next(
        step for step in steps if step.get("name") == "Verify tag matches package version"
    )
    build = next(step for step in steps if step.get("name") == "Build sdist and wheel")
    attestation = "write_build_stamp(Path.cwd(), profile=BuildProfile.OFFICIAL_RELEASE)"
    build["run"] = build["run"].replace(attestation, "write_build_stamp(Path.cwd())")
    tag_check["run"] += f"\n# {attestation}"

    errors = semantic.validate_publication_topology(publication, _test_workflow())

    assert "build-package must attest the official release wheel" in errors


def test_publication_topology_requires_clean_wheel_staging() -> None:
    publication = yaml.safe_load(
        (ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
    )
    build = next(
        step
        for step in publication["jobs"]["build-package"]["steps"]
        if step.get("name") == "Build sdist and wheel"
    )
    build["run"] = build["run"].replace("rm -rf build/", "true")

    errors = semantic.validate_publication_topology(publication, _test_workflow())

    assert "build-package must clean stale wheel staging" in errors


def test_publication_topology_verifies_attestation_in_both_artifact_paths() -> None:
    publish_text = (ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
    assert "embedded_development_context_path" not in publish_text
    publication = yaml.safe_load(publish_text)
    assert semantic.validate_publication_topology(publication, _test_workflow()) == ()

    direct = publication["jobs"]["test-wheel"]["steps"]
    direct[:] = [step for step in direct if step.get("name") != "Verify release attestation"]
    rebuilt = next(
        step
        for step in publication["jobs"]["test-sdist"]["steps"]
        if step.get("name") == "Build and install from the exact source distribution"
    )
    rebuilt["run"] = rebuilt["run"].replace(
        "assert embedded_official_release() is True", "assert True"
    )

    errors = semantic.validate_publication_topology(publication, _test_workflow())

    assert "test-wheel must verify the official release attestation" in errors
    assert "test-sdist must verify the official release attestation" in errors


def test_runtime_image_workflow_does_not_attest_a_pypi_release_wheel() -> None:
    """Images carry runtime-image wheels; only the host check models a PyPI user."""
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/docker-publish.yml").read_text(encoding="utf-8")
    )
    official = set()
    for name, job in workflow["jobs"].items():
        runs = "\n".join(str(step.get("run", "")) for step in job.get("steps", []))
        if "BuildProfile.OFFICIAL_RELEASE" in runs:
            official.add(name)

    # build-and-push stamps the runtime-image wheel; the RISC-V build reuses it.
    build_runs = "\n".join(
        str(step.get("run", "")) for step in workflow["jobs"]["build-and-push"]["steps"]
    )
    assert "profile=BuildProfile.RUNTIME_IMAGE" in build_runs
    riscv_inputs = [
        step["with"]["name"]
        for step in workflow["jobs"]["build-and-push-riscv"]["steps"]
        if "download-artifact" in str(step.get("uses", ""))
    ]
    assert riscv_inputs == ["release-wheel"]

    # The host check installs its official-release wheel locally and never
    # uploads it, so no image or artifact can carry a PyPI release attestation.
    assert official == {"host-doctor-runtime"}
    host_steps = workflow["jobs"]["host-doctor-runtime"]["steps"]
    uploads = [step for step in host_steps if "upload-artifact" in str(step.get("uses", ""))]
    assert all("dist" not in str(step["with"]["path"]) for step in uploads)


def test_release_topology_rejects_riscv_output_reference_in_standard_job() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/docker-publish.yml").read_text(encoding="utf-8")
    )
    workflow["jobs"]["openroad-runtime"]["steps"][0]["name"] = (
        "${{ needs.build-and-push-riscv.outputs.image-digest }}"
    )

    assert semantic.validate_release_topology(workflow) == (
        "standard release job openroad-runtime references the RISC-V build output",
    )


def test_release_topology_requires_real_picorv32_flows_and_evidence() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/docker-publish.yml").read_text(encoding="utf-8")
    )
    job = workflow["jobs"]["picorv32-demo-flows"]
    flow = next(
        step for step in job["steps"] if step.get("name") == "Run exact reviewed demo flows"
    )
    flow["env"]["BOOLEY_RUN_PICORV32_FLOWS"] = "0"
    upload = next(
        step
        for step in job["steps"]
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    )
    upload["with"]["if-no-files-found"] = "warn"

    errors = semantic.validate_release_topology(workflow)

    assert "picorv32-demo-flows must enable lint and simulation" in errors
    assert "picorv32-demo-flows must reject missing evidence" in errors


def test_release_topology_requires_measurement_validation_before_record() -> None:
    def errors_after(edit) -> tuple[str, ...]:
        workflow = yaml.safe_load(
            (ROOT / ".github/workflows/docker-publish.yml").read_text(encoding="utf-8")
        )
        job = workflow["jobs"]["picorv32-demo-flows"]
        record = next(
            step for step in job["steps"] if step.get("name") == "Record PicoRV32 evidence"
        )
        record["run"] = edit(record["run"])
        return semantic.validate_release_topology(workflow)

    message = "picorv32-demo-flows must validate measurement evidence before recording it"
    assert message not in errors_after(lambda run: run)
    assert message in errors_after(
        lambda run: run.replace(
            "release_validation/measurement_evidence.py", "release_validation/x.py"
        )
    )
    assert message in errors_after(lambda run: run.replace("--check picorv32.measured", ""))
    check = "--check picorv32.measured"
    assert message in errors_after(lambda run: check + " " + run.replace(check, ""))


def test_release_topology_requires_shared_provenance_validation() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/docker-publish.yml").read_text(encoding="utf-8")
    )
    standard = workflow["jobs"]["standard-image-contract"]
    validation = next(
        step
        for step in standard["steps"]
        if step.get("name") == "Validate provenance, runtime, size, and resources"
    )
    validation["run"] = validation["run"].replace(
        "release_validation/image_provenance.py", "release_validation/missing.py"
    )

    assert "standard-image-contract must validate shared provenance and SBOM evidence" in (
        semantic.validate_release_topology(workflow)
    )


def test_release_topology_requires_venue_separated_doctor_proofs() -> None:
    def errors_after(mutate) -> tuple[str, ...]:
        workflow = yaml.safe_load(
            (ROOT / ".github/workflows/docker-publish.yml").read_text(encoding="utf-8")
        )
        mutate(workflow["jobs"])
        return semantic.validate_release_topology(workflow)

    host_msg = "host-doctor-runtime must run release_validation/host_doctor.py"
    host_venue_msg = "host-doctor-runtime must not run inside a Sandbox venue"
    sandbox_msg = (
        "simulation-selftest-overlay must run release_validation.simulation_selftest"
        " inside docker run with BOOLEY_IN_SANDBOX=1"
    )

    def _replace_step(jobs: dict, job_name: str, step_name: str, old: str, new: str) -> None:
        step = next(s for s in jobs[job_name]["steps"] if s.get("name") == step_name)
        step["run"] = step["run"].replace(old, new)

    assert host_msg in errors_after(
        lambda j: _replace_step(
            j, "host-doctor-runtime", "Run isolated host validation", "host_doctor.py", "other.py"
        )
    )
    assert host_venue_msg in errors_after(
        lambda j: j["host-doctor-runtime"]["steps"][-1].__setitem__("run", "BOOLEY_IN_SANDBOX=1")
    )
    assert host_venue_msg in errors_after(
        lambda j: j["host-doctor-runtime"].__setitem__("env", {"BOOLEY_IN_SANDBOX": "1"})
    )
    assert host_venue_msg in errors_after(
        lambda j: j["host-doctor-runtime"]["steps"][0].__setitem__(
            "env", {"BOOLEY_CONTAINER": "1"}
        )
    )
    assert host_venue_msg in errors_after(
        lambda j: j["host-doctor-runtime"].__setitem__("container", "booley-sandbox")
    )
    assert host_venue_msg in errors_after(
        lambda j: _replace_step(
            j,
            "host-doctor-runtime",
            "Run isolated host validation",
            "sudo /usr/bin/setpriv",
            "docker run --rm booley-sandbox",
        )
    )
    assert sandbox_msg in errors_after(
        lambda j: _replace_step(
            j,
            "simulation-selftest-overlay",
            "Run Simulation Doctor self-tests",
            "BOOLEY_IN_SANDBOX=1",
            "",
        )
    )
    assert sandbox_msg in errors_after(
        lambda j: _replace_step(
            j,
            "simulation-selftest-overlay",
            "Run Simulation Doctor self-tests",
            "docker run",
            "env",
        )
    )
    assert sandbox_msg in errors_after(
        lambda j: _replace_step(
            j,
            "simulation-selftest-overlay",
            "Run Simulation Doctor self-tests",
            "release_validation.simulation_selftest",
            "release_validation.other",
        )
    )

    def _split_sandbox_marker(jobs: dict) -> None:
        _replace_step(
            jobs,
            "simulation-selftest-overlay",
            "Run Simulation Doctor self-tests",
            "BOOLEY_IN_SANDBOX=1",
            "",
        )
        jobs["simulation-selftest-overlay"]["steps"].append({"run": "echo BOOLEY_IN_SANDBOX=1"})

    assert sandbox_msg in errors_after(_split_sandbox_marker)
