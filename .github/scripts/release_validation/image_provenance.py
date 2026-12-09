"""Validate shared provenance labels and the SBOM for an exact release image."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

from booley.runtime.images.image_contract import (
    IMAGE_SCHEMA,
    LABEL_IMAGE_INPUT_HASH,
    LABEL_IMAGE_PARENT_ID,
    LABEL_IMAGE_SCHEMA,
    ImageContractError,
    ImageLayer,
    ParentIdKind,
    SandboxFlavor,
    decode_docker_image_contract,
)


def _docker_text(arguments: list[str], *, timeout: int = 300) -> str:
    result = subprocess.run(
        ["docker", *arguments], capture_output=True, text=True, check=False, timeout=timeout
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "docker command failed"
        raise RuntimeError(detail)
    return result.stdout.strip()


def _docker_json(arguments: list[str]) -> object:
    return json.loads(_docker_text(arguments))


def _inspect_image(image: str) -> tuple[object, dict[str, str]]:
    document = _docker_json(["image", "inspect", image])
    if not isinstance(document, list) or len(document) != 1:
        raise ValueError("Docker must return exactly one image inspection")
    row = document[0]
    if not isinstance(row, dict) or not isinstance(row.get("Config"), dict):
        raise ValueError("Docker image inspection has no Config object")
    labels = row["Config"].get("Labels")
    if not isinstance(labels, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in labels.items()
    ):
        raise ValueError("Docker image inspection has no string labels")
    return document, labels


def _runtime_identity(image: str) -> dict[str, int]:
    output = _docker_text(
        ["run", "--rm", "--network", "none", "--entrypoint", "sh", image, "-c", "id -u; id -g"]
    )
    values = output.splitlines()
    if len(values) != 2 or any(not value.isdigit() for value in values):
        raise ValueError(f"image returned invalid uid/gid output: {output!r}")
    return {"uid": int(values[0]), "gid": int(values[1])}


def _runtime_wheel_source_fingerprint(image: str) -> str:
    return _docker_text(
        [
            "run",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
            "python3",
            image,
            "-I",
            "-c",
            "from booley.runtime.images.build_stamp import embedded_wheel_source_fingerprint; "
            "print(embedded_wheel_source_fingerprint() or '')",
        ]
    )


def _sbom_summary(image: str) -> dict[str, object]:
    raw = _docker_text(
        ["buildx", "imagetools", "inspect", image, "--format", "{{ json .SBOM }}"], timeout=600
    )
    document = json.loads(raw)
    present = bool(document)
    if isinstance(document, dict):
        sections = sorted(str(key) for key in document)
    else:
        sections = []
    return {"present": present, "sections": sections}


def validate(
    *,
    image: str,
    candidate_sha: str,
    image_digest: str,
    expected_wheel_source: str,
    expected_wheel_sha256: str,
    expected_runtime_base_contract: str,
    expected_standard_substrate_contract: str,
    expected_recipe: str,
    expected_parent: str,
    expected_revision: str,
    expected_version: str,
    expected_input_hash: str,
    expected_flavor: str,
) -> dict[str, object]:
    document, labels = _inspect_image(image)
    expected_labels = _expected_labels(
        expected_wheel_source,
        expected_wheel_sha256,
        expected_runtime_base_contract,
        expected_standard_substrate_contract,
        expected_recipe,
        expected_parent,
        expected_revision,
        expected_version,
        expected_input_hash,
    )
    checks: list[dict[str, str]] = []
    errors: list[str] = []
    _check_digest(image, image_digest, checks, errors)
    _check_labels(labels, expected_labels, checks, errors)
    _check_image_contract(image, document, expected_labels, expected_flavor, checks, errors)
    _check_runtime_wheel(image, expected_wheel_source, checks, errors)
    sbom = _check_sbom(image, checks, errors)
    return {
        "schema": 1,
        "candidate": {"sha": candidate_sha, "image_digest": image_digest},
        "identity": _runtime_identity(image),
        "checks": checks,
        "labels": {name: labels.get(name) for name in expected_labels},
        "sbom": sbom,
        "errors": errors,
    }


def _expected_labels(
    wheel_source: str,
    wheel_sha256: str,
    runtime_base_contract: str,
    standard_substrate_contract: str,
    recipe: str,
    parent: str,
    revision: str,
    version: str,
    input_hash: str,
) -> dict[str, str]:
    return {
        "io.booley.provenance.schema": "3",
        "io.booley.artifact.role": "wheel-overlay",
        "io.booley.artifact.effective-inputs": wheel_source,
        "io.booley.wheel.source-fingerprint": wheel_source,
        "io.booley.wheel.sha256": wheel_sha256,
        "io.booley.runtime-base.contract": runtime_base_contract,
        "io.booley.standard-substrate.contract": standard_substrate_contract,
        "io.booley.build.recipe-fingerprint": recipe,
        "io.booley.build.parent-artifact-kind": "registry-digest",
        "io.booley.build.parent-artifact": parent,
        "io.booley.build.origin": "registry",
        "org.opencontainers.image.version": version,
        "org.opencontainers.image.revision": revision,
        LABEL_IMAGE_SCHEMA: IMAGE_SCHEMA,
        LABEL_IMAGE_INPUT_HASH: input_hash,
        LABEL_IMAGE_PARENT_ID: parent,
    }


def _check_image_contract(
    image: str,
    document: object,
    expected: dict[str, str],
    expected_flavor: str,
    checks: list[dict[str, str]],
    errors: list[str],
) -> None:
    before = len(errors)
    try:
        decoded = decode_docker_image_contract(image, document, layer=ImageLayer.WHEEL_OVERLAY)
    except ImageContractError as exc:
        errors.append(f"schema-1 image contract invalid: {exc}")
        return
    if decoded.input_hash != expected[LABEL_IMAGE_INPUT_HASH]:
        errors.append("schema-1 input_hash differs from the expected value")
    if (
        decoded.parent is None
        or decoded.parent.kind is not ParentIdKind.REGISTRY_DIGEST
        or decoded.parent.canonical != expected[LABEL_IMAGE_PARENT_ID]
    ):
        errors.append("schema-1 parent-id is not the expected registry digest")
    if decoded.retained.sandbox_flavor is not SandboxFlavor(expected_flavor):
        errors.append("schema-1 sandbox_flavor differs from the expected flavor")
    retained_map = (
        ("version", decoded.retained.version, "org.opencontainers.image.version"),
        ("revision", decoded.retained.revision, "org.opencontainers.image.revision"),
        (
            "wheel_source_fingerprint",
            decoded.retained.wheel_source_fingerprint,
            "io.booley.wheel.source-fingerprint",
        ),
        ("wheel_sha256", decoded.retained.wheel_sha256, "io.booley.wheel.sha256"),
        (
            "runtime_base_contract",
            decoded.retained.runtime_base_contract,
            "io.booley.runtime-base.contract",
        ),
        (
            "standard_substrate_contract",
            decoded.retained.standard_substrate_contract,
            "io.booley.standard-substrate.contract",
        ),
    )
    for name, actual, label_key in retained_map:
        if actual != expected[label_key]:
            errors.append(f"schema-1 retained {name} differs from the expected value")
    if len(errors) == before:
        checks.append({"id": "provenance.image-contract", "status": "pass"})


def _check_digest(
    image: str, expected: str, checks: list[dict[str, str]], errors: list[str]
) -> None:
    if image.rpartition("@")[2] != expected:
        errors.append("image reference is not bound to the expected digest")
    else:
        checks.append({"id": "provenance.exact-digest", "status": "pass"})


def _check_labels(
    labels: dict[str, str],
    expected: dict[str, str],
    checks: list[dict[str, str]],
    errors: list[str],
) -> None:
    for name, value in expected.items():
        if labels.get(name) != value:
            errors.append(f"label {name} differs from the expected value")
    if not any(error.startswith("label ") for error in errors):
        checks.append({"id": "provenance.labels", "status": "pass"})


def _check_runtime_wheel(
    image: str, expected: str, checks: list[dict[str, str]], errors: list[str]
) -> None:
    if _runtime_wheel_source_fingerprint(image) != expected:
        errors.append("installed wheel-source fingerprint differs")
    else:
        checks.append({"id": "provenance.runtime-wheel-source", "status": "pass"})


def _check_sbom(image: str, checks: list[dict[str, str]], errors: list[str]) -> dict[str, object]:
    sbom = _sbom_summary(image)
    if not sbom["present"]:
        errors.append("image has no attached SBOM attestation")
    else:
        checks.append({"id": "provenance.sbom", "status": "pass"})
    return sbom


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True)
    parser.add_argument("--candidate-sha", required=True)
    parser.add_argument("--image-digest", required=True)
    parser.add_argument("--expected-wheel-source", required=True)
    parser.add_argument("--expected-wheel-sha256", required=True)
    parser.add_argument("--expected-runtime-base-contract", required=True)
    parser.add_argument("--expected-standard-substrate-contract", required=True)
    parser.add_argument("--expected-recipe", required=True)
    parser.add_argument("--expected-parent", required=True)
    parser.add_argument("--expected-revision", required=True)
    parser.add_argument("--expected-version", required=True)
    parser.add_argument("--expected-input-hash", required=True)
    parser.add_argument("--expected-flavor", choices=("standard", "riscv"), required=True)
    parser.add_argument("--evidence", required=True, type=Path)
    args = parser.parse_args()
    evidence = validate(
        image=args.image,
        candidate_sha=args.candidate_sha,
        image_digest=args.image_digest,
        expected_wheel_source=args.expected_wheel_source,
        expected_wheel_sha256=args.expected_wheel_sha256,
        expected_runtime_base_contract=args.expected_runtime_base_contract,
        expected_standard_substrate_contract=args.expected_standard_substrate_contract,
        expected_recipe=args.expected_recipe,
        expected_parent=args.expected_parent,
        expected_revision=args.expected_revision,
        expected_version=args.expected_version,
        expected_input_hash=args.expected_input_hash,
        expected_flavor=args.expected_flavor,
    )
    args.evidence.parent.mkdir(parents=True, exist_ok=True)
    args.evidence.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    for error in evidence["errors"]:
        print(f"ERROR: {error}")
    return 1 if evidence["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
