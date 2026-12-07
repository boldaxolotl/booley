"""Sandbox Image selection and embedded Booley identity contracts."""

from __future__ import annotations

import pytest

from booley.core.boundary import BoundaryError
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
                    "Labels": {"io.booley.provenance.schema": "3"},
                    "Env": ["BOOLEY_VERSION=1.2.3", "EMPTY=", "MALFORMED"],
                },
            },
            {"io.booley.provenance.schema": "3"},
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


_SELECTION_LABELS = {
    "role": identity.LABEL_ARTIFACT_ROLE,
    "inputs": identity.LABEL_EFFECTIVE_INPUTS,
    "recipe": identity.LABEL_RECIPE_FINGERPRINT,
    "parent_kind": identity.LABEL_PARENT_ARTIFACT_KIND,
    "parent": identity.LABEL_PARENT_ARTIFACT,
    "runtime": identity.LABEL_RUNTIME_BASE_CONTRACT,
    "standard": identity.LABEL_STANDARD_SUBSTRATE_CONTRACT,
    "schema": identity.LABEL_SCHEMA,
}


_SELECTION_CASES = {
    "equal-stamps": ({}, ("f", "f"), None, "match"),
    "inherited-recipe": ({"recipe": "changed"}, ("f", "f"), None, "recipe"),
    "project-inputs": ({"inputs": "changed"}, ("f", "f"), None, "inputs"),
    "wheel-inputs": ({"role": "wheel-overlay", "inputs": "changed"}, ("f", "f"), None, "match"),
    "role": ({"role": "wheel-overlay"}, ("f", "f"), None, "role"),
    "parent-kind": ({"parent_kind": "registry-digest"}, ("f", "f"), None, "parent_kind"),
    "runtime-contract": ({"runtime": "changed"}, ("f", "f"), None, "runtime"),
    "standard-contract": ({"standard": "changed"}, ("f", "f"), None, "standard"),
    "different-stamps": ({}, ("f", "e"), None, "selection_fingerprint"),
    "flavor-both": ({}, ("f", "f"), "riscv", "sandbox_flavor"),
    "flavor-one": ({}, ("f", None), "riscv", "sandbox_flavor"),
    "flavor-neither": ({}, (None, None), "riscv", "sandbox_flavor"),
    "absent-standard": ({}, ("f", "f"), "standard", "match"),
    "literal-empty": ({}, ("f", "f"), "", "sandbox_flavor"),
    "literal-unknown": ({}, ("f", "f"), "unknown", "sandbox_flavor"),
    "literal-custom": ({}, ("f", "f"), "custom", "sandbox_flavor"),
    "registry-equal": ({"parent": "registry@sha256:abc"}, (None, None), None, "match"),
    "registry-different": (
        {"parent": "registry@sha256:def"},
        (None, None),
        None,
        "registry_parent",
    ),
    "registry-missing": ({"parent": ""}, (None, None), None, "unknown"),
    "one-stamp": ({}, ("f", None), None, "unknown"),
    "one-stamp-recipe": ({"recipe": "changed"}, ("f", None), None, "recipe"),
    "malformed": ({}, ("malformed", "f"), None, "unknown"),
    "old-schema": ({"schema": "2"}, ("f", "f"), None, "unknown"),
    "nonfinal-stamped": ({"role": "runtime-base"}, ("f", "f"), None, "unknown"),
    "malformed-before-flavor": ({}, ("malformed", "f"), "riscv", "unknown"),
}


@pytest.mark.parametrize(
    "changes,stamps,flavor,expected", _SELECTION_CASES.values(), ids=_SELECTION_CASES
)
def test_final_selection_rules(changes, stamps, flavor, expected):
    fields = {
        "role": "wheel-overlay" if "parent" in changes else "project-overlay",
        "inputs": "inputs",
        "recipe": "recipe",
        "parent_kind": "registry-digest" if "parent" in changes else "local-image-id",
        "parent": "registry@sha256:abc",
        "runtime": "runtime",
        "standard": "standard",
        "schema": "3",
    }
    left = dict(fields)
    if "inputs" in changes and changes.get("role") == "wheel-overlay":
        left["role"] = "wheel-overlay"
    if changes.get("role") == "runtime-base":
        left["role"] = "runtime-base"
    images = {}
    for name, values, stamp, environment in zip(
        ("issued", "configured"),
        (left, fields | changes),
        stamps,
        ({}, {} if flavor is None else {identity.ENV_SANDBOX_FLAVOR: flavor}),
        strict=True,
    ):
        labels = {_SELECTION_LABELS[field]: value for field, value in values.items()}
        if stamp is not None:
            labels[identity.LABEL_LOGICAL_SELECTION_FINGERPRINT] = (
                stamp * 64 if len(stamp) == 1 else stamp
            )
        images[name] = _metadata(
            name, image_id="sha256:" + name, labels=labels, environment=environment
        )
    result = identity.compare_logical_selection("issued", "configured", images.get)
    status = expected if expected in {"match", "unknown"} else "mismatch"
    assert result.status == status
    if status == "mismatch":
        detail = {
            "recipe": "recipe_fingerprint",
            "inputs": "effective_inputs",
            "runtime": "runtime_base_contract",
            "standard": "standard_substrate_contract",
        }
        assert detail.get(expected, expected) in result.detail


def test_final_selection_never_walks_parents():
    calls = []

    def inspect(reference):
        calls.append(reference)
        return _metadata(
            reference,
            image_id=reference,
            labels={
                identity.LABEL_SCHEMA: identity.PROVENANCE_SCHEMA,
                identity.LABEL_ARTIFACT_ROLE: "wheel-overlay",
                identity.LABEL_RECIPE_FINGERPRINT: "recipe",
                identity.LABEL_PARENT_ARTIFACT_KIND: "local-image-id",
                identity.LABEL_PARENT_ARTIFACT: "parent",
            },
        )

    result = identity.compare_logical_selection("issued", "configured", inspect)
    assert calls == ["issued", "configured"]
    assert result.status is Status.UNKNOWN


@pytest.mark.parametrize(
    "with_nodes,parent,expected",
    [
        (False, "", "1eda4eb81bcc607229beac648e80b5a07ce75779a82b3dda5d4991a67870979c"),
        (
            False,
            "registry-parent",
            "1eda4eb81bcc607229beac648e80b5a07ce75779a82b3dda5d4991a67870979c",
        ),
        (True, "", "514e2db26e807d1dec453d4eacbbd7029d4b256054209f271b7ce888a6c44d14"),
        (
            True,
            "registry-parent",
            "6b348a8dd84e4876bb11c5d60b4eebd4fc2153c8c7bd7804ae38121257e0e6b8",
        ),
    ],
)
def test_logical_selection_fingerprint_chain_golden(with_nodes, parent, expected):
    nodes = [
        ("runtime-base", "runtime-inputs", "runtime-recipe", "runtime-v1", ""),
        ("standard-substrate", "standard-inputs", "standard-recipe", "runtime-v1", "standard-v1"),
        ("wheel-overlay", "", "wheel-recipe", "runtime-v1", "standard-v1"),
    ]
    assert (
        identity.logical_selection_fingerprint_for_chain(
            "booley-sandbox", nodes if with_nodes else [], initial_parent_key=parent
        )
        == expected
    )


def test_existing_layout_derivative_never_matches_configured_image() -> None:
    fingerprint = "1" * 64
    layout_image = _metadata(
        "layout",
        image_id="sha256:" + "a" * 64,
        labels={
            identity.LABEL_SCHEMA: identity.PROVENANCE_SCHEMA,
            identity.LABEL_ARTIFACT_ROLE: "project-data-layout",
            identity.LABEL_RECIPE_FINGERPRINT: "layout-recipe",
            identity.LABEL_LOGICAL_SELECTION_FINGERPRINT: fingerprint,
        },
    )
    configured_image = _metadata(
        "configured",
        image_id="sha256:" + "b" * 64,
        labels={
            identity.LABEL_SCHEMA: identity.PROVENANCE_SCHEMA,
            identity.LABEL_ARTIFACT_ROLE: "wheel-overlay",
            identity.LABEL_RECIPE_FINGERPRINT: "wheel-recipe",
            identity.LABEL_LOGICAL_SELECTION_FINGERPRINT: fingerprint,
        },
    )
    records = {"layout": layout_image, "configured": configured_image}

    result = identity.compare_logical_selection("layout", "configured", records.get)

    assert result.status is Status.MISMATCH
    assert "role" in result.detail
