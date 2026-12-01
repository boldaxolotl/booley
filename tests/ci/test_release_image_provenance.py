from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from tests.fake_docker_executable import install_fake_docker

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / ".github/scripts"))

from release_validation import image_provenance


def _labels() -> dict[str, str]:
    return {
        "io.booley.provenance.schema": "3",
        "io.booley.artifact.role": "wheel-overlay",
        "io.booley.artifact.effective-inputs": "wheel-source",
        "io.booley.wheel.source-fingerprint": "wheel-source",
        "io.booley.wheel.sha256": "wheel-sha",
        "io.booley.runtime-base.contract": "runtime-contract",
        "io.booley.standard-substrate.contract": "standard-contract",
        "io.booley.build.recipe-fingerprint": "recipe",
        "io.booley.build.parent-artifact-kind": "registry-digest",
        "io.booley.build.parent-artifact": "registry/base@sha256:parent",
        "io.booley.build.origin": "registry",
        "org.opencontainers.image.revision": "revision",
    }


def _docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    labels: dict[str, str],
    fingerprint: str,
    sbom: str,
) -> None:
    """A Docker CLI that answers the four reads of one image."""
    inspection = json.dumps([{"Config": {"Labels": labels}}])
    replies = {
        "image inspect": (0, inspection),
        "--entrypoint sh": (0, "1000\n1001"),
        "--entrypoint python3": (0, fingerprint),
        "imagetools inspect": (0, sbom),
    }
    install_fake_docker(tmp_path / "docker", monkeypatch, replies)


def _validate(image: str) -> dict[str, object]:
    return image_provenance.validate(
        image=image,
        candidate_sha="candidate-sha",
        image_digest="sha256:candidate",
        expected_wheel_source="wheel-source",
        expected_wheel_sha256="wheel-sha",
        expected_runtime_base_contract="runtime-contract",
        expected_standard_substrate_contract="standard-contract",
        expected_recipe="recipe",
        expected_parent="registry/base@sha256:parent",
        expected_revision="revision",
    )


def test_validate_requires_labels_runtime_payload_and_sbom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _docker(
        tmp_path, monkeypatch, labels=_labels(), fingerprint="wheel-source", sbom='{"SPDX": {}}'
    )

    evidence = _validate("registry/image@sha256:candidate")

    assert evidence["errors"] == []
    assert evidence["candidate"] == {"sha": "candidate-sha", "image_digest": "sha256:candidate"}
    assert evidence["identity"] == {"uid": 1000, "gid": 1001}
    assert {check["id"] for check in evidence["checks"]} == {
        "provenance.exact-digest",
        "provenance.labels",
        "provenance.runtime-wheel-source",
        "provenance.sbom",
    }


def test_validate_reports_missing_shared_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    labels = _labels()
    labels.pop("io.booley.build.origin")
    _docker(tmp_path, monkeypatch, labels=labels, fingerprint="wrong", sbom="{}")

    evidence = _validate("registry/image:mutable")

    assert "image reference is not bound to the expected digest" in evidence["errors"]
    assert "label io.booley.build.origin differs from the expected value" in evidence["errors"]
    assert "installed wheel-source fingerprint differs" in evidence["errors"]
    assert "image has no attached SBOM attestation" in evidence["errors"]
