from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from tests.fake_docker_executable import install_fake_docker

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / ".github/scripts"))

from release_validation import image_provenance

_INPUT_HASH = "a" * 64
_WHEEL_SOURCE = "b" * 64
_WHEEL_SHA256 = "c" * 64
_PARENT = f"registry/base@sha256:{'d' * 64}"
_IMAGE_ID = f"sha256:{'e' * 64}"
_CANDIDATE_DIGEST = f"sha256:{'f' * 64}"


def _labels() -> dict[str, str]:
    return {
        "io.booley.provenance.schema": "3",
        "io.booley.artifact.role": "wheel-overlay",
        "io.booley.artifact.effective-inputs": _WHEEL_SOURCE,
        "io.booley.wheel.source-fingerprint": _WHEEL_SOURCE,
        "io.booley.wheel.sha256": _WHEEL_SHA256,
        "io.booley.runtime-base.contract": "runtime-contract",
        "io.booley.standard-substrate.contract": "standard-contract",
        "io.booley.build.recipe-fingerprint": "recipe",
        "io.booley.build.parent-artifact-kind": "registry-digest",
        "io.booley.build.parent-artifact": _PARENT,
        "io.booley.build.origin": "registry",
        "org.opencontainers.image.version": "0.6.0",
        "org.opencontainers.image.revision": "revision",
        "io.booley.image.schema": "1",
        "io.booley.image.input-hash": _INPUT_HASH,
        "io.booley.image.parent-id": _PARENT,
    }


def _docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    labels: dict[str, str],
    fingerprint: str,
    sbom: str,
    env: list[str] | None = None,
) -> None:
    """A Docker CLI that answers the four reads of one image."""
    config: dict[str, object] = {"Labels": labels}
    if env is not None:
        config["Env"] = env
    inspection = json.dumps([{"Id": _IMAGE_ID, "Config": config}])
    replies = {
        "image inspect": (0, inspection),
        "--entrypoint sh": (0, "1000\n1001"),
        "--entrypoint python3": (0, fingerprint),
        "imagetools inspect": (0, sbom),
    }
    install_fake_docker(tmp_path / "docker", monkeypatch, replies)


def _validate(image: str, *, flavor: str = "standard") -> dict[str, object]:
    return image_provenance.validate(
        image=image,
        candidate_sha="candidate-sha",
        image_digest=_CANDIDATE_DIGEST,
        expected_wheel_source=_WHEEL_SOURCE,
        expected_wheel_sha256=_WHEEL_SHA256,
        expected_runtime_base_contract="runtime-contract",
        expected_standard_substrate_contract="standard-contract",
        expected_recipe="recipe",
        expected_parent=_PARENT,
        expected_revision="revision",
        expected_version="0.6.0",
        expected_input_hash=_INPUT_HASH,
        expected_flavor=flavor,
    )


def test_validate_requires_labels_runtime_payload_and_sbom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _docker(
        tmp_path,
        monkeypatch,
        labels=_labels(),
        fingerprint=_WHEEL_SOURCE,
        sbom='{"SPDX": {}}',
        env=["BOOLEY_SANDBOX_FLAVOR=riscv"],
    )

    evidence = _validate(f"registry/image@{_CANDIDATE_DIGEST}", flavor="riscv")

    assert evidence["errors"] == []
    assert evidence["candidate"] == {"sha": "candidate-sha", "image_digest": _CANDIDATE_DIGEST}
    assert evidence["identity"] == {"uid": 1000, "gid": 1001}
    assert {check["id"] for check in evidence["checks"]} == {
        "provenance.exact-digest",
        "provenance.labels",
        "provenance.image-contract",
        "provenance.runtime-wheel-source",
        "provenance.sbom",
    }


def test_validate_reports_missing_shared_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    labels = _labels()
    labels.pop("io.booley.build.origin")
    labels["io.booley.image.input-hash"] = "0" * 64
    _docker(
        tmp_path,
        monkeypatch,
        labels=labels,
        fingerprint="wrong",
        sbom="{}",
        env=["BOOLEY_SANDBOX_FLAVOR=riscv"],
    )

    evidence = _validate("registry/image:mutable", flavor="standard")

    assert "image reference is not bound to the expected digest" in evidence["errors"]
    assert "label io.booley.build.origin differs from the expected value" in evidence["errors"]
    assert "label io.booley.image.input-hash differs from the expected value" in evidence["errors"]
    assert any("sandbox_flavor" in err or "flavor" in err for err in evidence["errors"])
    assert "provenance.image-contract" not in {check["id"] for check in evidence["checks"]}
    assert "installed wheel-source fingerprint differs" in evidence["errors"]
    assert "image has no attached SBOM attestation" in evidence["errors"]

    bad_schema = _labels()
    bad_schema["io.booley.image.schema"] = "unknown"
    _docker(
        tmp_path, monkeypatch, labels=bad_schema, fingerprint=_WHEEL_SOURCE, sbom='{"SPDX": {}}'
    )
    bad_schema_ev = _validate(f"registry/image@{_CANDIDATE_DIGEST}", flavor="standard")
    assert any(
        err.startswith("schema-1 image contract invalid:") for err in bad_schema_ev["errors"]
    )

    local_parent = _labels()
    local_parent["io.booley.image.parent-id"] = f"sha256:{'a' * 64}"
    local_parent["org.opencontainers.image.version"] = "unknown"
    _docker(
        tmp_path, monkeypatch, labels=local_parent, fingerprint=_WHEEL_SOURCE, sbom='{"SPDX": {}}'
    )
    local_ev = _validate(f"registry/image@{_CANDIDATE_DIGEST}", flavor="standard")
    assert "schema-1 parent-id is not the expected registry digest" in local_ev["errors"]
    assert "schema-1 retained version differs from the expected value" in local_ev["errors"]
