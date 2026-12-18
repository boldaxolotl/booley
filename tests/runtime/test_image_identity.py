"""Sandbox Image selection and embedded Booley identity contracts."""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.config.sandbox import project_image_name_for_identity
from booley.core.boundary import BoundaryError
from booley.runtime.images import image_contract, image_provenance
from booley.runtime.images import image_identity as identity
from booley.runtime.images.image_identity import Status


def _metadata(
    reference: str,
    *,
    image_id: str,
    labels: dict[str, str],
    environment: dict[str, str] | None = None,
) -> identity.ImageMetadata:
    return identity.ImageMetadata(reference, image_id, labels, environment or {}, ())


def test_unavailable_build_values_and_ambiguous_payload_environment_read_as_absent() -> None:
    metadata = _metadata(
        "issued",
        image_id="sha256:issued",
        labels={
            "org.opencontainers.image.version": "unknown",
            "org.opencontainers.image.revision": "",
            "io.booley.wheel.source-fingerprint": "unknown",
        },
        environment={"BOOLEY_PAYLOAD_FINGERPRINT": "wheel-not-payload"},
    )

    assert identity.build_identity(metadata) == identity.BooleyBuildIdentity(
        None, None, None, None
    )


def _build(text: str) -> identity.BooleyBuildIdentity:
    """Parse ``"<version> <revision> <payload> <wheel>"``; ``-`` stands for an absent value."""
    return identity.BooleyBuildIdentity(*(None if word == "-" else word for word in text.split()))


_M, _X, _U = Status.MATCH, Status.MISMATCH, Status.UNKNOWN
_FRAGMENTS = ("revision abc123 -> def456", "wheel_source_fingerprint wheel-new -> wheel-old")
_BUILD_COMPARISONS = [
    # The wheel fingerprint decides despite the revision; a typed payload meets a legacy one.
    ("1.0 abc123 - wheel", "1.0 def456 - wheel", _M, ()),
    ("1.0 abc123 payload wheel", "1.0 abc123 payload -", _M, ()),
    ("1.0 abc123 payload wheel", "1.0 def456 other -", _X, ()),
    ("1.0 abc123+dirty - wheel", "1.0 abc123 payload -", _U, ()),
    ("1.0 abc123 - wheel-new", "1.0 def456 - wheel-old", _X, _FRAGMENTS),
    # A payload fingerprint compares only with a payload fingerprint.
    ("1.0 - payload -", "1.0 - payload -", _M, ()),
    ("1.0 - payload -", "1.0 - - payload", _U, ()),
    # Revision prefixes match; a dirty revision is not comparable.
    ("1.0 abc123 - -", "1.0 abc123def - -", _M, ()),
    ("1.0 abc123 - -", "1.0 abc123+dirty - -", _U, ()),
]


@pytest.mark.parametrize("expected,observed,status,detail", _BUILD_COMPARISONS)
def test_build_identity_comparison(
    expected: str, observed: str, status: Status, detail: tuple[str, ...]
) -> None:
    result = identity.compare_build_identity(_build(expected), _build(observed))

    assert result.status is status
    assert all(fragment in result.detail for fragment in detail)


@pytest.mark.parametrize(
    "record,labels,environment,layers",
    [
        (
            {
                "Id": "sha256:issued",
                "Config": {
                    "Labels": {"io.booley.image.schema": "1"},
                    "Env": ["BOOLEY_VERSION=1.2.3", "EMPTY=", "MALFORMED"],
                },
            },
            {"io.booley.image.schema": "1"},
            {"BOOLEY_VERSION": "1.2.3", "EMPTY": ""},
            (),
        ),
        (
            {"Id": "sha256:issued", "RootFS": {"Layers": ["sha256:a", "sha256:b"]}},
            {},
            {},
            ("sha256:a", "sha256:b"),
        ),
        ({"Id": "sha256:x", "Config": None}, {}, {}, ()),
        ({"Id": "sha256:x", "Config": {"Labels": None, "Env": None}}, {}, {}, ()),
        ({"Id": "sha256:x", "RootFS": {"Type": "layers"}}, {}, {}, ()),
    ],
)
def test_decode_docker_document(
    record: dict[str, object],
    labels: dict[str, str],
    environment: dict[str, str],
    layers: tuple[str, ...],
) -> None:
    decoded = identity.decode_image_metadata("issued", [record])

    assert (decoded.labels, decoded.environment, decoded.layers) == (labels, environment, layers)


def test_decode_malformed_docker_document_raises() -> None:
    malformed: list[object] = [
        {"Id": "sha256:x"},
        [],
        [{"Id": "sha256:x"}, {"Id": "sha256:y"}],
        ["not-a-record"],
        [{"Id": 3}],
        [{"Id": "sha256:x", "Config": "text"}],
        [{"Id": "sha256:x", "RootFS": None}],
        [{"Id": "sha256:x", "RootFS": {"Layers": [1]}}],
        [{"Id": "sha256:x", "RootFS": {"Layers": "layer"}}],
    ]
    for document in malformed:
        with pytest.raises(BoundaryError):
            identity.decode_image_metadata("issued", document)


def test_label_reads_blank_as_absent() -> None:
    metadata = identity.ImageMetadata("r", "sha256:x", {"a": " v ", "b": "  ", "c": ""}, {}, ())

    assert (metadata.label("a"), metadata.label("b"), metadata.label("c")) == ("v", None, None)
    assert metadata.label("missing") is None


_LOCAL_A = "sha256:" + "a" * 64
_LOCAL_B = "sha256:" + "b" * 64
_REG_A = "registry/base@sha256:" + "c" * 64
_REG_B = "registry/base@sha256:" + "d" * 64
_HASH_A = "1" * 64
_HASH_B = "2" * 64
_WHEEL_A = "3" * 64
_WHEEL_B = "4" * 64

_SELECTION_CASES: dict[str, tuple[dict[str, str | None], dict[str, str | None], str]] = {
    "equal-stamps": ({}, {}, "match"),
    "same-parent-same-wheel-drift": ({}, {"input_hash": _HASH_B}, "input_hash"),
    "wheel-only-rebuild": ({}, {"input_hash": _HASH_B, "wheel": _WHEEL_B}, "unknown"),
    "local-parent-rebuild": ({}, {"input_hash": _HASH_B, "parent": _LOCAL_B}, "unknown"),
    "flavor-mismatch": ({}, {"flavor": "riscv"}, "sandbox_flavor"),
    "absent-standard": ({}, {"flavor": "standard"}, "match"),
    "literal-empty": ({}, {"flavor": ""}, "unknown"),
    "literal-unknown": ({}, {"flavor": "unknown"}, "unknown"),
    "literal-custom": ({}, {"flavor": "custom"}, "unknown"),
    "runtime-contract": ({}, {"runtime": "changed"}, "runtime_base_contract"),
    "standard-contract": ({}, {"standard": "changed"}, "standard_substrate_contract"),
    "registry-equal": ({"parent": _REG_A}, {"parent": _REG_A}, "match"),
    "registry-different": ({"parent": _REG_A}, {"parent": _REG_B}, "parent_id"),
    "root-vs-overlay": ({"parent": None}, {"parent": _LOCAL_A}, "parent"),
    "missing-schema": ({}, {"schema": None}, "unknown"),
    "old-schema": ({}, {"schema": "2"}, "unknown"),
}


def _selection_metadata(name: str, values: dict[str, str | None]) -> identity.ImageMetadata:
    labels: dict[str, str] = {}
    mapping = {
        "schema": image_contract.LABEL_IMAGE_SCHEMA,
        "input_hash": image_contract.LABEL_IMAGE_INPUT_HASH,
        "parent": image_contract.LABEL_IMAGE_PARENT_ID,
        "wheel": image_provenance.LABEL_WHEEL_SOURCE_FINGERPRINT,
        "runtime": image_provenance.LABEL_RUNTIME_BASE_CONTRACT,
        "standard": image_provenance.LABEL_STANDARD_SUBSTRATE_CONTRACT,
    }
    for key, label in mapping.items():
        val = values.get(key)
        if val is not None:
            labels[label] = val
    env = (
        {}
        if values.get("flavor") is None
        else {image_provenance.ENV_SANDBOX_FLAVOR: values["flavor"] or ""}
    )
    return _metadata(
        name, image_id=_LOCAL_A if name == "issued" else _LOCAL_B, labels=labels, environment=env
    )


@pytest.mark.parametrize(
    "left_changes,right_changes,expected", _SELECTION_CASES.values(), ids=_SELECTION_CASES
)
def test_final_selection_rules(
    left_changes: dict[str, str | None], right_changes: dict[str, str | None], expected: str
) -> None:
    base: dict[str, str | None] = {
        "schema": "1",
        "input_hash": _HASH_A,
        "parent": _LOCAL_A,
        "wheel": _WHEEL_A,
        "runtime": "runtime",
        "standard": "standard",
        "flavor": None,
    }
    images = {
        "issued": _selection_metadata("issued", base | left_changes),
        "configured": _selection_metadata("configured", base | right_changes),
    }
    result = image_contract.compare_logical_selection("issued", "configured", images.get)
    status = expected if expected in {"match", "unknown"} else "mismatch"
    assert result.status == status
    if status == "mismatch":
        assert expected in result.detail


def test_final_selection_never_walks_parents() -> None:
    calls: list[str] = []

    def inspect(reference: str) -> identity.ImageMetadata:
        assert reference in {"issued", "configured"}, f"unexpected parent inspection: {reference}"
        calls.append(reference)
        return _metadata(
            reference,
            image_id=_LOCAL_A if reference == "issued" else _LOCAL_B,
            labels={
                image_contract.LABEL_IMAGE_SCHEMA: image_contract.IMAGE_SCHEMA,
                image_contract.LABEL_IMAGE_INPUT_HASH: _HASH_A
                if reference == "issued"
                else _HASH_B,
                image_contract.LABEL_IMAGE_PARENT_ID: _img("e")
                if reference == "issued"
                else _img("f"),
            },
        )

    result = image_contract.compare_logical_selection("issued", "configured", inspect)
    assert calls == ["issued", "configured"]
    assert result.status is Status.UNKNOWN


def _hex(ch: str) -> str:
    return ch * 64


def _img(ch: str) -> str:
    return f"sha256:{ch * 64}"


def test_schema_v1_parent_id_validation_and_layer_rules() -> None:
    from booley.runtime.images import image_contract as c

    local = c.parse_parent_id(_img("a"))
    assert local == c.ParentReference(c.ParentIdKind.LOCAL_IMAGE_ID, _img("a"), _img("a"))
    for ref, repo in (
        (f"ghcr.io/boldaxolotl/booley-sandbox@{_img('b')}", "ghcr.io/boldaxolotl/booley-sandbox"),
        (f"localhost:5000/booley-sandbox@{_img('c')}", "localhost:5000/booley-sandbox"),
        (f"booley-sandbox@{_img('d')}", "booley-sandbox"),
    ):
        assert c.parse_parent_id(ref) == c.ParentReference(
            c.ParentIdKind.REGISTRY_DIGEST, ref, ref.split("@")[1], repo
        )

    bad_refs = (
        "",
        f" {_img('a')}",
        f"sha256:{'A' * 64}",
        "sha256:abcd",
        f"ghcr.io/boldaxolotl/booley-sandbox:0.6.0@{_img('b')}",
        f"booley-sandbox:0.6.0/sub@{_img('b')}",
        f"localhost:abc/repo@{_img('b')}",
        f"localhost:99999/repo@{_img('b')}",
        f"localhost:05000/repo@{_img('b')}",
        f"GHCR.IO/BoldAxolotl/booley-sandbox@{_img('b')}",
        f"@{_img('b')}",
        f"ghcr.io/a/../b@{_img('b')}",
        f"ghcr.io/a//b@{_img('b')}",
    )
    for bad in bad_refs:
        with pytest.raises(c.ImageContractError):
            c.parse_parent_id(bad)

    assert c.validate_parent_id(c.ImageLayer.RUNTIME_BASE, None) is None
    with pytest.raises(c.ImageContractError):
        c.validate_parent_id(c.ImageLayer.RUNTIME_BASE, _img("a"))
    non_root = (
        c.ImageLayer.STANDARD_SUBSTRATE,
        c.ImageLayer.RISCV_SUBSTRATE,
        c.ImageLayer.PROJECT_SUBSTRATE,
        c.ImageLayer.WHEEL_OVERLAY,
        c.ImageLayer.PROJECT_OVERLAY,
    )
    for layer in non_root:
        with pytest.raises(c.ImageContractError):
            c.validate_parent_id(layer, None)
        assert c.validate_parent_id(layer, _img("e")) == c.ParentReference(
            c.ParentIdKind.LOCAL_IMAGE_ID, _img("e"), _img("e")
        )


def test_schema_v1_metadata_decoding() -> None:
    c = image_contract

    inputs = c.LayerInputs(
        c.ImageLayer.WHEEL_OVERLAY,
        c.SandboxFlavor.RISCV,
        _hex("a"),
        parent_id=_img("1"),
        wheel_source_fingerprint=_hex("b"),
    )
    v1 = c.build_contract_labels(inputs)
    labels = {
        identity.LABEL_VERSION: "0.6.0",
        identity.LABEL_REVISION: "abc1234",
        image_provenance.LABEL_WHEEL_SOURCE_FINGERPRINT: _hex("b"),
        c.LABEL_WHEEL_SHA256: _hex("e"),
        image_provenance.LABEL_RUNTIME_BASE_CONTRACT: "rb-1",
        image_provenance.LABEL_STANDARD_SUBSTRATE_CONTRACT: "ss-1",
        **v1,
    }
    doc = [
        {"Id": _img("2"), "Config": {"Labels": labels, "Env": [f"{c.ENV_SANDBOX_FLAVOR}=riscv"]}}
    ]
    decoded = c.decode_docker_image_contract(
        "booley-sandbox-riscv:latest", doc, layer=inputs.layer
    )
    assert decoded.schema == c.IMAGE_SCHEMA and decoded.input_hash == v1[c.LABEL_IMAGE_INPUT_HASH]
    assert decoded.retained.sandbox_flavor is c.SandboxFlavor.RISCV
    assert decoded.retained.wheel_sha256 == _hex("e")

    meta = identity.decode_image_metadata("booley-sandbox-riscv:latest", doc)
    assert identity.build_identity(meta).wheel_source_fingerprint == _hex("b")
    assert c.compare_logical_selection("a", "b", {"a": meta, "b": meta}.get).status is Status.MATCH
    assert c.verify_image_contract(meta, inputs) == decoded

    for bad_labels, bad_env in (
        ({k: v for k, v in labels.items() if k != c.LABEL_IMAGE_SCHEMA}, {}),
        (labels | {c.LABEL_IMAGE_SCHEMA: "2"}, {}),
        (labels | {c.LABEL_IMAGE_INPUT_HASH: "not-hex"}, {}),
        (labels | {c.LABEL_IMAGE_PARENT_ID: ""}, {}),
        (labels, {c.ENV_SANDBOX_FLAVOR: ""}),
        (labels, {c.ENV_SANDBOX_FLAVOR: "unknown"}),
        (labels, {c.ENV_SANDBOX_FLAVOR: "custom"}),
    ):
        with pytest.raises(c.ImageContractError):
            c.decode_image_contract(
                _metadata("img", image_id=_img("2"), labels=bad_labels, environment=bad_env),
                layer=inputs.layer,
            )

    wrong_wheel = _metadata(
        "img",
        image_id=_img("2"),
        labels=labels | {identity.LABEL_WHEEL_SOURCE_FINGERPRINT: _hex("f")},
        environment={c.ENV_SANDBOX_FLAVOR: "riscv"},
    )
    with pytest.raises(c.ImageContractError, match="wheel_source_fingerprint"):
        c.verify_image_contract(wrong_wheel, inputs)


def test_managed_tag_ownership_and_project_purge_plan() -> None:
    from booley.runtime.images import image_contract as c

    proj_id = "/work/demo"
    fam, other = (
        project_image_name_for_identity(proj_id),
        project_image_name_for_identity("/work/other"),
    )
    assert c.is_project_managed_tag(proj_id, f"{fam}:latest")
    assert c.is_project_managed_tag(proj_id, f"{fam}-substrate:latest")
    for non_owned in (
        f"{fam}:<none>",
        "<none>:<none>",
        fam,
        f"{fam}:",
        f"{fam}-substrate@{_img('a')}",
        f"{fam}@{_img('b')}",
        "localhost:5000/repo",
        f" {fam}:latest",
        f"{other}:latest",
        "booley-sandbox:latest",
    ):
        assert not c.is_project_managed_tag(proj_id, non_owned)

    E = c.ImageInventoryEntry
    inventory = (
        E(_img("1"), f"{fam}-substrate:latest", 10),
        E(_img("2"), f"{fam}:latest", 14),
        E(_img("3"), f"{fam}-active:latest", 12),
        E(_img("4"), f"{fam}-shared:latest", 11),
        E(_img("4"), f"{other}:latest", 11),
        E(_img("4"), "booley-sandbox:latest", 11),
        E(_img("5"), "ghcr.io/boldaxolotl/booley-sandbox:<none>", 8),
        E(_img("5"), "ghcr.io/boldaxolotl/booley-sandbox:0.6.0", 8),
        E(_img("6"), "ghcr.io/acme/rtl-env:2026", 6),
        E(_img("7"), f"{other}:latest", 9),
        E(_img("8"), "<none>:<none>", 4),
        E(_img("9"), f"{fam}:<none>", 5),
        E(_img("a"), f"{fam}-substrate@{_img('a')}", 5),
        E(_img("b"), f"{fam}@{_img('b')}", 5),
        E(_img("c"), "localhost:5000/repo", 5),
        E(_img("d"), f"{fam}-own-live:latest", 13),
        E(_img("d"), "booley-sandbox:latest", 13),
        E(_img("e"), f"{fam}-dup-a:latest", 10),
        E(_img("e"), f"{fam}-dup-b:latest", 10),
    )
    plan = c.plan_project_purge(
        proj_id,
        inventory,
        in_use_image_ids={_img("3"), _img("4"), _img("d"), _img("e")},
        project_in_use_image_ids={_img("d")},
        owned_state_volumes={"demo-state-old", "demo-state-live"},
        state_volumes={"demo-state-old": False, "demo-state-live": True, "other-state-old": False},
    )
    assert plan.removable_tags == (
        f"{fam}:latest",
        f"{fam}-shared:latest",
        f"{fam}-dup-a:latest",
        f"{fam}-substrate:latest",
    )
    assert plan.retained_in_use_tags == (
        f"{fam}-active:latest",
        f"{fam}-dup-b:latest",
        f"{fam}-own-live:latest",
    )
    assert plan.shared_image_ids == (_img("4"),)
    assert plan.ignored_dangling_ids == (_img("8"), _img("9"), _img("a"), _img("b"), _img("c"))
    assert plan.removable_volumes == ("demo-state-old",)
    assert plan.retained_in_use_volumes == ("demo-state-live",)


def test_read_build_metadata_digest_validates_manifest_digest(tmp_path: Path) -> None:
    metadata = tmp_path / "metadata.json"
    with pytest.raises(image_contract.ImageContractError, match="could not read build metadata"):
        image_contract.read_build_metadata_digest(metadata)
    for raw, match in (
        (b"\xff\xfe", "could not read build metadata"),
        (b"{not-json", "malformed build metadata"),
        (b"[]", "malformed build metadata"),
        (b"{}", "malformed build metadata"),
        (b'{"containerimage.digest": ""}', "malformed build metadata"),
        (b'{"containerimage.digest": "sha256:short"}', "malformed containerimage.digest"),
    ):
        metadata.write_bytes(raw)
        with pytest.raises(image_contract.ImageContractError, match=match):
            image_contract.read_build_metadata_digest(metadata)
    digest = _img("a")
    metadata.write_bytes(f'{{"containerimage.digest": "{digest}"}}'.encode())
    assert image_contract.read_build_metadata_digest(metadata) == digest
