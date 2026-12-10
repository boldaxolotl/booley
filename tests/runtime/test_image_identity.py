"""Sandbox Image selection and embedded Booley identity contracts."""

from __future__ import annotations

from dataclasses import replace

import pytest

from booley.config.sandbox import project_image_name_for_identity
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


class _FakeAdoptionPort:
    """In-memory TagAdoptionPort double recording tag mutations and failures."""

    def __init__(
        self,
        tags: dict[str, str],
        present_ids: set[str],
        *,
        fail_tag_on: set[tuple[str, str]] | None = None,
        fail_remove_on: set[str] | None = None,
        stale_tag_on: set[str] | None = None,
    ) -> None:
        self.tags = dict(tags)
        self.present_ids = set(present_ids)
        self.fail_tag_on = set(fail_tag_on or ())
        self.fail_remove_on = set(fail_remove_on or ())
        self.stale_tag_on = set(stale_tag_on or ())
        self.calls: list[tuple[str, str, str]] = []

    def image_id(self, image: str) -> str | None:
        if image in self.tags:
            return self.tags[image]
        return image if image in self.present_ids else None

    def tag(self, source: str, target: str) -> None:
        self.calls.append(("tag", source, target))
        if (source, target) in self.fail_tag_on:
            raise RuntimeError(f"forced tag failure for {target}")
        if target not in self.stale_tag_on:
            self.tags[target] = source

    def remove_tag(self, image: str) -> None:
        self.calls.append(("remove_tag", image, ""))
        if image in self.fail_remove_on:
            raise RuntimeError(f"forced remove failure for {image}")
        self.tags.pop(image, None)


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


def test_schema_v1_metadata_decoding_and_v3_coexistence() -> None:
    from booley.runtime.images import image_contract as c

    inputs = c.LayerInputs(
        c.ImageLayer.WHEEL_OVERLAY,
        c.SandboxFlavor.RISCV,
        _hex("a"),
        parent_id=_img("1"),
        wheel_source_fingerprint=_hex("b"),
    )
    v1 = c.build_contract_labels(inputs)
    dual = {
        identity.LABEL_SCHEMA: identity.PROVENANCE_SCHEMA,
        identity.LABEL_ARTIFACT_ROLE: "wheel-overlay",
        identity.LABEL_RECIPE_FINGERPRINT: _hex("c"),
        identity.LABEL_PARENT_ARTIFACT_KIND: "local-image-id",
        identity.LABEL_PARENT_ARTIFACT: _img("1"),
        identity.LABEL_LOGICAL_SELECTION_FINGERPRINT: _hex("d"),
        identity.LABEL_VERSION: "0.6.0",
        identity.LABEL_REVISION: "abc1234",
        identity.LABEL_WHEEL_SOURCE_FINGERPRINT: _hex("b"),
        c.LABEL_WHEEL_SHA256: _hex("e"),
        identity.LABEL_RUNTIME_BASE_CONTRACT: "rb-1",
        identity.LABEL_STANDARD_SUBSTRATE_CONTRACT: "ss-1",
        **v1,
    }
    doc = [{"Id": _img("2"), "Config": {"Labels": dual, "Env": [f"{c.ENV_SANDBOX_FLAVOR}=riscv"]}}]
    decoded = c.decode_docker_image_contract(
        "booley-sandbox-riscv:latest", doc, layer=inputs.layer
    )
    assert decoded.schema == c.IMAGE_SCHEMA and decoded.input_hash == v1[c.LABEL_IMAGE_INPUT_HASH]
    assert decoded.retained.sandbox_flavor is c.SandboxFlavor.RISCV
    assert decoded.retained.wheel_sha256 == _hex("e")

    meta = identity.decode_image_metadata("booley-sandbox-riscv:latest", doc)
    assert identity.build_identity(meta).wheel_source_fingerprint == _hex("b")
    assert (
        identity.compare_logical_selection("a", "b", {"a": meta, "b": meta}.get).status
        is Status.MATCH
    )
    assert c.verify_image_contract(meta, inputs) == decoded

    for bad_labels, bad_env in (
        ({k: v for k, v in dual.items() if k != c.LABEL_IMAGE_SCHEMA}, {}),
        (dual | {c.LABEL_IMAGE_SCHEMA: "2"}, {}),
        (dual | {c.LABEL_IMAGE_INPUT_HASH: "not-hex"}, {}),
        (dual | {c.LABEL_IMAGE_PARENT_ID: ""}, {}),
        (dual, {c.ENV_SANDBOX_FLAVOR: ""}),
        (dual, {c.ENV_SANDBOX_FLAVOR: "unknown"}),
        (dual, {c.ENV_SANDBOX_FLAVOR: "custom"}),
    ):
        with pytest.raises(c.ImageContractError):
            c.decode_image_contract(
                _metadata("img", image_id=_img("2"), labels=bad_labels, environment=bad_env),
                layer=inputs.layer,
            )

    wrong_wheel = _metadata(
        "img",
        image_id=_img("2"),
        labels=dual | {identity.LABEL_WHEEL_SOURCE_FINGERPRINT: _hex("f")},
        environment={c.ENV_SANDBOX_FLAVOR: "riscv"},
    )
    with pytest.raises(c.ImageContractError, match="wheel_source_fingerprint"):
        c.verify_image_contract(wrong_wheel, inputs)


def test_dependency_ordered_tag_adoption_and_rollback() -> None:
    from booley.runtime.images import image_contract as c

    L, F = c.ImageLayer, c.SandboxFlavor
    reused_in = c.LayerInputs(L.RUNTIME_BASE, F.STANDARD, _hex("1"))
    reused = c.ReusedLayer("booley-runtime-base:latest", _img("1"), reused_in)
    p_in = c.LayerInputs(L.STANDARD_SUBSTRATE, F.STANDARD, _hex("2"), parent_id=_img("1"))
    c_in = c.LayerInputs(
        L.WHEEL_OVERLAY,
        F.STANDARD,
        _hex("3"),
        parent_id=_img("2"),
        wheel_source_fingerprint=_hex("4"),
    )
    parent = c.StagedLayer(
        "booley-standard-substrate:latest", _img("2"), p_in, reused.managed_tag, _img("1")
    )
    child = c.StagedLayer("booley-sandbox:latest", _img("3"), c_in, parent.managed_tag, _img("2"))
    cur = {reused.managed_tag: reused_in, parent.managed_tag: p_in, child.managed_tag: c_in}

    port = _FakeAdoptionPort(
        {reused.managed_tag: _img("1"), parent.managed_tag: _img("a")}, {_img("2"), _img("3")}
    )
    with pytest.raises(c.StagedRevalidationError):
        c.adopt_staged_layers(
            [child, parent], docker=port, current_inputs=cur.__getitem__, reused=[reused]
        )
    assert port.calls == []

    res = c.adopt_staged_layers(
        [parent, child], docker=port, current_inputs=cur.__getitem__, reused=[reused]
    )
    assert res.adopted == ((parent.managed_tag, _img("2")), (child.managed_tag, _img("3")))
    assert res.prior_tags == ((parent.managed_tag, _img("a")), (child.managed_tag, None))
    assert port.calls == [
        ("tag", _img("2"), parent.managed_tag),
        ("tag", _img("3"), child.managed_tag),
    ]

    m_in = c.LayerInputs(L.PROJECT_SUBSTRATE, F.STANDARD, _hex("5"), parent_id=_img("2"))
    mid = c.StagedLayer("demo-substrate:latest", _img("4"), m_in, parent.managed_tag, _img("2"))
    c3_in = replace(c_in, parent_id=_img("4"))
    child3 = c.StagedLayer("booley-sandbox:latest", _img("3"), c3_in, mid.managed_tag, _img("4"))
    cur3 = cur | {mid.managed_tag: m_in, child3.managed_tag: c3_in}

    mid_port = _FakeAdoptionPort(
        {reused.managed_tag: _img("1"), parent.managed_tag: _img("a")},
        {_img("2"), _img("3"), _img("4")},
        fail_tag_on={(_img("3"), child3.managed_tag)},
    )
    with pytest.raises(RuntimeError, match="forced tag failure"):
        c.adopt_staged_layers(
            [parent, mid, child3],
            docker=mid_port,
            current_inputs=cur3.__getitem__,
            reused=[reused],
        )
    assert mid_port.tags == {reused.managed_tag: _img("1"), parent.managed_tag: _img("a")}
    assert mid_port.calls == [
        ("tag", _img("2"), parent.managed_tag),
        ("tag", _img("4"), mid.managed_tag),
        ("tag", _img("3"), child3.managed_tag),
        ("remove_tag", mid.managed_tag, ""),
        ("tag", _img("a"), parent.managed_tag),
    ]

    verify_port = _FakeAdoptionPort(
        {reused.managed_tag: _img("1"), parent.managed_tag: _img("a")},
        {_img("2"), _img("3"), _img("4")},
        stale_tag_on={mid.managed_tag},
    )
    with pytest.raises(c.ImageContractError, match="verify failed"):
        c.adopt_staged_layers(
            [parent, mid, child3],
            docker=verify_port,
            current_inputs=cur3.__getitem__,
            reused=[reused],
        )
    assert verify_port.tags == {reused.managed_tag: _img("1"), parent.managed_tag: _img("a")}

    rb_port = _FakeAdoptionPort(
        {reused.managed_tag: _img("1"), parent.managed_tag: _img("a")},
        {_img("2"), _img("3"), _img("4")},
        fail_tag_on={(_img("3"), child3.managed_tag)},
        fail_remove_on={mid.managed_tag},
    )
    with pytest.raises(c.TagAdoptionRollbackError, match=mid.managed_tag):
        c.adopt_staged_layers(
            [parent, mid, child3], docker=rb_port, current_inputs=cur3.__getitem__, reused=[reused]
        )
    assert rb_port.tags[parent.managed_tag] == _img("a")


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
    )
    plan = c.plan_project_purge(
        proj_id,
        inventory,
        in_use_image_ids={_img("3")},
        owned_state_volumes={"demo-state-old", "demo-state-live"},
        state_volumes={"demo-state-old": False, "demo-state-live": True, "other-state-old": False},
    )
    assert plan.removable_tags == (
        f"{fam}:latest",
        f"{fam}-shared:latest",
        f"{fam}-substrate:latest",
    )
    assert plan.retained_in_use_tags == (f"{fam}-active:latest",)
    assert plan.shared_image_ids == (_img("4"),)
    assert plan.ignored_dangling_ids == (_img("8"), _img("9"), _img("a"), _img("b"), _img("c"))
    assert plan.removable_volumes == ("demo-state-old",)
    assert plan.retained_in_use_volumes == ("demo-state-live",)
