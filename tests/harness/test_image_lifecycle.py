"""Authoritative Sandbox Image reconciliation (GitHub issue #128)."""

from __future__ import annotations

import os
import re
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import booley
from booley.core import timefmt
from booley.core.file_hash import file_sha256
from booley.harness import image_lifecycle as harness_lifecycle
from booley.harness.setup.docker_image import remote_tag
from booley.runtime.images import (
    build_execution,
    docker_capacity,
    host_base_acquisition,
    project_image,
)
from booley.runtime.images import image_lifecycle as lifecycle
from booley.runtime.images.image_contract import (
    LABEL_IMAGE_INPUT_HASH,
    LABEL_IMAGE_PARENT_ID,
    LABEL_IMAGE_SCHEMA,
    ImageLayer,
    LayerInputs,
    SandboxFlavor,
    build_contract_labels,
    collect_context_digests,
    compute_input_hash,
    repo_layer_inputs,
)
from booley.runtime.images.image_identity import ImageMetadata
from booley.runtime.images.image_provenance import (
    ENV_SANDBOX_FLAVOR,
    LABEL_PAYLOAD_FINGERPRINT,
    PARENT_ARTIFACT_REGISTRY_DIGEST,
)
from booley.runtime.version_attribution import VersionOrigin
from tests.conftest import symlink_or_skip
from tests.fake_docker_executable import FakeDocker as FakeDockerCli
from tests.fake_docker_executable import image_row, install_fake_docker
from tests.python_modules import set_importable
from tests.subprocess_budget import run_bounded_child


def _recorded_parent(labels: dict[str, str]) -> str:
    """The parent a fake image records: the schema-1 ``parent-id``, else the v3 label."""
    return labels.get(LABEL_IMAGE_PARENT_ID, labels.get(lifecycle.LABEL_PARENT_ARTIFACT, ""))


class FakeDocker:
    """DockerPort stand-in for planning and transactions; real Docker commands use the shared fake."""

    def __init__(self, images: dict[str, tuple[str, dict[str, str]]]) -> None:
        self.images = images
        self.registry_identities: dict[str, tuple[str, ...]] = {}
        self.used_image_ids: frozenset[str] = frozenset()
        self.mutations: list[tuple[str, ...]] = []
        # Every ``(method, reference)`` read of an image, for call-count assertions.
        self.reads: list[tuple[str, str]] = []
        # ``Config.Env`` per image ID; tags of one image share it.
        self.environments: dict[str, dict[str, str]] = {}

    def image_id(self, image: str) -> str | None:
        self.reads.append(("image_id", image))
        record = self.images.get(image)
        return record[0] if record else None

    def inspect(self, image: str) -> ImageMetadata | None:
        self.reads.append(("inspect", image))
        record = self.images.get(image) or next(
            (row for row in self.images.values() if row[0] == image), None
        )
        if record is None:
            return None
        environment = dict(self.environments.get(record[0], {}))
        return ImageMetadata(image, record[0], dict(record[1]), environment, self._layers(image))

    def _layers(self, image: str) -> tuple[str, ...]:
        chain = []
        seen = set()
        for _ in range(len(self.images) + 1):
            record = self.images.get(image) or next(
                (row for row in self.images.values() if row[0] == image), None
            )
            if record is None or record[0] in seen:
                break
            seen.add(record[0])
            chain.insert(0, record[0])
            image = _recorded_parent(record[1])
        return tuple(chain)

    def repo_digests(self, image: str) -> tuple[str, ...]:
        return self.registry_identities.get(image, ())

    def image_ids(self) -> frozenset[str]:
        return frozenset(row[0] for row in self.images.values())

    def image_references(self) -> tuple[lifecycle.ImageReference, ...]:
        return tuple(
            lifecycle.ImageReference(reference, image_id)
            for reference, (image_id, _labels) in sorted(self.images.items())
            if not reference.startswith("sha256:")
        )

    def container_image_ids(self) -> frozenset[str]:
        return self.used_image_ids

    def tag(self, source: str, target: str) -> None:
        self.mutations.append(("tag", source, target))
        source_record = self.images.get(source)
        if source_record is None:
            source_record = next(record for record in self.images.values() if record[0] == source)
        self.images[target] = source_record

    def remove_tag(self, image: str) -> None:
        parents = {_recorded_parent(labels) for _id, labels in self.images.values()}
        if image in self.used_image_ids or image in parents:
            raise lifecycle.ImageLifecycleError(f"conflict: unable to delete {image}")
        self.mutations.append(("remove_tag", image))
        record = self.images.pop(image, None)
        if record and not any(
            row[0] == record[0] and not key.startswith("sha256:")
            for key, row in self.images.items()
        ):
            self.images.pop(record[0], None)  # Docker deletes an image when its last tag goes


_ROLE = lifecycle.ImageRole


@pytest.mark.parametrize(
    ("built", "floor"),
    [
        pytest.param((), None, id="nothing-built"),
        pytest.param((_ROLE.WHEEL_OVERLAY,), 10, id="wheel-overlay"),
        pytest.param((_ROLE.STANDARD_SUBSTRATE,), 10, id="standard-substrate"),
        pytest.param((_ROLE.STANDARD_SUBSTRATE, _ROLE.WHEEL_OVERLAY), 10, id="standard-and-wheel"),
        pytest.param((_ROLE.PROJECT_OVERLAY, _ROLE.WHEEL_OVERLAY), 35, id="project-overlay"),
        pytest.param(
            (_ROLE.RUNTIME_BASE, _ROLE.STANDARD_SUBSTRATE, _ROLE.WHEEL_OVERLAY),
            35,
            id="runtime-base-and-standard",
        ),
        pytest.param(
            (_ROLE.STANDARD_SUBSTRATE, _ROLE.RISCV_SUBSTRATE, _ROLE.WHEEL_OVERLAY),
            35,
            id="riscv-without-other-heavy",
        ),
        pytest.param(
            (_ROLE.RUNTIME_BASE, _ROLE.PROJECT_SUBSTRATE, _ROLE.WHEEL_OVERLAY), 43, id="two-heavy"
        ),
        pytest.param(
            (_ROLE.RISCV_SUBSTRATE, _ROLE.PROJECT_SUBSTRATE, _ROLE.WHEEL_OVERLAY),
            47,
            id="riscv-and-project",
        ),
    ],
)
def test_required_capacity_gib_selects_floor_from_build_roles(
    built: tuple[lifecycle.ImageRole, ...], floor: int | None
) -> None:
    pulled = SimpleNamespace(role=_ROLE.WHEEL_OVERLAY, action=lifecycle.PlanAction.PULL)
    entries = (
        pulled,
        *(SimpleNamespace(role=r, action=lifecycle.PlanAction.BUILD) for r in built),
    )
    plan = SimpleNamespace(nodes=entries, steps=entries)

    assert build_execution.required_capacity_gib(plan) == floor


def test_project_standard_substrate_refresh_needs_only_the_thin_floor(
    tmp_path: Path, docker_builds: SimpleNamespace
) -> None:
    build_execution.prepare_convergence(docker_builds.refresh_plan(_project(tmp_path)))

    assert docker_builds.capacity == [10]


@pytest.fixture
def stub_transaction(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Stub plan, prepare, commit and abort around ``reconcile_planned``."""
    tx = SimpleNamespace(
        prepared=SimpleNamespace(),
        adopted=lifecycle.LifecycleResult("image", "sha256:" + "9" * 64, lifecycle.Status.CHANGED),
        aborted=[],
    )

    def commit(prepared: object) -> lifecycle.LifecycleResult:
        assert prepared is tx.prepared
        if isinstance(tx.adopted, Exception):
            raise tx.adopted
        return tx.adopted

    planned = SimpleNamespace(nodes=(SimpleNamespace(role=lifecycle.ImageRole.WHEEL_OVERLAY),))
    monkeypatch.setattr(build_execution, "plan_project", lambda *_args, **_kwargs: planned)
    monkeypatch.setattr(
        build_execution, "prepare_convergence", lambda *_args, **_kwargs: tx.prepared
    )
    monkeypatch.setattr(build_execution, "commit_convergence", commit)
    monkeypatch.setattr(build_execution, "abort_convergence", tx.aborted.append)
    # Private seam: ``reconcile_planned`` reads tag snapshots through the runtime
    # Docker adapter; the transaction steps around it are stubbed.
    monkeypatch.setattr(build_execution, "_docker_adapter", lambda: FakeDocker({}))
    monkeypatch.setattr(harness_lifecycle, "own_tag_snapshot", lambda *_args: {})
    return tx


def test_reconcile_planned_commits_prepared_graph(
    monkeypatch: pytest.MonkeyPatch, stub_transaction: SimpleNamespace
) -> None:
    superseded = ("sha256:" + "1" * 64,)
    # Init records the images its adoption superseded, for cleanup after keeper reissue.
    snapshots = iter(({"tag": "old"}, {"tag": "new"}))
    monkeypatch.setattr(harness_lifecycle, "own_tag_snapshot", lambda *_args: next(snapshots))
    monkeypatch.setattr(
        harness_lifecycle,
        "record_superseded_images",
        lambda _identity, before, after: (
            superseded if (before, after) == ({"tag": "old"}, {"tag": "new"}) else ()
        ),
    )

    result = harness_lifecycle.reconcile_planned(
        SimpleNamespace(project_root=Path("/chip")), lifecycle.Intent.ENSURE
    )

    assert result == replace(stub_transaction.adopted, superseded=superseded)


@pytest.mark.parametrize("error", [RuntimeError("docker inspect failed"), OSError("disk full")])
def test_reconcile_planned_keeps_adoption_when_superseded_record_fails(
    monkeypatch: pytest.MonkeyPatch, stub_transaction: SimpleNamespace, error: Exception
) -> None:
    def fail(*_args: object) -> tuple[str, ...]:
        raise error

    monkeypatch.setattr(harness_lifecycle, "record_superseded_images", fail)

    scope = SimpleNamespace(project_root=Path("/chip"))
    result = harness_lifecycle.reconcile_planned(scope, lifecycle.Intent.REFRESH)
    assert result is stub_transaction.adopted


def test_reconcile_planned_aborts_failed_commit(stub_transaction: SimpleNamespace) -> None:
    stub_transaction.adopted = RuntimeError("adoption failed")

    with pytest.raises(RuntimeError, match="adoption failed"):
        harness_lifecycle.reconcile_planned(
            SimpleNamespace(project_root=Path("/chip")), lifecycle.Intent.ENSURE
        )

    assert stub_transaction.aborted == [stub_transaction.prepared]


def _node_labels(node: lifecycle.ImageNode) -> dict[str, str]:
    labels: dict[str, str] = {
        lifecycle.LABEL_SCHEMA: node.payload.schema,
        lifecycle.LABEL_VERSION: node.payload.version,
        lifecycle.LABEL_RECIPE_FINGERPRINT: node.build.recipe_fingerprint,
    }
    if node.payload.fingerprint:
        labels[LABEL_PAYLOAD_FINGERPRINT] = node.payload.fingerprint
    if node.role is not None:
        labels[lifecycle.LABEL_ARTIFACT_ROLE] = node.role.value
    if node.effective_inputs is not None:
        labels[lifecycle.LABEL_EFFECTIVE_INPUTS] = node.effective_inputs
    if node.wheel_source_fingerprint is not None:
        labels[lifecycle.LABEL_WHEEL_SOURCE_FINGERPRINT] = node.wheel_source_fingerprint
    if node.runtime_base_contract is not None:
        labels[lifecycle.LABEL_RUNTIME_BASE_CONTRACT] = node.runtime_base_contract
    if node.standard_substrate_contract is not None:
        labels[lifecycle.LABEL_STANDARD_SUBSTRATE_CONTRACT] = node.standard_substrate_contract
    if node.logical_selection_fingerprint is not None:
        labels[lifecycle.LABEL_LOGICAL_SELECTION_FINGERPRINT] = node.logical_selection_fingerprint
    if node.build.parent_artifact:
        labels[lifecycle.LABEL_PARENT_ARTIFACT] = node.build.parent_artifact
    elif node.parent is not None:
        labels[lifecycle.LABEL_PARENT_ARTIFACT] = ""
    return labels


_UNSET: Path = Path("<planner's own tree>")
_NO_CONTEXT = Path("<no Project Docker directory>")
_WHEEL_SOURCE = "c" * 64  # the pinned wheel-source fingerprint; schema-1 hashes need 64 hex


def _contract_labels(
    node: lifecycle.ImageNode,
    parent_id: str | None,
    flavor: SandboxFlavor,
    *,
    source_tree: Path | None = _UNSET,
    package_tree: Path = _UNSET,
    docker_dir: Path | None = None,
) -> dict[str, str]:
    """The schema-1 labels `build.sh` gives *node*, computed only from the contract module.

    *source_tree* holds the runtime base and wheel-overlay inputs (None: not computable);
    *package_tree* is repository-shaped around the packaged substrate recipes. Both default
    to what the planner reads. An image without computable inputs gets a zero hash.
    """
    if source_tree is _UNSET:
        source_tree = booley.version_attribution.source_root
    if package_tree is _UNSET:
        package_tree = lifecycle.docker_data_dir().parents[3]
    layer = ImageLayer(node.role.value)
    inputs = None
    if layer is ImageLayer.RUNTIME_BASE and source_tree is not None:
        inputs = repo_layer_inputs(source_tree, layer)
    elif layer in {ImageLayer.STANDARD_SUBSTRATE, ImageLayer.RISCV_SUBSTRATE}:
        inputs = repo_layer_inputs(package_tree, layer, parent_id=parent_id)
    elif (
        layer is ImageLayer.WHEEL_OVERLAY
        and source_tree is not None
        and node.acquisition_policy is not lifecycle.ArtifactPolicy.VERIFIED_RELEASE_ONLY
    ):
        inputs = repo_layer_inputs(
            source_tree,
            layer,
            flavor=flavor,
            parent_id=parent_id,
            wheel_source_fingerprint=node.wheel_source_fingerprint,
        )
    elif layer in {ImageLayer.PROJECT_SUBSTRATE, ImageLayer.PROJECT_OVERLAY}:
        if docker_dir is None:
            docker_dir = node.recipe.parent if node.recipe.name == "Dockerfile" else _NO_CONTEXT
        digests = collect_context_digests(
            docker_dir, overrides={name: body.encode() for name, body in node.generated_files}
        )
        inputs = LayerInputs(
            layer,
            flavor,
            digests["Dockerfile"]
            if layer is ImageLayer.PROJECT_SUBSTRATE
            else file_sha256(node.recipe),
            context_file_digests=digests,
            parent_id=parent_id,
            requirements_sha256=digests["requirements.txt"] if node.generated_files else None,
        )
    if inputs is not None:
        return build_contract_labels(inputs)
    labels = {LABEL_IMAGE_SCHEMA: "1", LABEL_IMAGE_INPUT_HASH: "0" * 64}
    if parent_id is not None:
        labels[LABEL_IMAGE_PARENT_ID] = parent_id
    return labels


def _node_flavor(node: lifecycle.ImageNode, inherited: SandboxFlavor) -> SandboxFlavor:
    """RISC-V from the riscv-substrate node on, or for a ``booley-sandbox-riscv`` release."""
    riscv = node.role is _ROLE.RISCV_SUBSTRATE or "booley-sandbox-riscv" in {
        node.published_reference,
        node.reference,
    }
    return SandboxFlavor.RISCV if riscv else inherited


def _install_planned_graph(
    docker: FakeDocker,
    nodes: tuple[lifecycle.ImageNode, ...],
    *,
    source_tree: Path | None = _UNSET,
) -> None:
    flavor = SandboxFlavor.STANDARD
    for index, node in enumerate(nodes, start=1):
        image_id = f"sha256:{index:064x}"
        flavor = _node_flavor(node, flavor)
        labels = _node_labels(node)
        labels[lifecycle.LABEL_BUILD_ORIGIN] = "local"
        parent_id = docker.image_id(node.parent) if node.parent is not None else None
        if node.parent is not None:
            labels[lifecycle.LABEL_PARENT_ARTIFACT] = parent_id or ""
            labels[lifecycle.LABEL_PARENT_ARTIFACT_KIND] = lifecycle.PARENT_ARTIFACT_LOCAL_IMAGE_ID
        if node.role is lifecycle.ImageRole.WHEEL_OVERLAY:
            labels[lifecycle.LABEL_WHEEL_SHA256] = "f" * 64
        labels.update(_contract_labels(node, parent_id, flavor, source_tree=source_tree))
        if flavor is SandboxFlavor.RISCV:
            docker.environments[image_id] = RISCV_ENVIRONMENT
        docker.images[node.reference] = (image_id, labels)


# TransactionBuildPort stand-in for the transaction; Docker commands are tested on the shared fake.
class TransactionBuilder:
    def __init__(self, docker: FakeDocker) -> None:
        self.docker = docker
        self.built: list[tuple[lifecycle.ImageRole, str | None]] = []
        self.source_root = booley.version_attribution.source_root
        self.docker_dir: Path | None = None  # the Project Docker directory, when a test has one

    def prepare(self, node, *, parent_reference: str | None, iidfile: Path) -> str:
        parent_id = self.docker.image_id(parent_reference) if parent_reference else None
        image_id = f"sha256:{len(self.built) + 20:064x}"
        labels = _node_labels(node)
        labels[lifecycle.LABEL_BUILD_ORIGIN] = "local"
        if parent_id is not None:
            labels[lifecycle.LABEL_PARENT_ARTIFACT] = parent_id
            labels[lifecycle.LABEL_PARENT_ARTIFACT_KIND] = lifecycle.PARENT_ARTIFACT_LOCAL_IMAGE_ID
        if node.role is lifecycle.ImageRole.WHEEL_OVERLAY:
            labels[lifecycle.LABEL_WHEEL_SHA256] = "e" * 64
        elif node.role is lifecycle.ImageRole.PROJECT_OVERLAY:
            labels[lifecycle.LABEL_WHEEL_SHA256] = (
                self.docker.images[parent_reference][1].get(lifecycle.LABEL_WHEEL_SHA256) or ""
            )
        riscv = self.docker.environments.get(parent_id or "") == RISCV_ENVIRONMENT
        flavor = _node_flavor(node, SandboxFlavor.RISCV if riscv else SandboxFlavor.STANDARD)
        labels.update(_contract_labels(node, parent_id, flavor, docker_dir=self.docker_dir))
        if flavor is SandboxFlavor.RISCV:
            self.docker.environments[image_id] = RISCV_ENVIRONMENT
        self.docker.images[image_id] = (image_id, labels)
        iidfile.write_text(image_id, encoding="utf-8")
        self.built.append((node.role, parent_id))
        return image_id


def _project(tmp_path: Path, image: str | None = None) -> Path:
    root = tmp_path / "project"
    booley_dir = root / ".booley"
    (booley_dir / "config").mkdir(parents=True, exist_ok=True)
    body = "[sandbox]\n"
    if image is not None:
        body += f'image = "{image}"\n'
    (booley_dir / "config" / "booley.toml").write_text(body, encoding="utf-8")
    return root


def _check_project(
    root: Path,
    docker: FakeDocker,
    *,
    artifact_policy: lifecycle.ArtifactPolicy = lifecycle.ArtifactPolicy.LOCAL_ONLY,
) -> lifecycle.LifecycleResult:
    """Run a Project image CHECK: plan the graph, then report it without mutation."""
    observed = lifecycle.plan(
        lifecycle.ProjectImageScope(root),
        docker=docker,
        artifact_policy=artifact_policy,
        intent=lifecycle.Intent.CHECK,
    )
    return lifecycle.planned_result(observed, docker)


def _source_recipe_tree(tmp_path: Path, name: str = "source") -> tuple[Path, Path]:
    """A repository-shaped tree: a source checkout, or an installed package's data."""
    source_root = tmp_path / name
    docker_dir = source_root / "src" / "booley" / "data" / "docker"
    docker_dir.mkdir(parents=True)
    (source_root / "pyproject.toml").write_text(
        "[project]\nname = 'booley'\ndependencies = []\n", encoding="utf-8", newline="\n"
    )
    (docker_dir / "Dockerfile.riscv").write_text("FROM booley-sandbox\n", encoding="utf-8")
    for recipe, body in (
        ("Dockerfile.base", "FROM scratch\n"),
        ("Dockerfile.substrate", "FROM booley-runtime-base\n"),
        ("Dockerfile.wheel", "FROM booley-substrate\n"),
    ):
        (docker_dir / recipe).write_text(body, encoding="utf-8", newline="\n")
    (docker_dir / "stable-base-inputs.txt").write_text("pyproject.toml\n", encoding="utf-8")
    edalize = source_root / "src" / "booley" / "data" / "edalize" / "verible.py"
    edalize.parent.mkdir(parents=True)
    edalize.write_text("# adapter\n", encoding="utf-8")
    bwave = source_root / "crates" / "bwave"
    for relative in (
        "Cargo.toml",
        "Cargo.lock",
        "src/lib.rs",
        "schema/query.json",
        "docs/a.md",
        "vendor/x",
    ):
        path = bwave / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(relative + "\n", encoding="utf-8", newline="\n")
    validator = source_root / ".github" / "scripts" / "validate_installed_artifact.py"
    validator.parent.mkdir(parents=True)
    validator.write_text("# validator\n", encoding="utf-8", newline="\n")
    return source_root, docker_dir


def pin_image_inputs(
    monkeypatch: pytest.MonkeyPatch,
    *,
    wheel: str | None = _WHEEL_SOURCE,
    contracts: lifecycle.ImageBuildContracts | None = None,
) -> None:
    """Pin the wheel-source fingerprint and, when given, the build contracts."""
    # Private seam: both are computed from the running Booley source or wheel; a
    # test cannot change them without editing the checkout.
    monkeypatch.setattr(lifecycle, "_expected_wheel_source_fingerprint", lambda: wheel)
    if contracts is not None:
        monkeypatch.setattr(lifecycle, "_expected_image_build_contracts", lambda: contracts)


def _wire(
    monkeypatch: pytest.MonkeyPatch, docker: FakeDocker, *, pin_contracts: bool = True
) -> None:
    # Private seam: the lifecycle reads its payload, wheel, version, Docker and
    # builders from the running installation; this is the one place a test replaces them.
    from booley.runtime.images import docker_base_contract

    stable_id = "sha256:" + "9" * 64
    docker.images.setdefault(
        lifecycle.STABLE_RUNTIME_BASE_IMAGE,
        (stable_id, {"io.booley.runtime-base.contract": "stable-contract"}),
    )
    if lifecycle.BASE_IMAGE in docker.images:
        docker.images[lifecycle.BASE_IMAGE][1].setdefault(lifecycle.LABEL_BUILD_ORIGIN, "local")
        if lifecycle.LABEL_SCHEMA in docker.images[lifecycle.BASE_IMAGE][1]:
            docker.images[lifecycle.BASE_IMAGE][1].setdefault(
                lifecycle.LABEL_PARENT_ARTIFACT, stable_id
            )
            docker.images[lifecycle.BASE_IMAGE][1].setdefault(
                lifecycle.LABEL_PARENT_ARTIFACT_KIND, lifecycle.PARENT_ARTIFACT_LOCAL_IMAGE_ID
            )
    monkeypatch.setattr(lifecycle, "_expected_wheel_source_fingerprint", lambda: _WHEEL_SOURCE)
    monkeypatch.setattr(lifecycle, "_expected_version", lambda: "0.2.6")
    monkeypatch.setattr(docker_base_contract, "contract", lambda _root: "stable-contract")
    monkeypatch.setattr(lifecycle, "docker_adapter", lambda: docker)
    try:
        contracts = lifecycle._expected_image_build_contracts()
    except (lifecycle.ImageLifecycleError, ValueError):
        contracts = lifecycle.ImageBuildContracts("stable-contract", "standard-contract")
    else:
        if pin_contracts:
            monkeypatch.setattr(
                lifecycle,
                "_expected_image_build_contracts",
                lambda: replace(contracts, runtime_base="stable-contract"),
            )
    directory = lifecycle.docker_data_dir()
    for recipe in ("Dockerfile.base", "Dockerfile.substrate", "Dockerfile.wheel"):
        if not (directory / recipe).is_file():
            (directory / recipe).write_text("FROM scratch\n", encoding="utf-8")
    base, _ = lifecycle._source_graph_base(
        replace(contracts, runtime_base="stable-contract"), directory
    )
    docker.images[lifecycle.STABLE_RUNTIME_BASE_IMAGE] = (
        stable_id,
        _node_labels(base)
        | {lifecycle.LABEL_BUILD_ORIGIN: "local"}
        | _contract_labels(base, None, SandboxFlavor.STANDARD),
    )


def _reconcile_host(
    docker: FakeDocker,
    intent: lifecycle.Intent,
    artifact_policy: lifecycle.ArtifactPolicy = lifecycle.ArtifactPolicy.LOCAL_ONLY,
    *,
    builder: lifecycle.TransactionBuildPort | None = None,
) -> lifecycle.LifecycleResult:
    """Plan the host chain, then report it (CHECK) or build or pull and adopt it."""
    observed = lifecycle.plan(
        lifecycle.HostImageScope(), docker=docker, artifact_policy=artifact_policy, intent=intent
    )
    if intent is lifecycle.Intent.CHECK:
        return lifecycle.planned_result(observed, docker)
    return lifecycle.commit(
        lifecycle.prepare(observed, docker=docker, builder=builder or TransactionBuilder(docker)),
        docker=docker,
    )


def test_incremental_plan_builds_only_wheel_overlay_for_python_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path)
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    pin_image_inputs(monkeypatch, wheel="1" * 64)
    initial = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    _install_planned_graph(docker, initial.nodes)
    current = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    assert all(step.action is lifecycle.PlanAction.REUSE for step in current.steps)

    pin_image_inputs(monkeypatch, wheel="2" * 64)
    refreshed = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)

    assert [step.action for step in refreshed.steps] == [
        lifecycle.PlanAction.REUSE,
        lifecycle.PlanAction.REUSE,
        lifecycle.PlanAction.BUILD,
    ]
    assert refreshed.steps[-1].role is lifecycle.ImageRole.WHEEL_OVERLAY
    assert refreshed.steps[-1].reason.code == "inputs-changed"


def test_source_and_release_final_images_share_selection_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path)
    docker = FakeDocker({})
    _wire(monkeypatch, docker)

    source = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    release = lifecycle.plan(
        lifecycle.ProjectImageScope(root),
        docker=docker,
        artifact_policy=lifecycle.ArtifactPolicy.VERIFIED_RELEASE_ONLY,
    )

    assert source.nodes[-1].logical_selection_fingerprint
    assert (
        source.nodes[-1].logical_selection_fingerprint
        == release.nodes[-1].logical_selection_fingerprint
    )


def test_incremental_plan_propagates_standard_change_only_to_descendants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path, "booley-sandbox-riscv")
    docker = FakeDocker({})
    package_root, docker_dir = _source_recipe_tree(tmp_path, "package")
    monkeypatch.setattr(lifecycle, "docker_data_dir", lambda: docker_dir)  # boundary: package data
    _wire(monkeypatch, docker)
    initial = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    _install_planned_graph(docker, initial.nodes)
    (package_root / "src" / "booley" / "data" / "edalize" / "verible.py").write_text(
        "# changed\n", encoding="utf-8", newline="\n"
    )

    refreshed = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)

    assert [step.action for step in refreshed.steps] == [
        lifecycle.PlanAction.REUSE,
        lifecycle.PlanAction.BUILD,
        lifecycle.PlanAction.BUILD,
        lifecycle.PlanAction.BUILD,
    ]
    assert refreshed.steps[1].reason.code == "inputs-changed"
    assert all(step.reason.code == "parent-changed" for step in refreshed.steps[2:])


def test_wheel_overlay_build_args_ignore_the_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Clock(datetime):  # boundary: the wall clock
        moment = datetime(2026, 1, 1, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.moment

    monkeypatch.setattr(timefmt, "datetime", Clock)
    # private: the provenance arguments are the only part of the overlay build the clock could reach.
    first = build_execution._image_build_metadata_args(tmp_path)
    Clock.moment = datetime(2027, 6, 7, tzinfo=UTC)
    assert build_execution._image_build_metadata_args(tmp_path) == first


@pytest.mark.parametrize("same_id", [True, False], ids=["same_id", "new_id"])
def test_rebuilt_runtime_base_keeps_project_nodes_current_only_at_the_same_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, same_id: bool
) -> None:
    monkeypatch.setenv("BOOLEY_SKIP_IMAGE_DISK_PREFLIGHT", "1")
    cli = install_fake_docker(tmp_path / "docker-bin", monkeypatch, {}, images={})

    class Clock(datetime):  # boundary: the wall clock
        moment = datetime(2026, 1, 1, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.moment

    monkeypatch.setattr(timefmt, "datetime", Clock)
    for moment in (Clock.moment, datetime(2027, 6, 7, tzinfo=UTC)):
        Clock.moment = moment
        host_base_acquisition.acquire(Path(__file__).resolve().parents[2], rebuild=True)
    first, second = (call for call in cli.calls if call[0] == "build")

    root = _project(tmp_path, "booley-sandbox-riscv")
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    initial = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    _install_planned_graph(docker, initial.nodes)
    base_id, labels = docker.images[initial.nodes[0].reference]
    # BuildKit keeps an image ID when the build command is identical and its layers are cached.
    rebuilt_id = base_id if same_id and first == second else f"sha256:{'e' * 64}"
    docker.images[initial.nodes[0].reference] = (rebuilt_id, dict(labels))

    refreshed = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)

    assert refreshed.steps[0].action is lifecycle.PlanAction.REUSE
    for step in refreshed.steps[1:]:
        assert step.action is (
            lifecycle.PlanAction.REUSE if same_id else lifecycle.PlanAction.BUILD
        )
        assert step.reason.code == ("current" if same_id else "parent-changed")


def test_prepare_uses_realized_parent_ids_and_commit_adopts_after_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path)
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    planned = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    builder = TransactionBuilder(docker)

    prepared = lifecycle.prepare(planned, docker=docker, builder=builder)

    assert docker.image_id(lifecycle.BASE_IMAGE) is None
    assert builder.built[0][1] == prepared.candidates[0].image_id
    assert builder.built[1][1] == prepared.candidates[1].image_id

    result = lifecycle.commit(prepared, docker=docker)

    assert result.changed_images == tuple(node.reference for node in planned.nodes[1:])
    assert result.selected_id == prepared.candidates[-1].image_id
    assert result.wheel_source_fingerprint == _WHEEL_SOURCE
    assert result.wheel_sha256 == "e" * 64


@pytest.mark.parametrize(
    "host_substrate", ["present", "missing"], ids=["host-chain", "host-substrate-missing"]
)
def test_project_after_host_bootstrap_reuses_host_images_and_never_retags_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_substrate: str
) -> None:
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    _reconcile_host(docker, lifecycle.Intent.ENSURE)
    if host_substrate == "missing":
        del docker.images[lifecycle.STANDARD_SUBSTRATE_IMAGE]
    shared = (
        lifecycle.STABLE_RUNTIME_BASE_IMAGE,
        lifecycle.STANDARD_SUBSTRATE_IMAGE,
        lifecycle.BASE_IMAGE,
    )
    before = {reference: docker.image_id(reference) for reference in shared}
    docker.mutations.clear()
    builder = TransactionBuilder(docker)
    planned = lifecycle.plan(lifecycle.ProjectImageScope(_project(tmp_path)), docker=docker)

    lifecycle.commit(lifecycle.prepare(planned, docker=docker, builder=builder), docker=docker)

    built = [role for role, _parent in builder.built]
    assert built == (
        []
        if host_substrate == "present"
        else [lifecycle.ImageRole.STANDARD_SUBSTRATE, lifecycle.ImageRole.WHEEL_OVERLAY]
    )
    assert not [m for m in docker.mutations if m[0] in {"tag", "remove_tag"} and m[-1] in shared]
    assert {reference: docker.image_id(reference) for reference in shared} == before


def test_host_bootstrap_adopts_a_compatible_image_a_project_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    builder = TransactionBuilder(docker)
    project = lifecycle.plan(lifecycle.ProjectImageScope(_project(tmp_path)), docker=docker)
    lifecycle.commit(lifecycle.prepare(project, docker=docker, builder=builder), docker=docker)
    built = len(builder.built)
    for node in project.nodes[1:]:
        docker.images[node.reference][1].update(_V3_DRIFT)

    checked = _reconcile_host(docker, lifecycle.Intent.CHECK)
    result = _reconcile_host(docker, lifecycle.Intent.ENSURE, builder=builder)

    assert [item.message.split(": ")[0] for item in checked.diagnostics] == [
        lifecycle.STANDARD_SUBSTRATE_IMAGE,
        lifecycle.BASE_IMAGE,
    ]
    assert all("would adopt the compatible image" in item.message for item in checked.diagnostics)
    assert len(builder.built) == built
    assert result.changed_images == (lifecycle.STANDARD_SUBSTRATE_IMAGE, lifecycle.BASE_IMAGE)
    assert docker.image_id(lifecycle.BASE_IMAGE) == docker.image_id(project.selected_reference)


@pytest.mark.parametrize(
    ("project", "message"),
    [(True, "Project builders cannot acquire the runtime base"), (False, "no verified source")],
)
def test_runtime_base_acquisition_is_refused_without_host_ownership_or_source(
    tmp_path: Path, project: bool, message: str
) -> None:
    adapter = build_execution._IncrementalBuildAdapter(
        tmp_path if project else None, FakeDocker({}), verbose=False
    )
    adapter.source_root = None
    node = _incremental_node(tmp_path, lifecycle.ImageRole.RUNTIME_BASE)

    with pytest.raises(lifecycle.ImageLifecycleError, match=message):
        adapter.prepare(node, parent_reference=None, iidfile=tmp_path / "iid")


def test_parent_artifact_kind_is_part_of_reuse_ancestry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path)
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    planned = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    _install_planned_graph(docker, planned.nodes)
    child = planned.nodes[1].reference
    docker.images[child][1][LABEL_IMAGE_PARENT_ID] = (
        "ghcr.io/boldaxolotl/booley-sandbox-base@sha256:" + "d" * 64
    )

    refreshed = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)

    assert refreshed.steps[1].reason.code == "parent-changed"
    assert lifecycle.planned_result(refreshed, docker).status is lifecycle.Status.STALE


@pytest.mark.parametrize(
    "drift", ["edited-context", "retagged-parent", "drifted-reused-ancestor", "vanished-staged"]
)
def test_commit_refuses_drift_found_before_downtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drift: str
) -> None:
    root, docker, planned = _planned_kept_recipe(tmp_path, monkeypatch, _KEPT_RECIPE)
    refs = [node.reference for node in planned.nodes[1:]]
    overlay = refs[-1]
    del docker.images[overlay]  # the overlay must build; the substrate is reused in place
    builder = TransactionBuilder(docker)
    builder.docker_dir = root / ".booley" / "common" / "docker"
    prepared = lifecycle.prepare(
        lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker),
        docker=docker,
        builder=builder,
    )
    before = {ref: docker.image_id(ref) for ref in refs}
    if drift == "edited-context":
        (builder.docker_dir / "setup.sh").write_text("echo two\n", encoding="utf-8")
    elif drift == "retagged-parent":
        docker.images[planned.nodes[0].reference] = ("sha256:" + "9" * 64, {})
    elif drift == "drifted-reused-ancestor":
        docker.images[refs[0]] = ("sha256:" + "9" * 64, docker.images[refs[0]][1])
    else:
        del docker.images[prepared.candidates[-1].image_id]
    before[refs[0]] = docker.image_id(refs[0])
    mutations = len(docker.mutations)

    named = {
        "edited-context": "image inputs changed",
        "retagged-parent": "image inputs changed",
        "drifted-reused-ancestor": f"{refs[0]} now names another image",
        "vanished-staged": f"{overlay}: staged image .* disappeared",
    }[drift]
    with pytest.raises(lifecycle.ImageLifecycleError, match=named):
        lifecycle.commit(prepared, docker=docker)

    assert {ref: docker.image_id(ref) for ref in refs[:-1]} == {
        ref: before[ref] for ref in refs[:-1]
    }
    assert docker.image_id(overlay) is None
    assert not [m for m in docker.mutations[mutations:] if m[0] == "tag"]
    assert not [ref for ref in docker.images if ref.startswith("booley-lifecycle-")]


_BUILD_CONTRACTS = lifecycle.ImageBuildContracts("stable-contract", "standard-contract")
_WHEEL_SHA256 = (
    "ba59926159d2aa256eb8739b8da7e2b574b960e1202c6d624cbe981cef996c91"  # sha256(b"wheel")
)


@pytest.fixture
def docker_builds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A source installation whose Docker builds are recorded and planted in ``FakeDocker``.

    Knobs: ``wheels`` (wheels one wheel build leaves), ``wheel_built`` (False declines
    the wheel build), ``fingerprint`` (what the built wheel embeds), ``contracts`` (what
    the source tree computes), ``results`` (exit code per built role) and ``labels``
    (extra labels planted on every built image).
    """
    _set_source_installation(tmp_path, monkeypatch)
    set_importable(monkeypatch, ensurepip=True)
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    pin_image_inputs(monkeypatch, contracts=_BUILD_CONTRACTS)
    env = SimpleNamespace(
        docker=docker,
        specs=[],
        parent_ids=[],
        capacity=[],
        wheels=1,
        wheel_built=True,
        fingerprint=_WHEEL_SOURCE,
        contracts=_BUILD_CONTRACTS,
        results={},
        labels={},
    )

    def build_wheel(
        root: Path, *, verbose: bool, preserve_stamp: bool, reporter: object = None
    ) -> None:
        del verbose, preserve_stamp, reporter
        if not env.wheel_built:
            raise lifecycle.ImageLifecycleError("wheel build failed: declined")
        (root / "dist").mkdir(exist_ok=True)
        for index in range(env.wheels):
            (root / "dist" / f"booley_rtl-0.2.{index}.whl").write_bytes(b"wheel")

    def build_image(spec, *, verbose: bool, reporter: object = None) -> int:
        del verbose, reporter
        env.specs.append(spec)
        labels = {**dict(spec.labels), **env.labels}
        if spec.parent_artifact:
            labels[lifecycle.LABEL_PARENT_ARTIFACT] = spec.parent_artifact
            labels[lifecycle.LABEL_PARENT_ARTIFACT_KIND] = lifecycle.PARENT_ARTIFACT_LOCAL_IMAGE_ID
        image_id = f"sha256:{len(env.specs) + 40:064x}"
        environment = (
            RISCV_ENVIRONMENT
            if spec.dockerfile.name == "Dockerfile.riscv"
            else docker.environments.get(spec.parent_artifact or "")
        )
        if environment:
            docker.environments[image_id] = environment
        docker.images[image_id] = (image_id, labels)
        spec.iidfile.write_text(image_id, encoding="utf-8")
        env.parent_ids.extend(
            docker.image_id(src.removeprefix("docker-image://")) for _, src in spec.build_contexts
        )
        return env.results.get(lifecycle.ImageRole(labels[lifecycle.LABEL_ARTIFACT_ROLE]), 0)

    def install_build_stubs() -> None:
        # Private seam for planning above the build: ``FakeDocker`` has no build port, and
        # the Docker commands themselves are tested on the shared fake.
        monkeypatch.setattr(  # boundary: the Docker wheel build
            build_execution, "_docker_build_wheel", build_wheel
        )
        monkeypatch.setattr(  # boundary: the Docker image build
            build_execution, "_docker_build_image", build_image
        )

    def refresh_plan(root: Path) -> lifecycle.LifecyclePlan:
        """Plan a REFRESH of *root* with only the runtime base installed.

        Installs the Docker build stand-ins first, because the planned graph is built from them."""
        install_build_stubs()
        scope = lifecycle.ProjectImageScope(root)
        _install_planned_graph(docker, lifecycle.plan(scope, docker=docker).nodes[:1])
        return lifecycle.plan(scope, docker=docker, intent=lifecycle.Intent.REFRESH)

    env.install_build_stubs = install_build_stubs
    env.refresh_plan = refresh_plan
    monkeypatch.setattr(
        build_execution,
        "ensure_docker_build_capacity",
        lambda required_gib, **_kwargs: env.capacity.append(required_gib),
    )
    monkeypatch.setattr(
        build_execution, "wheel_embedded_source_fingerprint", lambda _wheel: env.fingerprint
    )
    monkeypatch.setattr(
        build_execution, "source_image_build_contracts", lambda _root: env.contracts
    )
    return env


def _requirements_project(tmp_path: Path) -> Path:
    """A RISC-V Project whose pip requirements select the generated Project substrate."""
    root = _project(tmp_path, "booley-sandbox-riscv")
    (root / "requirements.txt").write_text("cocotb==2.0.0\n", encoding="utf-8")
    (root / ".booley" / "config" / "booley.toml").write_text(
        '[sandbox]\nimage = "booley-sandbox-riscv"\npip_requirements = ["requirements.txt"]\n',
        encoding="utf-8",
    )
    return root


def test_prepare_refuses_a_wheel_build_without_ensurepip_before_any_image_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker_builds: SimpleNamespace
) -> None:
    set_importable(monkeypatch, ensurepip=False, virtualenv=False)
    planned = docker_builds.refresh_plan(_project(tmp_path))

    with pytest.raises(lifecycle.ImageLifecycleError, match=r"apt install python\d+\.\d+-venv"):
        build_execution.prepare_convergence(planned)

    assert docker_builds.specs == []
    assert docker_builds.capacity == []


def _assert_schema_one_labels(labels: tuple[tuple[str, str], ...], inputs: LayerInputs) -> None:
    observed = {k: v for k, v in labels if k.startswith("io.booley.image.")}
    assert observed == {
        "io.booley.image.schema": "1",
        "io.booley.image.input-hash": compute_input_hash(inputs),
        "io.booley.image.parent-id": inputs.parent_id,
    }


def test_prepare_stages_each_role_untagged_on_a_transient_parent_tag(
    tmp_path: Path, docker_builds: SimpleNamespace
) -> None:
    root = _requirements_project(tmp_path)
    recipe = root / ".booley" / "common" / "docker" / "Dockerfile"
    recipe.parent.mkdir(parents=True)
    # A managed recipe from the previous release: hash-stamped, so still Booley's.
    previous = (
        "# AUTO-GENERATED by `booley init`.\nFROM booley-project-parent\n"
        "RUN pip install --no-cache-dir -r requirements.txt\n"
    )
    recipe.write_bytes(project_image._stamp_content_hash(previous).encode())
    planned = docker_builds.refresh_plan(root)

    prepared = build_execution.prepare_convergence(planned)

    assert planned.selected_reference == lifecycle.project_image.project_image_name(root)
    assert [node.role for node in planned.nodes] == [
        lifecycle.ImageRole.RUNTIME_BASE,
        lifecycle.ImageRole.STANDARD_SUBSTRATE,
        lifecycle.ImageRole.RISCV_SUBSTRATE,
        lifecycle.ImageRole.PROJECT_SUBSTRATE,
        lifecycle.ImageRole.WHEEL_OVERLAY,
    ]
    assert docker_builds.capacity == [docker_capacity.RISCV_BUILD_REQUIRED_GIB]
    specs = docker_builds.specs
    assert [spec.required_gib for spec in specs] == [
        docker_capacity.THIN_OVERLAY_REQUIRED_GIB
    ] * len(specs)
    candidates = prepared.candidates
    assert [spec.image for spec in specs] == [node.reference for node in planned.nodes[1:]]
    tags = {c.source_reference: c.image_id for c in candidates[1:-1]}
    assert all(tag.endswith(":parent") for tag in tags)
    assert candidates[-1].source_reference == candidates[-1].image_id
    assert docker_builds.parent_ids == [c.image_id for c in candidates[:-1]]
    owned = lifecycle.OwnedImages(root)
    assert owned.refs == tags
    assert set(owned.ids) == {c.image_id for c in candidates[1:]}
    assert {
        ref for ref in docker_builds.docker.images if ref.startswith("booley-lifecycle-")
    } == set(tags)
    keys = [
        "booley-runtime-base",
        "booley-standard-substrate",
        "booley-project-parent",
        "booley-substrate",
    ]
    for spec, key, parent in zip(specs, keys, candidates[:-1], strict=True):
        assert spec.build_contexts == ((key, "docker-image://" + parent.source_reference),)
        assert spec.parent_artifact == parent.image_id
    assert specs[-1].build_args[-2:] == ("--build-arg", "BOOLEY_WHEEL_SHA256=" + _WHEEL_SHA256)
    assert {arg.partition("=")[0] for arg in specs[-1].build_args[1::2]} == {
        "BOOLEY_PAYLOAD_FINGERPRINT",
        "BOOLEY_SOURCE_REVISION",
        "BOOLEY_SOURCE_UPDATED_AT",
        "BOOLEY_VERSION",
        "BOOLEY_WHEEL_SHA256",
    }
    assert (lifecycle.LABEL_WHEEL_SHA256, _WHEEL_SHA256) in specs[-1].labels
    assert candidates[-1].wheel_sha256 == _WHEEL_SHA256
    build_execution.commit_convergence(prepared)
    assert not [ref for ref in docker_builds.docker.images if ref.startswith("booley-lifecycle-")]
    for node, image in zip(planned.nodes[1:], candidates[1:], strict=True):
        assert docker_builds.docker.image_id(node.reference) == image.image_id
    generated = {name: body.encode() for name, body in planned.nodes[3].generated_files}
    assert recipe.read_bytes() == generated["Dockerfile"]
    source = booley.version_attribution.source_root
    _assert_schema_one_labels(
        specs[0].labels,
        repo_layer_inputs(source, ImageLayer.STANDARD_SUBSTRATE, parent_id=candidates[0].image_id),
    )
    _assert_schema_one_labels(
        specs[1].labels,
        repo_layer_inputs(source, ImageLayer.RISCV_SUBSTRATE, parent_id=candidates[1].image_id),
    )
    _assert_schema_one_labels(
        specs[3].labels,
        repo_layer_inputs(
            source,
            ImageLayer.WHEEL_OVERLAY,
            flavor=SandboxFlavor.RISCV,
            parent_id=candidates[3].image_id,
            wheel_source_fingerprint=_WHEEL_SOURCE,
        ),
    )
    digests = collect_context_digests(recipe.parent, overrides=generated)
    _assert_schema_one_labels(
        specs[2].labels,
        LayerInputs(
            ImageLayer.PROJECT_SUBSTRATE,
            SandboxFlavor.RISCV,
            digests["Dockerfile"],
            context_file_digests=digests,
            parent_id=candidates[2].image_id,
            requirements_sha256=digests["requirements.txt"],
        ),
    )


def test_prepare_labels_the_standard_chain_with_schema_one_inputs(
    tmp_path: Path, docker_builds: SimpleNamespace
) -> None:
    planned = docker_builds.refresh_plan(_project(tmp_path))

    prepared = build_execution.prepare_convergence(planned)

    substrate, overlay = docker_builds.specs
    source = booley.version_attribution.source_root
    _assert_schema_one_labels(
        substrate.labels,
        repo_layer_inputs(
            source, ImageLayer.STANDARD_SUBSTRATE, parent_id=prepared.candidates[0].image_id
        ),
    )
    _assert_schema_one_labels(
        overlay.labels,
        repo_layer_inputs(
            source,
            ImageLayer.WHEEL_OVERLAY,
            flavor=SandboxFlavor.STANDARD,
            parent_id=prepared.candidates[1].image_id,
            wheel_source_fingerprint=_WHEEL_SOURCE,
        ),
    )


@pytest.mark.parametrize(
    ("knobs", "message"),
    [
        pytest.param({"wheels": 0}, "exactly one wheel", id="no-wheel"),
        pytest.param({"wheels": 2}, "exactly one wheel", id="two-wheels"),
        pytest.param({"fingerprint": "actual"}, "source fingerprint", id="wheel-source-drift"),
        pytest.param(
            {"results": {lifecycle.ImageRole.WHEEL_OVERLAY: 1}},
            "wheel-overlay build failed",
            id="build-failure",
        ),
        pytest.param({"wheel_built": False}, "wheel build failed", id="declined-wheel-build"),
        pytest.param(
            {"contracts": replace(_BUILD_CONTRACTS, standard_substrate="other")},
            "standard-substrate build context differs",
            id="standard-contract-drift",
        ),
        pytest.param(
            {"packaged_drift": True},
            "differs from the installed package data",
            id="packaged-substrate-drift",
        ),
        pytest.param(
            {"parent": "missing:parent"}, "could not resolve prepared parent", id="parent"
        ),
        pytest.param({"role": lifecycle.ImageRole.EXTERNAL}, "unsupported image role", id="role"),
    ],
)
def test_prepare_refuses_inconsistent_build_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    docker_builds: SimpleNamespace,
    knobs: dict,
    message: str,
) -> None:
    planned = docker_builds.refresh_plan(_project(tmp_path))
    # A crafted plan reaches guards no real plan can: the wheel node names the change.
    knobs = dict(knobs)  # parametrize objects are reused when CI repeats a test
    if knobs.pop("packaged_drift", False):
        # The package data changed after planning: the checkout copies another verible.py.
        drifted_root, drifted_docker = _source_recipe_tree(tmp_path, "drifted-package")
        verible = drifted_root / "src" / "booley" / "data" / "edalize" / "verible.py"
        verible.write_text("# drifted\n", encoding="utf-8", newline="\n")
        monkeypatch.setattr(  # boundary: package data
            lifecycle, "docker_data_dir", lambda: drifted_docker
        )
    changes = {key: knobs.pop(key) for key in ("parent", "role") if key in knobs}
    if changes:
        planned = replace(
            planned, nodes=(*planned.nodes[:-1], replace(planned.nodes[-1], **changes))
        )
    for name, value in knobs.items():
        setattr(docker_builds, name, value)

    with pytest.raises(lifecycle.ImageLifecycleError, match=message):
        build_execution.prepare_convergence(planned)


@pytest.mark.parametrize(
    ("planted", "failure"),
    [
        pytest.param({LABEL_IMAGE_INPUT_HASH: "0" * 64}, "invalid provenance", id="input-hash"),
        pytest.param({lifecycle.LABEL_RECIPE_FINGERPRINT: "drifted"}, None, id="v3-label-only"),
    ],
)
def test_reconcile_planned_keeps_managed_tags_when_a_candidate_fails_verification(
    tmp_path: Path, docker_builds: SimpleNamespace, planted: dict[str, str], failure: str | None
) -> None:
    root = _project(tmp_path)
    planned = docker_builds.refresh_plan(root)
    docker = docker_builds.docker
    docker_builds.labels = planted
    before = {node.reference: docker.image_id(node.reference) for node in planned.nodes}

    if failure is None:
        result = harness_lifecycle.reconcile_planned(
            lifecycle.ProjectImageScope(root), lifecycle.Intent.REFRESH
        )
        assert result.status is lifecycle.Status.CHANGED
        assert docker.image_id(planned.selected_reference) != before[planned.selected_reference]
        return
    with pytest.raises(lifecycle.ImageLifecycleError, match=failure):
        harness_lifecycle.reconcile_planned(
            lifecycle.ProjectImageScope(root), lifecycle.Intent.REFRESH
        )

    assert {name: docker.image_id(name) for name in before} == before


def _release_puller(
    monkeypatch: pytest.MonkeyPatch, docker: FakeDocker, labels: dict[str, str] | None
) -> None:
    """Fake the registry pull: plant the remote tag with *labels*, or fail when None."""

    def pull(version: str, image: str = lifecycle.BASE_IMAGE, *, reporter: object = None) -> bool:
        del reporter
        if labels is not None:
            docker.images[remote_tag(image, version)] = ("sha256:" + "a" * 64, labels)
        return labels is not None

    # Private seam: the registry pull is the network boundary.
    monkeypatch.setattr(  # boundary: the registry pull
        build_execution, "_try_pull_image", pull
    )


@pytest.mark.parametrize(
    ("case", "message"),
    [
        pytest.param("verified", None, id="verified"),
        pytest.param("pull-fails", "could not pull", id="pull-fails"),
        pytest.param("local-parent", "not digest-qualified", id="local-parent"),
        pytest.param("other-role", "no complete published", id="other-role"),
        pytest.param("other-flavor", "image is booley-sandbox-riscv", id="other-flavor"),
    ],
)
def test_prepare_pulls_complete_release_and_refuses_other_roles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    docker_builds: SimpleNamespace,
    case: str,
    message: str | None,
) -> None:
    planned = lifecycle.plan(
        lifecycle.ProjectImageScope(_project(tmp_path)),
        docker=docker_builds.docker,
        artifact_policy=lifecycle.ArtifactPolicy.VERIFIED_RELEASE_ONLY,
    )
    node = planned.nodes[0]
    # A published release without the selection label still verifies.
    labels = _registry_labels(node, "ghcr.io/boldaxolotl/booley-sandbox-base@sha256:" + "d" * 64)
    labels.pop(lifecycle.LABEL_LOGICAL_SELECTION_FINGERPRINT)
    labels[lifecycle.LABEL_WHEEL_SHA256] = "e" * 64
    if case == "local-parent":
        labels[LABEL_IMAGE_PARENT_ID] = "sha256:" + "d" * 64
    if case == "other-role":
        planned = replace(
            planned, nodes=(replace(node, role=lifecycle.ImageRole.STANDARD_SUBSTRATE),)
        )
    if case == "other-flavor":
        docker_builds.docker.environments["sha256:" + "a" * 64] = RISCV_ENVIRONMENT
    _release_puller(monkeypatch, docker_builds.docker, None if case == "pull-fails" else labels)

    if message is not None:
        with pytest.raises(lifecycle.ImageLifecycleError, match=message):
            build_execution.prepare_convergence(planned)
        return
    prepared = build_execution.prepare_convergence(planned)

    assert prepared.candidates[-1].source_reference == remote_tag(lifecycle.BASE_IMAGE, "0.2.6")


@pytest.mark.parametrize(
    "policy", [lifecycle.ArtifactPolicy.LOCAL_ONLY, lifecycle.ArtifactPolicy.VERIFIED_RELEASE_ONLY]
)
def test_plan_refuses_a_source_without_wheel_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: lifecycle.ArtifactPolicy
) -> None:
    pin_image_inputs(monkeypatch, wheel=None)

    with pytest.raises(lifecycle.ImageLifecycleError, match="wheel-source fingerprint"):
        lifecycle.plan(
            lifecycle.ProjectImageScope(_project(tmp_path)),
            docker=FakeDocker({}),
            artifact_policy=policy,
        )


def _incremental_node(
    tmp_path: Path,
    role: lifecycle.ImageRole,
    *,
    source: str | None = None,
    policy: lifecycle.ArtifactPolicy = lifecycle.ArtifactPolicy.LOCAL_ONLY,
) -> lifecycle.ImageNode:
    return lifecycle.ImageNode(
        role.value,
        tmp_path / f"{role.value}.Dockerfile",
        lifecycle.PayloadProvenance("3", "0.2.6", "payload"),
        lifecycle.BuildProvenance("recipe", None),
        role=role,
        effective_inputs="inputs",
        wheel_source_fingerprint=source,
        acquisition_policy=policy,
    )


def test_runtime_plan_rejects_wrong_scope_and_external_image(tmp_path: Path) -> None:
    docker = FakeDocker({})
    with pytest.raises(TypeError, match="ProjectImageScope"):
        lifecycle.plan(object(), docker=docker)  # type: ignore[arg-type]
    with pytest.raises(lifecycle.ImageLifecycleError, match="externally managed"):
        lifecycle.plan(
            lifecycle.ProjectImageScope(_project(tmp_path, "acme/custom")), docker=docker
        )


def _installed_project_graph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[FakeDocker, lifecycle.LifecyclePlan]:
    """A current Project graph in a fake Docker, plus the plan that produced it."""
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    planned = lifecycle.plan(lifecycle.ProjectImageScope(_project(tmp_path)), docker=docker)
    _install_planned_graph(docker, planned.nodes)
    return docker, planned


# Private seam: the next three checks call ``_planned_reason`` and
# ``_verify_prepared_image`` directly; the plan and prepare paths read the selected
# image more than once by design.
def _check_planned_reason(docker: FakeDocker, planned: lifecycle.LifecyclePlan) -> str:
    node = planned.nodes[-1]
    assert lifecycle._planned_reason(node, docker, parent_invalid=False) is None
    return node.reference


def _check_planned_result(docker: FakeDocker, planned: lifecycle.LifecyclePlan) -> str:
    result = lifecycle.planned_result(planned, docker)
    assert result.selected_id is not None
    return planned.steps[-1].source_reference or planned.selected_reference


# Private seam: see the note above ``_check_planned_reason``.
def _check_verify_prepared(docker: FakeDocker, planned: lifecycle.LifecyclePlan) -> str:
    node = planned.nodes[-1]
    parent_id = docker.image_id(node.parent)
    docker.reads.clear()
    prepared = lifecycle._verify_prepared_image(
        node, node.reference, parent_id, docker, source_root=None
    )
    assert prepared.image_id == docker.images[node.reference][0]
    return node.reference


@pytest.mark.parametrize(
    "check",
    [_check_planned_reason, _check_planned_result, _check_verify_prepared],
    ids=lambda check: check.__name__,
)
def test_per_image_check_inspects_checked_image_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, check
) -> None:
    docker, planned = _installed_project_graph(tmp_path, monkeypatch)
    docker.reads.clear()

    checked = check(docker, planned)

    # Reads of other images (parent, runtime base) are separate and not counted.
    reads = [read for read in docker.reads if read[1] == checked]
    assert reads == [("inspect", checked)]


def test_descends_from_needs_both_images_and_a_nonempty_layer_prefix() -> None:
    def image(*layers: str) -> ImageMetadata:
        return ImageMetadata("ref", "sha256:id", {}, {}, layers)

    assert lifecycle.descends_from(image("a"), image("a", "b"))
    assert not lifecycle.descends_from(image("a", "b"), image("a"))
    assert not lifecycle.descends_from(image("a"), image("x", "b"))
    assert not lifecycle.descends_from(image(), image("a"))
    assert not lifecycle.descends_from(None, image("a"))
    assert not lifecycle.descends_from(image("a"), None)


_V3_DRIFT = {
    lifecycle.LABEL_RECIPE_FINGERPRINT: "changed",
    lifecycle.LABEL_EFFECTIVE_INPUTS: "changed",
    lifecycle.LABEL_LOGICAL_SELECTION_FINGERPRINT: "changed",
    lifecycle.LABEL_ARTIFACT_ROLE: "project-overlay",
    lifecycle.LABEL_BUILD_ORIGIN: "registry",
    lifecycle.LABEL_PARENT_ARTIFACT_KIND: PARENT_ARTIFACT_REGISTRY_DIGEST,
}


def test_plan_and_prepare_reject_wrong_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker, planned = _installed_project_graph(tmp_path, monkeypatch)
    scope = lifecycle.ProjectImageScope(planned.project_root)
    final = planned.nodes[-1]
    labels = docker.images[final.reference][1]

    def reason() -> str:
        return lifecycle.plan(scope, docker=docker).steps[-1].reason.code

    labels.update(_V3_DRIFT)
    assert reason() == "current"
    labels[LABEL_IMAGE_INPUT_HASH] = "0" * 64
    assert reason() == "inputs-changed"
    labels[LABEL_IMAGE_INPUT_HASH] = _contract_labels(
        final, labels[LABEL_IMAGE_PARENT_ID], SandboxFlavor.STANDARD
    )[LABEL_IMAGE_INPUT_HASH]
    labels[LABEL_IMAGE_PARENT_ID] = "sha256:" + "e" * 64
    assert reason() == "parent-changed"
    labels[LABEL_IMAGE_PARENT_ID] = docker.image_id(final.parent)
    labels.pop(lifecycle.LABEL_WHEEL_SHA256)
    assert reason() == "inputs-changed"
    # The parent can vanish after the parent step reused it; `plan` never reaches this.
    missing = replace(final, parent="missing-parent")
    gone = lifecycle._planned_reason(missing, docker, parent_invalid=False)
    assert gone is not None and gone.code == "parent-changed"
    assert "missing" in gone.message

    refresh = lifecycle.plan(scope, docker=docker, intent=lifecycle.Intent.REFRESH)

    class NoWheelShaBuilder(TransactionBuilder):
        def prepare(self, node, *, parent_reference: str | None, iidfile: Path) -> str:
            built = super().prepare(node, parent_reference=parent_reference, iidfile=iidfile)
            self.docker.images[built][1].pop(lifecycle.LABEL_WHEEL_SHA256, None)
            return built

    class VanishingBuilder(TransactionBuilder):
        def prepare(self, node, *, parent_reference: str | None, iidfile: Path) -> str:
            return "missing"

    with pytest.raises(lifecycle.ImageLifecycleError, match="no wheel SHA"):
        lifecycle.prepare(refresh, docker=docker, builder=NoWheelShaBuilder(docker))
    with pytest.raises(lifecycle.ImageLifecycleError, match="disappeared"):
        lifecycle.prepare(refresh, docker=docker, builder=VanishingBuilder(docker))


def test_runtime_mutation_requires_an_orchestrator_adapter(tmp_path: Path) -> None:
    assert not hasattr(lifecycle.ImageNode, "expected_labels")
    assert not hasattr(lifecycle, "_transaction_build_adapter")
    docker = FakeDocker({})
    with pytest.raises(TypeError, match="builder"):
        lifecycle.prepare(SimpleNamespace(project_root=tmp_path), docker=docker)


# Selection fingerprints the release path produced when it repeated the image
# chain by hand, for the fixture in ``_release_recipes`` below. Never recompute.
_PRE_CHANGE_RELEASE_FINGERPRINTS = {
    "booley-sandbox": "8e3626aec0404786a141cb691f924a4a9f3cadc74ab80122596f0951ec96f9b6",
    "booley-sandbox-riscv": "04bc281c2e53e83b0a1f94ce35d22fae0f6d0b9d2e218276342803f28da8f95a",
}


def _release_recipes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> lifecycle.ImageBuildContracts:
    """Shipped recipe files whose body names the file, with fixed build contracts."""
    for name in (
        "Dockerfile.base",
        "Dockerfile.substrate",
        "Dockerfile.riscv",
        "Dockerfile.wheel",
    ):
        (tmp_path / name).write_text(f"FROM scratch\n# {name}\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(lifecycle, "docker_data_dir", lambda: tmp_path)
    return lifecycle.ImageBuildContracts("runtime-contract", "standard-contract")


@pytest.mark.parametrize("selected", sorted(_PRE_CHANGE_RELEASE_FINGERPRINTS))
def test_release_selection_fingerprint_is_pinned_to_pre_change_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selected: str
) -> None:
    contracts = _release_recipes(tmp_path, monkeypatch)
    scope = lifecycle.ProjectImageScope(_project(tmp_path, selected))

    def fingerprint() -> str | None:
        planned = lifecycle.plan(
            scope,
            docker=FakeDocker({}),
            artifact_policy=lifecycle.ArtifactPolicy.VERIFIED_RELEASE_ONLY,
        )
        return planned.nodes[0].logical_selection_fingerprint

    pin_image_inputs(monkeypatch, contracts=contracts)
    assert fingerprint() == _PRE_CHANGE_RELEASE_FINGERPRINTS[selected]
    # The selection follows the chain's contracts.
    pin_image_inputs(monkeypatch, contracts=replace(contracts, runtime_base="another"))
    assert fingerprint() != _PRE_CHANGE_RELEASE_FINGERPRINTS[selected]


@pytest.mark.parametrize("intent", [lifecycle.Intent.CHECK, lifecycle.Intent.ENSURE])
def test_host_reconcile_of_distribution_without_contract_metadata_is_refused(
    monkeypatch: pytest.MonkeyPatch, intent: lifecycle.Intent
) -> None:
    from booley.runtime.version_attribution import VersionOrigin

    monkeypatch.setattr(
        booley,
        "version_attribution",
        SimpleNamespace(origin=VersionOrigin.DISTRIBUTION, source_root=None),
    )
    monkeypatch.setattr(
        lifecycle,
        "expected_image_build_contracts",
        lambda _attribution: (_ for _ in ()).throw(lifecycle.ImageBuildContractMetadataError("x")),
    )

    with pytest.raises(lifecycle.InstalledImageContractError):
        harness_lifecycle.reconcile(intent)


def test_official_release_plan_observes_only_selected_complete_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path, "booley-sandbox-riscv")
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    contracts = lifecycle.ImageBuildContracts("a" * 64, "b" * 64)
    pin_image_inputs(monkeypatch, contracts=contracts)
    # Private seam: the expected node is the planner's own release node; the
    # assertion below pins that the plan uses it unchanged.
    node = lifecycle._complete_release_node("booley-sandbox-riscv", contracts)
    labels = _registry_labels(node, "ghcr.io/boldaxolotl/booley-sandbox-base@sha256:" + "d" * 64)
    labels[lifecycle.LABEL_WHEEL_SHA256] = "e" * 64
    docker.images[node.reference] = ("sha256:" + "a" * 64, labels)
    docker.environments["sha256:" + "a" * 64] = RISCV_ENVIRONMENT

    planned = lifecycle.plan(
        lifecycle.ProjectImageScope(root),
        docker=docker,
        artifact_policy=lifecycle.ArtifactPolicy.VERIFIED_RELEASE_ONLY,
    )

    assert planned.nodes == (
        replace(
            node,
            reference=lifecycle.project_image.project_image_name(root),
            published_reference="booley-sandbox-riscv",
        ),
    )
    assert planned.steps[0].action is lifecycle.PlanAction.REUSE

    docker.images[node.reference][1][lifecycle.LABEL_RUNTIME_BASE_CONTRACT] = "wrong"
    stale = lifecycle.plan(
        lifecycle.ProjectImageScope(root),
        docker=docker,
        artifact_policy=lifecycle.ArtifactPolicy.VERIFIED_RELEASE_ONLY,
    )
    assert stale.steps[0].action is lifecycle.PlanAction.PULL
    assert stale.steps[0].reason.code == "missing"


def test_official_release_project_requirements_use_local_overlay_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path, "booley-sandbox-riscv")
    requirement = root / "requirements.txt"
    requirement.write_text("cocotb==2.0.1\n", encoding="utf-8")
    config = root / ".booley" / "config" / "booley.toml"
    config.write_text(
        '[sandbox]\nimage = "booley-sandbox-riscv"\npip_requirements = ["requirements.txt"]\n',
        encoding="utf-8",
    )
    pin_image_inputs(monkeypatch, contracts=lifecycle.ImageBuildContracts("a" * 64, "b" * 64))

    planned = lifecycle.plan(
        lifecycle.ProjectImageScope(root),
        docker=FakeDocker({}),
        artifact_policy=lifecycle.ArtifactPolicy.VERIFIED_RELEASE_THEN_LOCAL,
    )

    assert [node.reference for node in planned.nodes] == [
        lifecycle.project_image.project_image_name(root) + "-release",
        lifecycle.project_image.project_image_name(root),
    ]
    assert [node.role for node in planned.nodes] == [
        lifecycle.ImageRole.WHEEL_OVERLAY,
        lifecycle.ImageRole.PROJECT_OVERLAY,
    ]
    assert [node.acquisition_policy for node in planned.nodes] == [
        lifecycle.ArtifactPolicy.VERIFIED_RELEASE_ONLY,
        lifecycle.ArtifactPolicy.LOCAL_ONLY,
    ]
    assert [step.action for step in planned.steps] == [
        lifecycle.PlanAction.PULL,
        lifecycle.PlanAction.BUILD,
    ]


def test_hybrid_project_selection_fingerprint_includes_release_flavor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path)
    (root / "requirements.txt").write_text("cocotb==2.0.1\n", encoding="utf-8")
    pin_image_inputs(monkeypatch, contracts=lifecycle.ImageBuildContracts("a" * 64, "b" * 64))
    fingerprints = []
    for configured in ("booley-sandbox", "booley-sandbox-riscv"):
        (root / ".booley" / "config" / "booley.toml").write_text(
            f'[sandbox]\nimage = "{configured}"\npip_requirements = ["requirements.txt"]\n',
            encoding="utf-8",
        )
        planned = lifecycle.plan(
            lifecycle.ProjectImageScope(root),
            docker=FakeDocker({}),
            artifact_policy=lifecycle.ArtifactPolicy.VERIFIED_RELEASE_THEN_LOCAL,
        )
        fingerprints.append(planned.nodes[-1].logical_selection_fingerprint)

    assert fingerprints[0] != fingerprints[1]


@pytest.mark.parametrize(
    ("installed", "switched"),
    [
        (lifecycle.BASE_IMAGE, "booley-sandbox-riscv"),
        ("booley-sandbox-riscv", lifecycle.BASE_IMAGE),
    ],
)
def test_source_project_check_detects_a_flavor_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installed: str, switched: str
) -> None:
    root = _project(tmp_path, installed)
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    pin_image_inputs(monkeypatch)
    _install_planned_graph(
        docker, lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker).nodes
    )
    assert _check_project(root, docker).status is lifecycle.Status.CURRENT

    (root / ".booley" / "config" / "booley.toml").write_text(
        f'[sandbox]\nimage = "{switched}"\n', encoding="utf-8", newline="\n"
    )

    assert _check_project(root, docker).status is lifecycle.Status.STALE


@pytest.mark.parametrize(
    ("embedded", "requirements", "policy"),
    [
        (True, True, lifecycle.ArtifactPolicy.VERIFIED_RELEASE_THEN_LOCAL),
        (True, False, lifecycle.ArtifactPolicy.VERIFIED_RELEASE_ONLY),
        (False, True, lifecycle.ArtifactPolicy.LOCAL_ONLY),
    ],
)
def test_official_release_artifact_policy_follows_embedding_and_overlay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    embedded: bool,
    requirements: bool,
    policy: lifecycle.ArtifactPolicy,
) -> None:
    root = _project(tmp_path)
    if requirements:
        (root / "requirements.txt").write_text("cocotb==2.0.1\n", encoding="utf-8")
        (root / ".booley" / "config" / "booley.toml").write_text(
            '[sandbox]\npip_requirements = ["requirements.txt"]\n', encoding="utf-8"
        )
    _wire(monkeypatch, FakeDocker({}))
    monkeypatch.setattr(
        booley,
        "version_attribution",
        SimpleNamespace(origin=VersionOrigin.DISTRIBUTION, version="0.2.6", source_root=None),
    )
    monkeypatch.setattr(build_execution, "embedded_official_release", lambda: embedded)

    planned = harness_lifecycle.plan(lifecycle.ProjectImageScope(root))

    assert planned.acquisition_policy is policy
    if policy is lifecycle.ArtifactPolicy.VERIFIED_RELEASE_THEN_LOCAL:
        assert [node.reference for node in planned.nodes] == [
            lifecycle.project_image.project_image_name(root) + "-release",
            lifecycle.project_image.project_image_name(root),
        ]
        assert [node.acquisition_policy for node in planned.nodes] == [
            lifecycle.ArtifactPolicy.VERIFIED_RELEASE_ONLY,
            lifecycle.ArtifactPolicy.LOCAL_ONLY,
        ]


def _labels(*, payload: str, recipe: str, parent: str | None = None) -> dict[str, str]:
    values = {
        lifecycle.LABEL_SCHEMA: lifecycle.PROVENANCE_SCHEMA,
        LABEL_PAYLOAD_FINGERPRINT: payload,
        lifecycle.LABEL_RECIPE_FINGERPRINT: recipe,
        lifecycle.LABEL_VERSION: "0.2.6",
        lifecycle.LABEL_BUILD_ORIGIN: "local",
    }
    if parent is not None:
        values[lifecycle.LABEL_PARENT_ARTIFACT] = parent
        values[lifecycle.LABEL_PARENT_ARTIFACT_KIND] = lifecycle.PARENT_ARTIFACT_LOCAL_IMAGE_ID
    return values


def _registry_labels(
    node: lifecycle.ImageNode, parent: str, *, overrides: dict[str, str] | None = None
) -> dict[str, str]:
    labels = _node_labels(node)
    labels.update(
        {
            lifecycle.LABEL_BUILD_ORIGIN: "registry",
            lifecycle.LABEL_PARENT_ARTIFACT: parent,
            lifecycle.LABEL_PARENT_ARTIFACT_KIND: PARENT_ARTIFACT_REGISTRY_DIGEST,
            **_contract_labels(node, parent, _node_flavor(node, SandboxFlavor.STANDARD)),
            **(overrides or {}),
        }
    )
    return labels


def _stage_registry_candidate(
    docker: FakeDocker,
    node: lifecycle.ImageNode,
    reference: str,
    *,
    image_id: str | None = None,
    label_overrides: dict[str, str] | None = None,
) -> str:
    labels = _registry_labels(
        node,
        "ghcr.io/boldaxolotl/booley-sandbox-base@sha256:" + "e" * 64,
        overrides=label_overrides,
    )
    docker.images[reference] = (image_id or "sha256:" + "a" * 64, labels)
    return reference


def test_host_reconcile_never_reads_project_configuration(monkeypatch):
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    # Private seam: the host plan takes no Project root, so the only observable
    # proof that it reads no Project configuration is a tripwire on the reader.
    monkeypatch.setattr(
        lifecycle,
        "_selected_reference",
        lambda _root: (_ for _ in ()).throw(AssertionError("Project config read")),
    )

    result = _reconcile_host(docker, lifecycle.Intent.CHECK)

    assert result.selected_reference == lifecycle.BASE_IMAGE
    assert result.status is lifecycle.Status.STALE


@pytest.mark.parametrize("schema", ["1", None], ids=["schema-1", "no-schema"])
def test_host_base_without_current_provenance_schema_is_stale_and_rebuilt(
    monkeypatch: pytest.MonkeyPatch, schema: str | None
) -> None:
    """Pre-0.3.0 schema one and schema-less base images are no longer migrated."""
    labels = {} if schema is None else {lifecycle.LABEL_SCHEMA: schema}
    docker = FakeDocker({lifecycle.BASE_IMAGE: ("sha256:" + "a" * 64, labels)})
    _wire(monkeypatch, docker)

    checked = _reconcile_host(docker, lifecycle.Intent.CHECK)

    assert checked.status is lifecycle.Status.STALE
    assert lifecycle.BASE_IMAGE in [item.message.split(": ")[0] for item in checked.diagnostics]
    assert not docker.mutations

    _reconcile_host(docker, lifecycle.Intent.ENSURE)

    assert docker.images[lifecycle.BASE_IMAGE][1][LABEL_IMAGE_SCHEMA] == "1"


def test_image_without_schema_one_labels_is_rebuilt_once(monkeypatch: pytest.MonkeyPatch) -> None:
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    _install_planned_graph(docker, lifecycle.plan(lifecycle.HostImageScope(), docker=docker).nodes)
    for _image_id, labels in docker.images.values():
        for name in (LABEL_IMAGE_SCHEMA, LABEL_IMAGE_INPUT_HASH, LABEL_IMAGE_PARENT_ID):
            labels.pop(name, None)
    builder = TransactionBuilder(docker)

    checked = _reconcile_host(docker, lifecycle.Intent.CHECK)

    assert checked.status is lifecycle.Status.STALE
    assert any("older provenance labels" in item.message for item in checked.diagnostics)
    assert not docker.mutations
    assert not builder.built

    ensured = _reconcile_host(docker, lifecycle.Intent.ENSURE, builder=builder)
    built = len(builder.built)
    again = _reconcile_host(docker, lifecycle.Intent.ENSURE, builder=builder)

    assert ensured.status is lifecycle.Status.CHANGED
    assert built == 3
    assert again.status is lifecycle.Status.CURRENT
    assert len(builder.built) == built


def test_host_ensure_removes_all_bootstrap_release_tags_when_base_is_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image_id, labels = "sha256:" + "a" * 64, _published_release_labels()
    current_release = "ghcr.io/boldaxolotl/booley-sandbox:0.2.6"
    prior_release = "ghcr.io/boldaxolotl/booley-sandbox:0.2.5"
    docker = FakeDocker(
        {
            lifecycle.BASE_IMAGE: (image_id, labels),
            current_release: (image_id, labels),
            prior_release: ("sha256:" + "b" * 64, {}),
        }
    )
    docker.used_image_ids = frozenset({image_id})
    _wire_official_release(monkeypatch, docker)

    result = _reconcile_host(
        docker, lifecycle.Intent.ENSURE, lifecycle.ArtifactPolicy.VERIFIED_RELEASE_ONLY
    )

    assert result.status is lifecycle.Status.CHANGED
    assert result.changed_images == ()
    assert result.cleanup.removed == (prior_release, current_release)
    assert docker.image_id(lifecycle.BASE_IMAGE) == image_id
    assert docker.image_id(prior_release) is None
    assert docker.image_id(current_release) is None


def test_host_check_reports_release_cleanup_without_mutating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image_id, labels = "sha256:" + "a" * 64, _published_release_labels()
    prior_release = "ghcr.io/boldaxolotl/booley-sandbox:0.2.5"
    docker = FakeDocker(
        {
            lifecycle.BASE_IMAGE: (image_id, labels),
            prior_release: ("sha256:" + "b" * 64, {}),
            "ghcr.io/boldaxolotl/booley-sandbox:latest": (image_id, labels),
            "example.com/booley-sandbox:0.2.4": ("sha256:" + "c" * 64, {}),
        }
    )
    _wire_official_release(monkeypatch, docker)

    result = _reconcile_host(
        docker, lifecycle.Intent.CHECK, lifecycle.ArtifactPolicy.VERIFIED_RELEASE_ONLY
    )

    assert result.status is lifecycle.Status.CURRENT
    assert result.cleanup.pending == (prior_release,)
    assert not result.cleanup.removed
    assert not docker.mutations


def test_host_ensure_retains_release_image_required_by_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prior_id = "sha256:" + "b" * 64
    prior_release = "ghcr.io/boldaxolotl/booley-sandbox:0.2.5"
    docker = FakeDocker({prior_release: (prior_id, {})})
    docker.used_image_ids = frozenset({prior_id})
    _wire(monkeypatch, docker)

    result = _reconcile_host(docker, lifecycle.Intent.ENSURE)

    assert result.cleanup.retained_required == (prior_release,)
    assert docker.image_id(prior_release) == prior_id


def test_host_cleanup_refuses_reference_that_changed_after_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = "ghcr.io/boldaxolotl/booley-sandbox:0.2.5"

    class RetaggedDocker(FakeDocker):
        def image_id(self, image: str) -> str | None:
            if image == release:
                return "sha256:" + "c" * 64
            return super().image_id(image)

    docker = RetaggedDocker({release: ("sha256:" + "b" * 64, {})})
    _wire(monkeypatch, docker)

    with pytest.raises(lifecycle.ImageLifecycleError, match="refused to clean changed"):
        _reconcile_host(docker, lifecycle.Intent.ENSURE)

    assert not any(mutation == ("remove_tag", release) for mutation in docker.mutations)


def test_host_cleanup_failure_does_not_roll_back_reconciled_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = "ghcr.io/boldaxolotl/booley-sandbox:0.2.5"

    class CleanupFailureDocker(FakeDocker):
        def remove_tag(self, image: str) -> None:
            if image == release:
                raise lifecycle.ImageLifecycleError("cleanup denied")
            super().remove_tag(image)

    docker = CleanupFailureDocker({release: ("sha256:" + "b" * 64, {})})
    _wire(monkeypatch, docker)

    with pytest.raises(lifecycle.ImageLifecycleError, match="cleanup denied"):
        _reconcile_host(docker, lifecycle.Intent.ENSURE)

    assert docker.image_id(lifecycle.BASE_IMAGE) is not None
    assert docker.image_id(release) is not None


def test_check_rejects_same_version_with_different_payload(tmp_path: Path, monkeypatch):
    root = _project(tmp_path)
    docker = FakeDocker(
        {
            "booley-sandbox": (
                "sha256:" + "a" * 64,
                _labels(payload="payload-old", recipe="ignored"),
            )
        }
    )
    _wire(monkeypatch, docker)

    result = _check_project(root, docker)

    assert result.status is lifecycle.Status.STALE
    assert result.selected_id is None
    assert not docker.mutations


def test_check_rejects_local_base_when_stable_contract_changed(tmp_path: Path, monkeypatch):
    root = _project(tmp_path)
    stable_id = "sha256:" + "9" * 64
    recipe = "recipe"
    docker = FakeDocker(
        {
            lifecycle.STABLE_RUNTIME_BASE_IMAGE: (
                stable_id,
                {"io.booley.runtime-base.contract": "old-contract"},
            ),
            lifecycle.BASE_IMAGE: (
                "sha256:" + "a" * 64,
                _labels(payload="payload-new", recipe=recipe, parent=stable_id),
            ),
        }
    )
    _wire(monkeypatch, docker)
    docker.images[lifecycle.STABLE_RUNTIME_BASE_IMAGE][1]["io.booley.runtime-base.contract"] = (
        "old-contract"
    )

    with pytest.raises(lifecycle.ImageLifecycleError, match="booley bootstrap"):
        _check_project(root, docker)

    # Bootstrap owns the runtime base: its own plan rebuilds it instead of naming itself.
    host = _reconcile_host(docker, lifecycle.Intent.CHECK)
    assert host.diagnostics[0].message.startswith(lifecycle.STABLE_RUNTIME_BASE_IMAGE)


def test_packaged_install_rejects_exact_local_parent_when_contract_is_unavailable(
    tmp_path: Path, monkeypatch
):
    import booley
    from booley.runtime.version_attribution import VersionAttribution, VersionOrigin

    root = _project(tmp_path)
    stable_id = "sha256:" + "9" * 64
    recipe = "recipe"
    docker = FakeDocker(
        {
            lifecycle.STABLE_RUNTIME_BASE_IMAGE: (stable_id, {}),
            lifecycle.BASE_IMAGE: (
                "sha256:" + "a" * 64,
                _labels(payload="payload-new", recipe=recipe, parent=stable_id),
            ),
        }
    )
    _wire(monkeypatch, docker, pin_contracts=False)
    monkeypatch.setattr(
        booley,
        "version_attribution",
        VersionAttribution(
            version="0.2.6", origin=VersionOrigin.DISTRIBUTION, distribution_name="booley-rtl"
        ),
    )

    with pytest.raises(
        lifecycle.InstalledImageContractError, match="compatibility metadata"
    ) as caught:
        _check_project(root, docker)

    assert "then run the command again" in str(caught.value)
    assert "session refresh" not in str(caught.value)


def _wire_distribution_pull(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    stamped: bool = True,
    outcome: str = "published",
    docker: FakeDocker | None = None,
) -> tuple[FakeDocker, list[tuple[str, str]]]:
    import booley
    from booley.runtime.version_attribution import VersionAttribution, VersionOrigin

    _package_root, docker_dir = _source_recipe_tree(tmp_path, "package")
    monkeypatch.setattr(build_execution, "docker_data_dir", lambda: docker_dir)
    monkeypatch.setattr(lifecycle, "docker_data_dir", lambda: docker_dir)
    monkeypatch.setattr(
        booley,
        "version_attribution",
        VersionAttribution(
            version="0.2.6", origin=VersionOrigin.DISTRIBUTION, distribution_name="booley-rtl"
        ),
    )
    docker = FakeDocker({}) if docker is None else docker
    if stamped:
        _wire_official_release(monkeypatch, docker)
        # boundary: official-release install attribution has no public entry point
        monkeypatch.setattr(build_execution, "embedded_official_release", lambda: True)
    else:
        _wire(monkeypatch, docker)
    pulls: list[tuple[str, str]] = []

    def pull(version: str, image: str = lifecycle.BASE_IMAGE, *, reporter: object = None) -> bool:
        del reporter
        pulls.append((version, image))
        if outcome == "fails":
            return False
        labels = (
            _stale_release_labels() if outcome == "unverifiable" else _published_release_labels()
        )
        docker.images[remote_tag(image, version)] = ("sha256:" + "a" * 64, labels)
        return True

    # Private seam: the registry pull is the network boundary.
    monkeypatch.setattr(  # boundary: the registry pull
        build_execution, "_try_pull_image", pull
    )
    return docker, pulls


_V3_PROVENANCE_LABELS = (
    lifecycle.LABEL_SCHEMA,
    lifecycle.LABEL_ARTIFACT_ROLE,
    lifecycle.LABEL_EFFECTIVE_INPUTS,
    lifecycle.LABEL_RECIPE_FINGERPRINT,
    lifecycle.LABEL_BUILD_ORIGIN,
    lifecycle.LABEL_PARENT_ARTIFACT,
    lifecycle.LABEL_PARENT_ARTIFACT_KIND,
    lifecycle.LABEL_LOGICAL_SELECTION_FINGERPRINT,
)


def _installed_shipped_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flavor: str
) -> tuple[Path, FakeDocker, Path]:
    """An installed distribution (no source checkout) holding the chain `build.sh` labels.

    The substrates are labelled from the packaged tree the installation reads; the runtime
    base and wheel overlay from a source tree the installation cannot read; no image carries
    a v3 provenance label. Returns the Project root, Docker and the packaged tree root.
    """
    from booley.runtime.version_attribution import VersionAttribution

    package_root, docker_dir = _source_recipe_tree(tmp_path, "package")
    source_root, _source_docker = _source_recipe_tree(tmp_path, "build-checkout")
    monkeypatch.setattr(  # boundary: package data
        build_execution, "docker_data_dir", lambda: docker_dir
    )
    monkeypatch.setattr(lifecycle, "docker_data_dir", lambda: docker_dir)  # boundary: package data
    monkeypatch.setattr(  # boundary: the installed distribution
        booley,
        "version_attribution",
        VersionAttribution(
            version="0.2.6", origin=VersionOrigin.DISTRIBUTION, distribution_name="booley-rtl"
        ),
    )
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    pin_image_inputs(monkeypatch, contracts=_BUILD_CONTRACTS)
    root = _project(tmp_path, flavor)
    planned = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    _install_planned_graph(docker, planned.nodes, source_tree=source_root)
    for _image_id, labels in docker.images.values():
        for name in _V3_PROVENANCE_LABELS:
            labels.pop(name, None)
    return root, docker, package_root


@pytest.mark.parametrize("flavor", [lifecycle.BASE_IMAGE, "booley-sandbox-riscv"])
def test_installed_distribution_keeps_a_current_shipped_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flavor: str
) -> None:
    root, docker, _package_root = _installed_shipped_chain(tmp_path, monkeypatch, flavor)

    checked = _check_project(root, docker)
    planned = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)

    assert checked.status is lifecycle.Status.CURRENT
    assert {step.reason.code for step in planned.steps} == {"current"}
    assert not docker.mutations


@pytest.mark.parametrize(
    ("edited", "stale"),
    [
        pytest.param(
            "src/booley/data/edalize/verible.py",
            ("inputs-changed", "parent-changed", "parent-changed"),
            id="verible-adapter",
        ),
        pytest.param(
            "src/booley/data/docker/Dockerfile.riscv",
            ("current", "inputs-changed", "parent-changed"),
            id="riscv-recipe",
        ),
    ],
)
def test_installed_distribution_detects_a_changed_packaged_substrate_recipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edited: str, stale: tuple[str, ...]
) -> None:
    root, docker, package_root = _installed_shipped_chain(
        tmp_path, monkeypatch, "booley-sandbox-riscv"
    )
    assert _check_project(root, docker).status is lifecycle.Status.CURRENT

    (package_root / edited).write_text("# edited recipe\n", encoding="utf-8", newline="\n")

    planned = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    assert [step.reason.code for step in planned.steps] == ["current", *stale]
    assert _check_project(root, docker).status is lifecycle.Status.STALE


@pytest.mark.parametrize(
    ("origin", "expected_action"),
    [("source", "would build locally"), ("distribution", "would pull verified release")],
)
def test_check_reports_selected_artifact_source_without_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: str, expected_action: str
) -> None:
    import booley
    from booley.runtime.version_attribution import VersionAttribution, VersionOrigin

    source_root, docker_dir = _source_recipe_tree(tmp_path)
    attribution_kwargs: dict[str, Path | str] = (
        {"source_root": source_root} if origin == "source" else {"distribution_name": "booley-rtl"}
    )
    (docker_dir / "Dockerfile.wheel").write_text("FROM booley-substrate\n", encoding="utf-8")
    monkeypatch.setattr(build_execution, "docker_data_dir", lambda: docker_dir)
    monkeypatch.setattr(lifecycle, "docker_data_dir", lambda: docker_dir)
    monkeypatch.setattr(
        booley,
        "version_attribution",
        VersionAttribution(version="0.2.6", origin=VersionOrigin(origin), **attribution_kwargs),
    )
    monkeypatch.setattr(
        build_execution,
        "embedded_official_release",
        lambda: origin == "distribution",
        raising=False,
    )
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    if origin == "distribution":
        _wire_official_release(monkeypatch, docker)

    result = harness_lifecycle.reconcile(lifecycle.Intent.CHECK)

    assert result.status is lifecycle.Status.STALE
    assert expected_action in result.diagnostics[0].message
    assert not docker.mutations


def _set_source_installation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import booley
    from booley.runtime.version_attribution import VersionAttribution, VersionOrigin

    source_root, docker_dir = _source_recipe_tree(tmp_path)
    monkeypatch.setattr(build_execution, "docker_data_dir", lambda: docker_dir)
    monkeypatch.setattr(lifecycle, "docker_data_dir", lambda: docker_dir)
    monkeypatch.setattr(
        booley,
        "version_attribution",
        VersionAttribution(version="0.2.6", origin=VersionOrigin.SOURCE, source_root=source_root),
    )
    return docker_dir


def test_explicit_external_image_receives_zero_mutations(tmp_path: Path, monkeypatch):
    root = _project(tmp_path, "registry.example/team/custom:latest")
    docker = FakeDocker({"registry.example/team/custom:latest": ("sha256:external", {})})
    _wire(monkeypatch, docker)

    def fail_prepare(*_args: object, **_kwargs: object) -> None:
        pytest.fail("an explicit external image must never be prepared")

    monkeypatch.setattr(build_execution, "prepare_convergence", fail_prepare)

    result = harness_lifecycle.reconcile_planned(
        lifecycle.ProjectImageScope(root), lifecycle.Intent.REFRESH
    )

    assert result.status is lifecycle.Status.EXTERNAL
    assert not docker.mutations


@pytest.mark.parametrize(
    "body, message",
    [
        ("[sandbox\n", "could not parse"),
        ("sandbox = 'wrong shape'\n", "sandbox.*mapping"),
        ("[sandbox]\nimage = 42\n", "sandbox.image.*string"),
        ("[sandbox]\npip_requirements = [42]\n", "pip_requirements.*strings"),
    ],
)
def test_invalid_sandbox_configuration_fails_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, message: str
) -> None:
    root = _project(tmp_path)
    (root / ".booley" / "config" / "booley.toml").write_text(body, encoding="utf-8")
    docker = FakeDocker({})
    _wire(monkeypatch, docker)

    with pytest.raises(lifecycle.ImageLifecycleError, match=message):
        _check_project(root, docker)


def test_missing_configured_requirement_fails_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path)
    (root / ".booley" / "config" / "booley.toml").write_text(
        '[sandbox]\npip_requirements = ["missing.txt"]\n', encoding="utf-8"
    )
    docker = FakeDocker({})
    _wire(monkeypatch, docker)

    with pytest.raises(lifecycle.ImageLifecycleError, match=r"missing\.txt"):
        _check_project(root, docker)


@pytest.fixture
def docker_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDockerCli:
    """A store-backed ``docker`` for the real adapter."""
    return install_fake_docker(tmp_path / "docker-bin", monkeypatch, {}, images={})


_ID = "sha256:" + "a" * 64
_RELEASE = "ghcr.io/boldaxolotl/booley-sandbox:0.2.5"


def _fails(message: str, code: int = 1) -> dict[str, object]:
    return {"stderr": message, "code": code}


def _lost(after: str = "") -> dict[str, object]:
    """No Docker CLI: from the first call, or after the call holding the *after* words."""
    return {"after": after}


def _fail(docker_cli: FakeDockerCli, words: tuple[str, ...], reply) -> AbstractContextManager:
    if "after" not in reply:
        docker_cli.answer(*words, **reply)
    elif not reply["after"]:
        return docker_cli.absent()
    else:
        docker_cli.remove_after = reply["after"]
    return nullcontext()


def _host_release_check() -> lifecycle.LifecycleResult:
    return _reconcile_host(
        lifecycle.docker_adapter(),
        lifecycle.Intent.CHECK,
        lifecycle.ArtifactPolicy.VERIFIED_RELEASE_ONLY,
    )


_DAEMON = _fails("Cannot connect to the Docker daemon", 125)
_NO_FILE = "[Errno 2] No such file or directory: 'docker'"


@pytest.mark.parametrize(
    ("intent", "words", "reply", "outcome"),
    [
        (
            lifecycle.Intent.CHECK,
            ("image", "inspect"),
            _fails("Error: No such image: x"),
            "absent",
        ),
        (lifecycle.Intent.CHECK, ("image", "inspect"), _DAEMON, "Docker daemon"),
        (lifecycle.Intent.CHECK, ("image", "inspect"), _lost(), "cannot inspect Docker image"),
        (lifecycle.Intent.ENSURE, ("image", "inspect", ".Id}}"), _DAEMON, "Docker daemon"),
        (lifecycle.Intent.ENSURE, ("tag",), _fails("tag rejected"), "tag rejected"),
        (lifecycle.Intent.ENSURE, ("tag",), {"stdout": "tag refused", "code": 1}, "tag refused"),
        (lifecycle.Intent.ENSURE, ("tag",), _lost(), "retain image"),
    ],
)
def test_host_reconcile_distinguishes_absent_images_from_docker_failures(
    docker_cli, intent, words, reply, outcome
) -> None:
    if intent is lifecycle.Intent.ENSURE:
        docker_cli.images[lifecycle.BASE_IMAGE] = _ID
    with _fail(docker_cli, words, reply):
        if outcome == "absent":
            result = _host_release_check()
            assert (result.status, result.selected_id) == (lifecycle.Status.STALE, None)
            return
        with pytest.raises(lifecycle.ImageLifecycleError, match=outcome):
            if intent is lifecycle.Intent.CHECK:
                _host_release_check()
            # Private seam: a tag moves only in a ``commit`` that needs a whole verified chain.
            elif words[0] == "tag":
                lifecycle._DockerCli().tag(_ID, lifecycle.BASE_IMAGE)
            else:
                lifecycle._DockerCli().image_id(lifecycle.BASE_IMAGE)


def _plant_owned(tmp_path, monkeypatch) -> None:
    """Record the owned image and one that is already gone (cleanup skips it)."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    lifecycle.OwnedImages(tmp_path).record({}, (_ID, "sha256:" + "d" * 64))


@pytest.mark.parametrize(
    ("rows", "retained"),
    [
        ({"ghcr.io/boldaxolotl/booley-sandbox-base:<none>": _ID}, False),
        ({"<none>:latest": _ID}, False),
        ({_ID: _ID}, False),
        ({}, True),  # a tag still names the image; CRLF line ends
    ],
    ids=["digest-only", "no-repository", "dangling", "tagged"],
)
def test_owned_image_cleanup_reads_the_docker_inventory(
    tmp_path, monkeypatch, docker_cli, rows, retained
) -> None:
    _plant_owned(tmp_path, monkeypatch)
    dangling = "sha256:" + "b" * 64
    docker_cli.images = {dangling: dangling, **rows}
    if retained:
        docker_cli.eol = "\r\n"
        docker_cli.images["booley-sandbox:latest"] = _ID

    result = lifecycle.cleanup_owned_images(tmp_path)

    # Only an untagged image goes: by exact ID, never forced, parents kept.
    assert result == ((f"{_ID}: retained (tag/keeper)",) if retained else ())
    removal = [] if retained else [["image", "rm", "--no-prune", _ID]]
    assert docker_cli.removals() == removal


@pytest.mark.parametrize(
    ("reply", "detail"),
    [(_fails("image is in use"), "image is in use"), (_lost("ls --format"), _NO_FILE)],
)
def test_owned_image_cleanup_reports_a_refused_removal(
    tmp_path, monkeypatch, docker_cli, reply, detail
) -> None:
    _plant_owned(tmp_path, monkeypatch)
    docker_cli.images = {_ID: _ID}

    with _fail(docker_cli, ("image", "rm"), reply):
        (deferred,) = lifecycle.cleanup_owned_images(tmp_path)

    assert deferred == f"{_ID}: deferred (could not remove retained tag {_ID}: {detail})"


_ROW = image_row("booley-sandbox", "latest", _ID)
_OTHER_ROW = image_row("booley-sandbox", "latest", "sha256:" + "b" * 64)
_DANGLING = image_row("<none>", "<none>", "sha256:" + "c" * 64)
_CONFLICT = r"conflicting IDs for booley-sandbox:latest$"
_MALFORMED = r"malformed image inventory row 1:"
_INVENTORY_FAILURES = [
    (("--format",), {"stdout": "not-json\n"}, _MALFORMED),
    (("--format",), {"stdout": "{}\n"}, _MALFORMED),
    (("--format",), {"stdout": image_row("booley-sandbox", "latest", "short")}, _MALFORMED),
    (("--format",), {"stdout": image_row("<none>", "<none>", "short")}, _MALFORMED),
    (("--format",), {"stdout": '{"Repository":"<none>","Tag":"<none>"}\n'}, _MALFORMED),
    (("--format",), {"stdout": _ROW + _OTHER_ROW}, _CONFLICT),
    (("--format",), {"stdout": _DANGLING * 2 + _ROW + _DANGLING + _OTHER_ROW}, _CONFLICT),
    (("--format",), _fails("image inventory denied"), "image inventory denied"),
    (("--format",), _lost("--quiet"), "inventory Docker image references"),
    (("--quiet",), {"stdout": "short\n"}, "cannot inventory"),
    (("--quiet",), {"code": 1}, "cannot inventory"),
    (("--quiet",), _lost(), "cannot inventory"),
]


@pytest.mark.parametrize(("words", "reply", "message"), _INVENTORY_FAILURES)
def test_owned_image_cleanup_refuses_incomplete_docker_inventory(
    tmp_path, monkeypatch, docker_cli, words, reply, message
) -> None:
    _plant_owned(tmp_path, monkeypatch)
    docker_cli.images = {_ID: _ID}

    with (
        _fail(docker_cli, ("image", "ls", *words), reply),
        pytest.raises(lifecycle.ImageLifecycleError, match=message),
    ):
        lifecycle.cleanup_owned_images(tmp_path)

    assert docker_cli.removals() == []


@pytest.mark.parametrize(
    ("digest_only_alias", "failure"),
    [
        (False, None),
        (True, None),
        (False, (("container", "ls"), _fails("denied"), "denied")),
        (False, (("container", "inspect"), _lost("container ls"), _NO_FILE)),
        (False, (("container", "inspect"), _fails("disappeared"), "disappeared")),
    ],
)
def test_host_check_reads_the_container_inventory(docker_cli, digest_only_alias, failure) -> None:
    docker_cli.images[_RELEASE] = _ID
    docker_cli.containers = {"one": "sha256:" + "b" * 64, "two": {"Image": _ID, "Running": False}}
    docker_cli.eol = "\r\n"
    if digest_only_alias:
        docker_cli.images["example.com/mirror:<none>"] = _ID
    if failure:
        words, reply, message = failure
        with (
            _fail(docker_cli, words, reply),
            pytest.raises(lifecycle.ImageLifecycleError, match=re.escape(message)),
        ):
            _host_release_check()
        if "after" in reply:  # the CLI vanished just before the call under test
            assert set(reply["after"].split()) <= set(docker_cli.calls[-1])
        return

    result = _host_release_check()

    assert result.cleanup.retained_required == (_RELEASE,)
    assert result.cleanup.pending == ()


_DIGEST = "ghcr.io/boldaxolotl/booley-sandbox@sha256:" + "A" * 64


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"stdout": f'["{_DIGEST}"]\n'}, (_DIGEST.lower(),)),
        ({"stdout": "null\n"}, ()),
        ({"stdout": "[]\n"}, ()),
        (_fails("No such image: booley-sandbox"), ()),
        ({"stdout": '["not-a-digest"]\n'}, "malformed RepoDigests"),
        ({"stdout": "not-json\n"}, "invalid RepoDigests"),
        ({"stdout": "{}\n"}, "invalid RepoDigests"),
        ({"stdout": '["valid", 42]\n'}, "invalid RepoDigests"),
        (_lost(), "inspect Docker RepoDigests"),
        (_DAEMON, "Docker daemon"),
    ],
)
def test_docker_repo_digests_classify_inspect_output(docker_cli, reply, expected) -> None:
    # Private seam: only a Project graph node with a registry-digest parent reads
    # RepoDigests, and no public entry builds that graph without staging a
    # published release chain.
    adapter = lifecycle._DockerCli()

    with _fail(docker_cli, ("image", "inspect", ".RepoDigests}}"), reply):
        if isinstance(expected, tuple):
            assert adapter.repo_digests("booley-sandbox") == expected
        else:
            with pytest.raises(lifecycle.ImageLifecycleError, match=expected):
                adapter.repo_digests("booley-sandbox")


def test_docker_tag_removal_is_exact_non_forced_and_does_not_prune_parents(docker_cli) -> None:
    docker_cli.images.update({_RELEASE: _ID, "booley-sandbox:latest": _ID})
    # Private seam: a tag goes by name only after an ENSURE that needs a whole labelled chain.
    lifecycle._DockerCli().remove_tag(_RELEASE)
    assert docker_cli.removals() == [["image", "rm", "--no-prune", _RELEASE]]
    assert docker_cli.images == {"booley-sandbox:latest": _ID}


def _planned_kept_recipe(
    tmp_path, monkeypatch, recipe: str
) -> tuple[Path, FakeDocker, lifecycle.LifecyclePlan]:
    """Plan a Project whose kept user recipe builds the overlay, then install the planned graph."""
    root = _project(tmp_path)
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    docker_dir = root / ".booley" / "common" / "docker"
    docker_dir.mkdir(parents=True)
    (docker_dir / "Dockerfile").write_text(recipe, encoding="utf-8")
    (docker_dir / "setup.sh").write_text("echo one\n", encoding="utf-8")
    planned = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    assert planned.nodes[-1].role is lifecycle.ImageRole.PROJECT_OVERLAY
    _install_planned_graph(docker, planned.nodes)
    docker.images[planned.nodes[-1].reference][1][lifecycle.LABEL_WHEEL_SHA256] = "f" * 64
    return root, docker, planned


_KEPT_RECIPE = "# booley:keep\nFROM booley-sandbox\nCOPY setup.sh /setup.sh\n"


def test_project_recipe_fingerprint_includes_arbitrary_context_files(tmp_path, monkeypatch):
    root, docker, _ = _planned_kept_recipe(tmp_path, monkeypatch, _KEPT_RECIPE)
    scope = lifecycle.ProjectImageScope(root)
    assert lifecycle.plan(scope, docker=docker).steps[-1].action is lifecycle.PlanAction.REUSE

    (root / ".booley" / "common" / "docker" / "setup.sh").write_text(
        "echo two\n", encoding="utf-8"
    )

    assert lifecycle.plan(scope, docker=docker).steps[-1].action is lifecycle.PlanAction.BUILD


@pytest.mark.parametrize(
    ("labels", "code"),
    [
        ({LABEL_IMAGE_SCHEMA: None}, "legacy-migration"),
        ({LABEL_IMAGE_SCHEMA: "2"}, "legacy-migration"),
        ({LABEL_IMAGE_INPUT_HASH: "0" * 64}, "inputs-changed"),
        ({LABEL_IMAGE_PARENT_ID: "sha256:" + "e" * 64}, "parent-changed"),
        (_V3_DRIFT | {lifecycle.LABEL_SCHEMA: "legacy"}, "current"),
    ],
    ids=["no-schema-1", "schema-2", "input-hash", "parent-id", "v3-labels-ignored"],
)
def test_plan_reports_why_the_selected_image_is_stale(tmp_path, monkeypatch, labels, code):
    root, docker, planned = _planned_kept_recipe(tmp_path, monkeypatch, _KEPT_RECIPE)
    terminal = docker.images[planned.nodes[-1].reference][1]
    terminal.update({name: value for name, value in labels.items() if value is not None})
    for name, value in labels.items():
        if value is None:
            del terminal[name]

    stale = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)

    assert stale.steps[-1].reason.code == code


def test_installed_release_overlay_rebuilds_revalidates_and_adopts_without_a_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker_builds: SimpleNamespace
) -> None:
    root = _project(tmp_path)
    requirements = root / "requirements.txt"
    requirements.write_text("cocotb\n", encoding="utf-8")
    (root / ".booley/config/booley.toml").write_text(
        '[sandbox]\npip_requirements = ["requirements.txt"]\n', encoding="utf-8"
    )
    docker, pulls = _wire_distribution_pull(tmp_path, monkeypatch, docker=docker_builds.docker)
    docker_builds.install_build_stubs()
    (lifecycle.docker_data_dir() / "Dockerfile.project-overlay").write_bytes(
        b"FROM booley-project-parent\n"
    )
    policy = lifecycle.ArtifactPolicy.VERIFIED_RELEASE_THEN_LOCAL
    scope = lifecycle.ProjectImageScope(root)
    release = remote_tag(lifecycle.BASE_IMAGE, "0.2.6")

    prepared = build_execution.prepare_convergence(
        lifecycle.plan(scope, docker=docker, artifact_policy=policy)
    )
    (spec,) = docker_builds.specs
    assert pulls == [("0.2.6", lifecycle.BASE_IMAGE)]
    assert [src for _name, src in spec.build_contexts] == ["docker-image://" + release]
    assert prepared.candidates[-1].wheel_sha256 == prepared.candidates[0].wheel_sha256
    requirements.write_text("cocotb==2.0.0\n", encoding="utf-8")
    with pytest.raises(lifecycle.ImageLifecycleError, match="image inputs changed"):
        lifecycle.commit(prepared, docker=docker)
    assert docker.image_id(prepared.plan.selected_reference) is None

    requirements.write_text("cocotb\n", encoding="utf-8")
    prepared = build_execution.prepare_convergence(
        lifecycle.plan(scope, docker=docker, artifact_policy=policy)
    )
    docker.images[release] = ("sha256:" + "9" * 64, {})  # the pulled release is retagged
    with pytest.raises(lifecycle.ImageLifecycleError, match=f"{release} now names another image"):
        lifecycle.commit(prepared, docker=docker)
    assert docker.image_id(prepared.plan.selected_reference) is None

    docker.images.pop(release)
    prepared = build_execution.prepare_convergence(
        lifecycle.plan(scope, docker=docker, artifact_policy=policy)
    )
    committed = lifecycle.commit(prepared, docker=docker)
    before = list(docker.mutations)
    checked = _check_project(root, docker, artifact_policy=policy)

    assert checked.status is lifecycle.Status.CURRENT
    assert checked.selected_id == committed.selected_id
    assert docker.mutations == before
    assert not [ref for ref in docker.images if ref.startswith("booley-lifecycle-")]


def test_abort_after_adoption_is_idempotent(tmp_path, monkeypatch):
    root = _project(tmp_path)
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    prepared = lifecycle.prepare(
        lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker),
        docker=docker,
        builder=TransactionBuilder(docker),
    )
    committed = lifecycle.commit(prepared, docker=docker)
    assert docker.image_id(committed.selected_reference) == committed.selected_id
    assert committed.changed_images
    before = list(docker.mutations)
    lifecycle.abort(prepared, docker=docker)
    lifecycle.abort(prepared, docker=docker)
    assert docker.mutations == before


@pytest.mark.parametrize("shape", ["release-generated", "hand-written", "symlinked-context"])
def test_real_project_overlay_build_labels_inherit_prepared_release_wheel(
    tmp_path, monkeypatch, shape
):
    # Private seam: the build adapter's role build runs only inside a real `docker build`.
    parent_id = "sha256:" + "a" * 64
    node = _incremental_node(tmp_path, lifecycle.ImageRole.PROJECT_OVERLAY, source=_WHEEL_SOURCE)
    docker = FakeDocker(
        {
            "release": (
                parent_id,
                {
                    lifecycle.LABEL_WHEEL_SOURCE_FINGERPRINT: node.wheel_source_fingerprint,
                    lifecycle.LABEL_WHEEL_SHA256: "f" * 64,
                },
            )
        }
    )
    context = tmp_path / "context"
    context.mkdir()
    node = replace(node, context=context)
    generated: dict[str, bytes] = {}
    if shape == "hand-written":
        node = replace(node, recipe=context / "Dockerfile", manual_parent="booley-sandbox")
        node.recipe.write_bytes(b"FROM booley-sandbox\n")
    else:
        node.recipe.write_bytes(b"FROM booley-project-parent\n")
        generated = {"Dockerfile": b"FROM x\n", "requirements.txt": b"cocotb==2.0.0\n"}
        node = replace(node, generated_files=tuple((k, v.decode()) for k, v in generated.items()))
    if shape == "symlinked-context":
        symlink_or_skip(context / "linked", node.recipe)
    adapter = build_execution._IncrementalBuildAdapter(tmp_path, docker, verbose=False)
    captured = []
    monkeypatch.setattr(adapter, "_role_build_inputs", lambda *_args: (context, (), ()))
    monkeypatch.setattr(  # boundary: the Docker image build
        build_execution,
        "_docker_build_image",
        lambda spec, *, verbose, reporter=None: captured.append(spec) or 0,
    )
    if shape == "symlinked-context":
        with pytest.raises(lifecycle.ImageLifecycleError, match=r"build inputs rejected.*linked"):
            adapter._build_role(node, tmp_path / "iid", "release", parent_id)
        assert captured == []
        return
    adapter._build_role(node, tmp_path / "iid", "release", parent_id)
    assert adapter._wheel_sha256 is None
    assert dict(captured[0].labels)[lifecycle.LABEL_WHEEL_SHA256] == "f" * 64
    digests = collect_context_digests(context, overrides=generated)
    _assert_schema_one_labels(
        captured[0].labels,
        LayerInputs(
            ImageLayer.PROJECT_OVERLAY,
            SandboxFlavor.STANDARD,
            file_sha256(node.recipe),
            context_file_digests=digests,
            parent_id=parent_id,
            requirements_sha256=digests.get("requirements.txt"),
        ),
    )
    docker.images["release"][1][lifecycle.LABEL_WHEEL_SOURCE_FINGERPRINT] = "substituted"
    with pytest.raises(lifecycle.ImageLifecycleError, match="matching wheel identity"):
        adapter._build_role(node, tmp_path / "iid", "release", parent_id)


@pytest.mark.parametrize("shape", ["other", "candidate"])
def test_unrecorded_candidate_tags_are_not_recorded_or_discarded(tmp_path, monkeypatch, shape):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    root, docker = _project(tmp_path), FakeDocker({})
    _wire(monkeypatch, docker)
    planned = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    image = "sha256:" + "a" * 64
    live = f"booley-lifecycle-{'a' * 32}-{shape}:candidate"
    recorded = "booley-lifecycle-recorded:candidate"
    docker.images.update({live: (image, {}), recorded: (image, {})})
    lifecycle.OwnedImages(root).record({recorded: image})

    lifecycle.prepare(planned, docker=docker, builder=TransactionBuilder(docker))

    assert docker.image_id(live) == image
    assert docker.image_id(recorded) is None
    assert ("remove_tag", live) not in docker.mutations


# The published Sandbox Images are wheel overlays on a registry substrate.
# These labels mirror .github/workflows/docker-publish.yml rather than any
# lifecycle node model, so a model drift fails here instead of in release CI.
_PUBLISHED_CONTRACTS = lifecycle.ImageBuildContracts("a" * 64, "b" * 64)
_PUBLISHED_WHEEL_SOURCE = "5" * 64
# Only the published RISC-V image sets this marker (Dockerfile.riscv).
RISCV_ENVIRONMENT = {ENV_SANDBOX_FLAVOR: "riscv"}


def _published_release_labels(*, version: str = "0.2.6") -> dict[str, str]:
    """A published image carries schema-1 provenance (a registry parent) and no v3 labels."""
    return {
        LABEL_IMAGE_SCHEMA: "1",
        LABEL_IMAGE_INPUT_HASH: "0" * 64,
        LABEL_IMAGE_PARENT_ID: "ghcr.io/boldaxolotl/booley-sandbox-base@sha256:" + "7" * 64,
        lifecycle.LABEL_VERSION: version,
        lifecycle.LABEL_WHEEL_SOURCE_FINGERPRINT: _PUBLISHED_WHEEL_SOURCE,
        lifecycle.LABEL_WHEEL_SHA256: "6" * 64,
        lifecycle.LABEL_RUNTIME_BASE_CONTRACT: _PUBLISHED_CONTRACTS.runtime_base,
        lifecycle.LABEL_STANDARD_SUBSTRATE_CONTRACT: _PUBLISHED_CONTRACTS.standard_substrate,
    }


def _wire_official_release(monkeypatch: pytest.MonkeyPatch, docker: FakeDocker) -> None:
    _wire(monkeypatch, docker)
    pin_image_inputs(monkeypatch, wheel=_PUBLISHED_WHEEL_SOURCE, contracts=_PUBLISHED_CONTRACTS)


@pytest.mark.parametrize(
    ("wheel_source", "status"),
    [(_PUBLISHED_WHEEL_SOURCE, lifecycle.Status.CURRENT), ("0" * 64, lifecycle.Status.STALE)],
    ids=["current", "stale"],
)
def test_official_host_check_accepts_only_a_release_for_the_current_wheel_sources(
    monkeypatch, wheel_source, status: lifecycle.Status
) -> None:
    labels = _published_release_labels()
    labels[lifecycle.LABEL_WHEEL_SOURCE_FINGERPRINT] = wheel_source
    docker = FakeDocker({lifecycle.BASE_IMAGE: ("sha256:" + "8" * 64, labels)})
    _wire_official_release(monkeypatch, docker)

    release = lifecycle.ArtifactPolicy.VERIFIED_RELEASE_ONLY

    result = _reconcile_host(docker, lifecycle.Intent.CHECK, release)

    assert result.status is status
    if status is lifecycle.Status.CURRENT:
        assert result.payload_fingerprint == _PUBLISHED_WHEEL_SOURCE
        ensured = _reconcile_host(docker, lifecycle.Intent.ENSURE, release)
        assert ensured.status is lifecycle.Status.CURRENT
        assert not docker.mutations


@pytest.mark.parametrize("version", ["0.2.5", None], ids=["other-version", "no-version"])
def test_official_host_check_rejects_a_release_image_of_another_version(
    monkeypatch, version: str | None
) -> None:
    labels = _published_release_labels()
    if version is None:
        del labels[lifecycle.LABEL_VERSION]
    else:
        labels[lifecycle.LABEL_VERSION] = version
    docker = FakeDocker({lifecycle.BASE_IMAGE: ("sha256:" + "8" * 64, labels)})
    _wire_official_release(monkeypatch, docker)

    result = _reconcile_host(
        docker, lifecycle.Intent.CHECK, lifecycle.ArtifactPolicy.VERIFIED_RELEASE_ONLY
    )

    assert result.status is lifecycle.Status.STALE


def _stale_release_labels() -> dict[str, str]:
    labels = _published_release_labels()
    labels[lifecycle.LABEL_WHEEL_SOURCE_FINGERPRINT] = "0" * 64
    return labels


def _backup_tags(docker: FakeDocker) -> list[tuple[object, ...]]:
    return [m for m in docker.mutations if str(m[-1]).startswith("booley-lifecycle-backup-")]


@pytest.mark.parametrize("prior", ["missing", "stale", "refresh"])
def test_official_host_bootstrap_pulls_and_verifies_the_published_release_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prior: str
) -> None:
    """Regression: bootstrap pulled the release, then rejected its overlay labels."""
    docker, pulls = _wire_distribution_pull(tmp_path, monkeypatch)
    if prior != "missing":
        labels = _stale_release_labels() if prior == "stale" else _published_release_labels()
        docker.images[lifecycle.BASE_IMAGE] = ("sha256:" + "c" * 64, labels)
    intent = lifecycle.Intent.REFRESH if prior == "refresh" else lifecycle.Intent.ENSURE

    result = harness_lifecycle.reconcile(intent)

    assert pulls == [("0.2.6", lifecycle.BASE_IMAGE)]
    assert result.status is lifecycle.Status.CHANGED
    assert docker.image_id(lifecycle.BASE_IMAGE) == "sha256:" + "a" * 64
    assert docker.image_id(remote_tag(lifecycle.BASE_IMAGE, "0.2.6")) is None
    assert result.payload_fingerprint == _PUBLISHED_WHEEL_SOURCE
    assert not _backup_tags(docker)


@pytest.mark.parametrize("outcome", ["fails", "unverifiable"])
@pytest.mark.parametrize("prior", ["stale", "missing"])
def test_official_host_bootstrap_keeps_the_previous_image_when_the_pull_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prior: str, outcome: str
) -> None:
    docker, _pulls = _wire_distribution_pull(tmp_path, monkeypatch, outcome=outcome)
    previous = "sha256:" + "c" * 64 if prior == "stale" else None
    if previous:
        docker.images[lifecycle.BASE_IMAGE] = (previous, _stale_release_labels())

    with pytest.raises(lifecycle.ImageLifecycleError, match=lifecycle.BASE_IMAGE):
        harness_lifecycle.reconcile(lifecycle.Intent.ENSURE)

    assert docker.image_id(lifecycle.BASE_IMAGE) == previous
    assert not [m for m in docker.mutations if m[0] == "tag"]
    assert docker.image_id(remote_tag(lifecycle.BASE_IMAGE, "0.2.6")) is None


@pytest.mark.parametrize("held_by", ["project-tag", "published-name"])
@pytest.mark.parametrize("configured", [lifecycle.BASE_IMAGE, "booley-sandbox-riscv"])
@pytest.mark.parametrize("found", [lifecycle.BASE_IMAGE, "booley-sandbox-riscv"])
def test_official_project_check_accepts_only_the_configured_release_flavor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, found: str, configured: str, held_by: str
) -> None:
    root = _project(tmp_path, configured)
    source = (
        lifecycle.project_image.project_image_name(root) if held_by == "project-tag" else found
    )
    image_id = "sha256:" + "8" * 64
    docker = FakeDocker({source: (image_id, _published_release_labels())})
    if found == "booley-sandbox-riscv":
        docker.environments[image_id] = RISCV_ENVIRONMENT
    _wire_official_release(monkeypatch, docker)
    policy = lifecycle.ArtifactPolicy.VERIFIED_RELEASE_ONLY

    check = _check_project(root, docker, artifact_policy=policy)
    ensured = lifecycle.plan(
        lifecycle.ProjectImageScope(root), docker=docker, artifact_policy=policy
    )

    matches = found == configured
    assert check.status is (lifecycle.Status.CURRENT if matches else lifecycle.Status.STALE)
    assert [step.action for step in ensured.steps] == [
        lifecycle.PlanAction.REUSE if matches else lifecycle.PlanAction.PULL
    ]


def test_official_overlay_on_the_other_flavor_reacquires_the_configured_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _requirements_project(tmp_path)
    docker = FakeDocker({})
    _wire_official_release(monkeypatch, docker)
    policy = lifecycle.ArtifactPolicy.VERIFIED_RELEASE_THEN_LOCAL
    scope = lifecycle.ProjectImageScope(root)
    parent, overlay = lifecycle.plan(scope, docker=docker, artifact_policy=policy).nodes
    # The release parent still holds the standard image; the overlay was built on it
    # with the RISC-V selection label.
    docker.images[parent.reference] = ("sha256:" + "8" * 64, _published_release_labels())
    built = TransactionBuilder(docker).prepare(
        overlay, parent_reference=parent.reference, iidfile=tmp_path / "iid"
    )
    docker.images[overlay.reference] = docker.images[built]

    check = _check_project(root, docker, artifact_policy=policy)
    planned = lifecycle.plan(scope, docker=docker, artifact_policy=policy)

    assert check.status is lifecycle.Status.STALE
    assert [(step.action, step.reason.message) for step in planned.steps] == [
        (
            lifecycle.PlanAction.PULL,
            "configured Sandbox Image is booley-sandbox-riscv but the image is booley-sandbox",
        ),
        (lifecycle.PlanAction.BUILD, "a selected ancestor must be replaced"),
    ]


def test_plan_never_selects_or_builds_layout_image(tmp_path, monkeypatch):

    root = _project(tmp_path)
    external = tmp_path / "external-booley"
    external.mkdir()
    monkeypatch.setenv("BOOLEY_DIR", str(external))
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    base_plan = lifecycle.plan(lifecycle.HostImageScope(), docker=docker)
    _install_planned_graph(docker, base_plan.nodes)
    layout_id = "sha256:" + "d" * 64
    layout_tag = "booley-project-layout-legacy:latest"
    docker.images[layout_tag] = (
        layout_id,
        {
            lifecycle.LABEL_SCHEMA: lifecycle.PROVENANCE_SCHEMA,
            lifecycle.LABEL_ARTIFACT_ROLE: "project-data-layout",
        },
    )
    docker.images[layout_id] = docker.images[layout_tag]

    planned = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    assert all(node.role.value != "project-data-layout" for node in planned.nodes)
    assert planned.nodes[-1].role is lifecycle.ImageRole.WHEEL_OVERLAY

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    (root / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    for ref in (layout_tag, layout_id):
        (root / ".booley" / "config" / "booley.toml").write_text(
            f'[sandbox]\nimage = "{ref}"\n', encoding="utf-8"
        )
        with pytest.raises(lifecycle.ImageLifecycleError, match="retired or unsupported"):
            lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)

    for name, labels in (
        ("custom-plain:latest", {}),
        ("custom-derived:latest", {lifecycle.LABEL_ARTIFACT_ROLE: "wheel-overlay"}),
    ):
        docker.images[name] = ("sha256:" + "c" * 64, labels)
        (root / ".booley" / "config" / "booley.toml").write_text(
            f'[sandbox]\nimage = "{name}"\n', encoding="utf-8"
        )
        custom = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
        assert custom.nodes[-1].role is lifecycle.ImageRole.EXTERNAL
        assert custom.selected_reference == name


# Private seam: the stamp recovery below reaches `init` and `bootstrap` only through a whole
# Project and host install, so each consumer's step function is called directly.
@pytest.fixture
def runtime_image_stamp_environment(tmp_path, monkeypatch):
    import sys
    from types import ModuleType

    docker, _pulls = _wire_distribution_pull(tmp_path, monkeypatch, stamped=False)
    set_importable(monkeypatch, ensurepip=True)
    monkeypatch.delenv("BOOLEY_SOURCE_CHECKOUT", raising=False)
    stamp = ModuleType("booley._build_commit")
    stamp.PAYLOAD_FINGERPRINT = "a" * 64
    stamp.WHEEL_SOURCE_FINGERPRINT = "b" * 64
    stamp.RUNTIME_BASE_CONTRACT = "c" * 64
    stamp.STANDARD_SUBSTRATE_CONTRACT = "d" * 64
    stamp.OFFICIAL_RELEASE = False
    monkeypatch.setitem(sys.modules, "booley._build_commit", stamp)
    from booley.runtime.images import image_build_contracts

    stamp_file = tmp_path / "_build_commit.py"
    stamp_file.write_text(
        f'RUNTIME_BASE_CONTRACT = "{stamp.RUNTIME_BASE_CONTRACT}"\n'
        f'STANDARD_SUBSTRATE_CONTRACT = "{stamp.STANDARD_SUBSTRATE_CONTRACT}"\n'
    )
    monkeypatch.setattr(image_build_contracts, "_embedded_stamp_path", lambda: stamp_file)
    monkeypatch.setattr(build_execution, "required_capacity_gib", lambda _plan: None)
    plan = SimpleNamespace(
        project_root=tmp_path,
        steps=(
            SimpleNamespace(
                role=lifecycle.ImageRole.WHEEL_OVERLAY,
                action=lifecycle.PlanAction.BUILD,
                reason=SimpleNamespace(code="missing"),
            ),
        ),
        nodes=(
            SimpleNamespace(
                role=lifecycle.ImageRole.WHEEL_OVERLAY,
                acquisition_policy=lifecycle.ArtifactPolicy.LOCAL_ONLY,
            ),
        ),
    )
    monkeypatch.setattr(build_execution, "plan_project", lambda *_args: plan)
    monkeypatch.setattr(
        build_execution,
        "_transaction_build_adapter",
        lambda *_a, **_kw: pytest.fail("must fail before building"),
    )
    return docker, plan


@pytest.mark.parametrize("consumer", ["host", "prepare", "init", "refresh", "bootstrap"])
def test_runtime_image_stamp_recovery_reaches_consumers(
    tmp_path, monkeypatch, capsys, consumer, runtime_image_stamp_environment
):
    # Private seam: `init` and `bootstrap` need a whole Project and host install, so call their steps.
    from booley.harness import bootstrap, bootstrap_cli, init_cmd
    from booley.harness import session_refresh as harness_refresh

    docker, plan = runtime_image_stamp_environment
    if consumer == "init":
        monkeypatch.setattr(
            harness_lifecycle,
            "reconcile_planned",
            lambda *_a, **_kw: build_execution.prepare_convergence(plan),
        )
        ctx = init_cmd.InitContext(project_root=tmp_path)
        assert init_cmd._step_image_lifecycle(ctx) is None
        message = ctx.results[-1].detail
    elif consumer == "bootstrap":
        monkeypatch.setattr(bootstrap, "reconcile_images", harness_lifecycle.reconcile)
        result, finding = bootstrap._reconcile_base_image(lifecycle.Intent.ENSURE, verbose=False)
        assert result is None
        assert finding.state is bootstrap.BootstrapState.ERROR
        monkeypatch.setattr(
            bootstrap_cli,
            "inspect_bootstrap",
            lambda *_a, **_kw: bootstrap.BootstrapResult(lifecycle.Intent.ENSURE, (finding,)),
        )
        assert (
            bootstrap_cli.run_bootstrap(
                SimpleNamespace(force=False, check_only=True, verbose=True)
            )
            == 2
        )
        message = capsys.readouterr().out
    else:
        with pytest.raises(lifecycle.ImageLifecycleError) as caught:
            if consumer == "host":
                harness_lifecycle.reconcile(lifecycle.Intent.ENSURE)
            elif consumer == "refresh":
                monkeypatch.setattr(
                    harness_lifecycle,
                    "reconcile_planned",
                    lambda *_a, **_kw: build_execution.prepare_convergence(plan),
                )
                monkeypatch.setattr(  # boundary: the requirements report queries Docker
                    init_cmd, "report_project_requirements", lambda *_a, **_k: None
                )
                harness_refresh._RuntimeImages().converge(tmp_path, verbose=False)
            else:
                build_execution.prepare_convergence(plan)
        message = str(caught.value)
    assert "--source-checkout" in message
    assert "BOOLEY_SOURCE_CHECKOUT" in message
    assert not hasattr(build_execution, "extracted_development_context")
    assert docker.mutations == []


def test_verified_source_context_preserves_builder_errors_and_cleanup(monkeypatch):
    # Private seam: a distribution `prepare` is the only public caller of this context.
    from booley.runtime.version_attribution import VersionAttribution, VersionOrigin

    monkeypatch.delenv("BOOLEY_SOURCE_CHECKOUT", raising=False)
    monkeypatch.setattr(
        booley,
        "version_attribution",
        VersionAttribution(
            version="0.2.6", origin=VersionOrigin.DISTRIBUTION, distribution_name="booley-rtl"
        ),
    )
    closed = []

    @contextmanager
    def context(_checkout):
        try:
            yield Path("verified-source")
        finally:
            closed.append(True)

    monkeypatch.setattr(build_execution, "verified_source_checkout_context", context)
    with (
        pytest.raises(ValueError, match="builder failure"),
        build_execution._verified_source_context(
            True, source_checkout=Path("candidate-checkout")
        ) as root,
    ):
        assert root == Path("verified-source")
        raise ValueError("builder failure")
    assert closed == [True]


@pytest.mark.parametrize("consumer", ["alias", "container", "child", "docker-conflict"])
def test_owned_gc_defers_every_live_consumer(tmp_path, monkeypatch, consumer):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    image = "sha256:" + "a" * 64
    child = "sha256:" + "b" * 64
    docker = FakeDocker({image: (image, {})})
    if consumer == "alias":
        docker.images["foreign"] = (image, {})
    if consumer == "container":
        docker.used_image_ids = frozenset({image})
    if consumer == "child":
        docker.images[child] = (child, {lifecycle.LABEL_PARENT_ARTIFACT: image})
    if consumer == "docker-conflict":

        def conflict(_identity):
            raise lifecycle.ImageLifecycleError("image is being used by a running container")

        monkeypatch.setattr(docker, "remove_tag", conflict)
    lifecycle.OwnedImages(tmp_path).record({}, (image,))
    assert lifecycle.cleanup_owned_images(tmp_path, docker=docker)
    assert ("remove_tag", image) not in docker.mutations
    assert lifecycle.OwnedImages(tmp_path).ids == [image]


@pytest.mark.parametrize("unrelated", [0, 40])
def test_owned_gc_docker_calls_do_not_scale_with_unrelated_inventory(
    tmp_path, monkeypatch, unrelated
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    owned, tagged = "sha256:" + "a" * 64, "sha256:" + "b" * 64
    foreign = [f"sha256:{index:064x}" for index in range(unrelated)]
    docker = FakeDocker({owned: (owned, {}), "user:alias": (tagged, {})})
    docker.images.update({f"other-{image[-8:]}:latest": (image, {}) for image in foreign})
    docker.used_image_ids = frozenset(foreign)
    calls = []
    for name in ("image_id", "inspect", "repo_digests", "container_image_ids"):
        monkeypatch.setattr(docker, name, lambda *_args, name=name: calls.append(name) or ())
    for name in ("image_ids", "image_references", "remove_tag"):
        method = getattr(docker, name)
        monkeypatch.setattr(
            docker,
            name,
            lambda *args, name=name, method=method: calls.append(name) or method(*args),
        )
    assert lifecycle.cleanup_owned_images(tmp_path / "unrecorded", docker=docker) == ()
    assert calls == []
    lifecycle.OwnedImages(tmp_path).record({}, (owned, tagged))
    retained = lifecycle.cleanup_owned_images(tmp_path, docker=docker)
    assert retained == (f"{tagged}: retained (tag/keeper)",)
    assert calls == ["image_ids", "image_references", "remove_tag"]


def test_owned_gc_retries_record_in_fresh_process(tmp_path, monkeypatch):
    import os
    import sys

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    image, second = "sha256:" + "a" * 64, "sha256:" + "b" * 64
    lifecycle.OwnedImages(tmp_path).record({}, (image,))
    lifecycle.OwnedImages(tmp_path).record({}, (second,))  # a later refresh adds, never replaces
    code = """
from pathlib import Path
from booley.runtime.images import image_lifecycle as lifecycle
class Docker:  # DockerPort stand-in for owned-image cleanup: inventories and exact-ID removal
    def image_ids(self): return frozenset({IMAGE, SECOND})
    def image_references(self): return ()
    def remove_tag(self, image): print("deleted", image)
assert lifecycle.cleanup_owned_images(Path(PROJECT), docker=Docker()) == ()
"""
    code = f"IMAGE={image!r}\nSECOND={second!r}\nPROJECT={str(tmp_path)!r}\n" + code
    result = run_bounded_child(
        [sys.executable, "-c", code],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[2] / "src")},
    )
    assert result.returncode == 0, result.stderr
    assert "deleted " + image in result.stdout and "deleted " + second in result.stdout
    assert list(lifecycle.OwnedImages(tmp_path).store.root.glob("*.json")) == []


def test_cached_build_bytes_are_not_new_transaction_ownership(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    root, docker = _project(tmp_path), FakeDocker({})
    _wire(monkeypatch, docker)
    planned = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    cached = f"sha256:{20:064x}"  # the id the first build below writes: its bytes already exist
    docker.images["preexisting"] = (cached, {})

    prepared = lifecycle.prepare(planned, docker=docker, builder=TransactionBuilder(docker))
    owned = lifecycle.OwnedImages(root)
    assert prepared.candidates[1].image_id == cached
    assert owned.ids == [prepared.candidates[2].image_id]
    lifecycle.abort(prepared, docker=docker)

    assert ("remove_tag", cached) not in docker.mutations
    assert docker.image_id("preexisting") == cached


@pytest.mark.parametrize("reassigned", [False, True])
def test_recorded_orphan_cleanup_checks_identity_and_preserves_foreign_alias(
    tmp_path, monkeypatch, reassigned
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    root, docker = _project(tmp_path), FakeDocker({})
    _wire(monkeypatch, docker)
    planned = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    image, foreign = "sha256:" + "a" * 64, "sha256:" + "b" * 64
    ours, candidate = (
        "booley-lifecycle-first-substrate:parent",
        "booley-lifecycle-recorded:candidate",
    )
    docker.images.update(
        {
            ours: (image, {}),
            candidate: (foreign if reassigned else image, {}),
            "foreign": (image, {}),
        }
    )
    lifecycle.OwnedImages(root).record({ours: image, candidate: image, "foreign": image})
    builder = TransactionBuilder(docker)

    if reassigned:
        # One recorded tag now names another image: refuse all cleanup before any removal.
        with pytest.raises(lifecycle.ImageLifecycleError, match="changed before cleanup"):
            lifecycle.prepare(planned, docker=docker, builder=builder)
        assert docker.mutations == []
        return
    lifecycle.prepare(planned, docker=docker, builder=builder)
    assert docker.image_id(candidate) is None and docker.image_id(ours) is None
    assert docker.image_id("foreign") == image
    assert [m for m in docker.mutations if m[0] == "remove_tag"] == [
        ("remove_tag", ours),
        ("remove_tag", candidate),
    ]


@pytest.mark.parametrize("identity", ["sha256:short", "../escape"])
def test_acquisition_proof_rejects_invalid_identity_before_persistence(
    tmp_path, monkeypatch, identity
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    with pytest.raises(lifecycle.ImageLifecycleError):
        lifecycle.OwnedImages(tmp_path).record({}, (identity,))
    assert not lifecycle.OwnedImages(tmp_path).store.root.exists()


@pytest.mark.parametrize(
    "field,value",
    [
        ("version", 2),
        ("project_root", "relative"),
        ("owned_ids", [123]),
        ("candidate_refs", {"candidate": 123}),
        ("owned_ids", ["sha256:short"]),
        ("candidate_refs", []),
    ],
)
def test_corrupt_ownership_record_cannot_authorize_deletion(tmp_path, monkeypatch, field, value):
    import json

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    image = "sha256:" + "a" * 64
    lifecycle.OwnedImages(tmp_path).record({}, (image,))
    store = lifecycle.OwnedImages(tmp_path).store
    name = lifecycle.OwnedImages(tmp_path).name
    record = store.read_json(name)
    record[field] = value
    store.atomic_write_text(name, json.dumps(record))
    docker = FakeDocker({image: (image, {})})
    with pytest.raises(lifecycle.ImageLifecycleError):
        lifecycle.cleanup_owned_images(tmp_path, docker=docker)
    assert docker.mutations == []
    assert (store.root / name).exists()


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        pytest.param(
            "rejected-provenance", lifecycle.ImageLifecycleError, id="rejected-provenance"
        ),
        pytest.param("raised-after-export", KeyboardInterrupt, id="raised-after-export"),
    ],
)
def test_failed_staging_releases_the_staged_image_by_id(tmp_path, monkeypatch, failure, error):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    root = _project(tmp_path)
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    planned = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    before = dict(docker.images)

    class FailingBuilder(TransactionBuilder):
        def prepare(self, node, *, parent_reference, iidfile):
            built = super().prepare(node, parent_reference=parent_reference, iidfile=iidfile)
            if len(self.built) == 2 and failure == "raised-after-export":
                raise KeyboardInterrupt
            if len(self.built) == 2:
                self.docker.images[built][1][LABEL_IMAGE_INPUT_HASH] = "0" * 64
            return built

    with pytest.raises(error):
        lifecycle.prepare(planned, docker=docker, builder=FailingBuilder(docker))
    assert docker.images == before
    assert list(lifecycle.OwnedImages(tmp_path).store.root.glob("*.json")) == []


def test_reuse_of_a_compatible_source_pins_its_image_id_without_a_tag(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    root = _project(tmp_path)
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    first = lifecycle.prepare(
        lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker),
        docker=docker,
        builder=TransactionBuilder(docker),
    )
    lifecycle.commit(first, docker=docker)
    planned = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    last = planned.steps[-1]
    docker.images["alias-source"] = docker.images[last.reference]
    steps = (*planned.steps[:-1], replace(last, source_reference="alias-source"))
    mutations = len(docker.mutations)
    reused = lifecycle.prepare(
        replace(planned, steps=steps), docker=docker, builder=TransactionBuilder(docker)
    )

    assert reused.candidates[-1].source_reference == "alias-source"
    assert docker.mutations[mutations:] == []
    assert lifecycle.OwnedImages(root).refs == {}


def _empty_ownership_record(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    owned = lifecycle.OwnedImages(tmp_path)
    owned.store.ensure_directory()
    record = {"version": 1, "owned_ids": [], "candidate_refs": {}}
    owned.store.atomic_write_text(owned.name, json.dumps(record))
    return lifecycle.OwnedImages(tmp_path), owned.store.root / owned.name


@pytest.mark.parametrize(("holds", "lasting"), [(1, False), (99, True)])
def test_empty_ownership_removal_retries_a_sharing_error(tmp_path, monkeypatch, holds, lasting):
    from tests.sharing_error_support import hold_unlinks

    owned, record = _empty_ownership_record(tmp_path, monkeypatch)
    attempts = hold_unlinks(monkeypatch, {record: holds})
    if lasting:
        with pytest.raises(PermissionError):
            owned.record({})
        assert attempts[record] > 1
    else:
        owned.record({})
        assert attempts[record] == 2
        assert not record.exists()


def _candidate_checkout_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker_builds: SimpleNamespace
) -> tuple[Path, Path, str]:
    """Create a clean candidate Git checkout and install its runtime-image stamp."""
    import shutil

    from booley.runtime.images.build_stamp import BuildProfile, stamp_path, write_build_stamp
    from booley.runtime.images.packaged_docs import SHIPPED_DOCS
    from tests.installed_wheel_support import install_package

    checkout, _checkout_docker = _source_recipe_tree(tmp_path, "candidate-src")
    (checkout / "pyproject.toml").write_bytes(b"[tool.booley]\nsource_checkout = true\n")
    (checkout / "VERSION").write_bytes(b"0.2.6\n")
    (checkout / "CHANGELOG.md").write_bytes(b"# Changelog\n")
    (checkout / "src" / "booley" / "__init__.py").write_bytes(b'__version__ = "0.2.6"\n')
    (checkout / "src" / "booley" / "data" / "docker" / "stable-base-inputs.txt").write_bytes(
        b"VERSION\n"
    )
    (checkout / "crates" / "bwave" / "Cargo.toml").write_bytes(b"[package]\nname='bwave'\n")
    (checkout / "crates" / "bwave" / "Cargo.lock").write_bytes(b"# lock\n")
    for rel in ("src/lib.rs", "schema/query.json", "docs/README.md"):
        p = checkout / "crates" / "bwave" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(f"{rel}\n".encode())
    (checkout / ".gitignore").write_bytes(
        b"src/booley/_build_commit.py\nsrc/booley/data/docs/\nsrc/booley/data/refs/CHANGELOG.md\n"
    )
    for doc in SHIPPED_DOCS:
        path = checkout / doc
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"# {path.name}\n".encode())
    for args in (
        ("init", checkout.name),
        ("-C", str(checkout), "config", "core.autocrlf", "false"),
        ("-C", str(checkout), "config", "user.email", "t@example.com"),
        ("-C", str(checkout), "config", "user.name", "T"),
        ("-C", str(checkout), "add", "."),
        ("-C", str(checkout), "commit", "-m", "candidate"),
    ):
        base = checkout.parent if args[0] == "init" else checkout
        cmd = ["git", *args] if args[0] == "-C" else ["git", "-C", str(base), *args]
        run_bounded_child(cmd, check=True)
    commit = write_build_stamp(checkout, profile=BuildProfile.RUNTIME_IMAGE)
    installed = tmp_path / "installed" / "booley"
    installed.mkdir(parents=True)
    shutil.copyfile(stamp_path(checkout), installed / "_build_commit.py")
    stamp_path(checkout).unlink()
    _wire_distribution_pull(tmp_path, monkeypatch, stamped=False, docker=docker_builds.docker)
    docker_builds.install_build_stubs()
    original_path = os.environ.get("PATH", "")
    docker_bin = tmp_path / "docker-bin"
    install_fake_docker(docker_bin, monkeypatch, {}, images={})
    monkeypatch.setenv("PATH", f"{docker_bin}{os.pathsep}{original_path}")
    install_package(monkeypatch, installed)
    monkeypatch.delenv("BOOLEY_SOURCE_CHECKOUT", raising=False)
    return checkout, installed, commit


def test_candidate_wheel_uses_verified_source_checkout_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker_builds: SimpleNamespace
) -> None:
    checkout, _installed, commit = _candidate_checkout_env(tmp_path, monkeypatch, docker_builds)
    host_plan = lifecycle.plan(
        lifecycle.HostImageScope(),
        docker=docker_builds.docker,
        artifact_policy=lifecycle.ArtifactPolicy.LOCAL_ONLY,
    )
    _install_planned_graph(docker_builds.docker, host_plan.nodes[:1])

    with pytest.raises(lifecycle.ImageLifecycleError, match="--source-checkout"):
        harness_lifecycle.reconcile(lifecycle.Intent.ENSURE)
    assert docker_builds.specs == []

    monkeypatch.setenv("BOOLEY_SOURCE_CHECKOUT", "")
    with pytest.raises(lifecycle.ImageLifecycleError, match="--source-checkout"):
        harness_lifecycle.reconcile(lifecycle.Intent.ENSURE)
    assert docker_builds.specs == []

    monkeypatch.setenv("BOOLEY_SOURCE_CHECKOUT", str(checkout))
    result = harness_lifecycle.reconcile(lifecycle.Intent.ENSURE)
    assert result.status is lifecycle.Status.CHANGED
    assert lifecycle.BASE_IMAGE in docker_builds.docker.images
    wheel_spec = docker_builds.specs[-1]
    assert f"BOOLEY_SOURCE_REVISION={commit}" in wheel_spec.build_args
    updated_args = [
        arg for arg in wheel_spec.build_args if arg.startswith("BOOLEY_SOURCE_UPDATED_AT=")
    ]
    assert len(updated_args) == 1
    assert updated_args[0] != "BOOLEY_SOURCE_UPDATED_AT=unknown"

    docker_builds.docker.images.pop(lifecycle.BASE_IMAGE)
    monkeypatch.setenv("BOOLEY_SOURCE_CHECKOUT", str(tmp_path / "nonexistent"))
    result = harness_lifecycle.reconcile(lifecycle.Intent.ENSURE, source_checkout=checkout)
    assert result.status is lifecycle.Status.CHANGED
    assert lifecycle.BASE_IMAGE in docker_builds.docker.images

    # Dirty explicit pointer fails closed without starting any build.
    before_dirty = len(docker_builds.specs)
    docker_builds.docker.images.pop(lifecycle.BASE_IMAGE)
    (checkout / "dirty.txt").write_bytes(b"dirty\n")
    with pytest.raises(lifecycle.ImageLifecycleError, match=r"dirty|uncommitted|clean"):
        harness_lifecycle.reconcile(lifecycle.Intent.ENSURE, source_checkout=checkout)
    assert len(docker_builds.specs) == before_dirty


def test_prepare_reuses_built_sandbox_without_source_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker_builds: SimpleNamespace
) -> None:
    _candidate_checkout_env(tmp_path, monkeypatch, docker_builds)
    host_plan = lifecycle.plan(
        lifecycle.HostImageScope(),
        docker=docker_builds.docker,
        artifact_policy=lifecycle.ArtifactPolicy.LOCAL_ONLY,
    )
    _install_planned_graph(docker_builds.docker, host_plan.nodes)

    proj_a = _project(tmp_path / "proj-a")
    monkeypatch.setenv("BOOLEY_SOURCE_CHECKOUT", "")
    res_a = harness_lifecycle.reconcile_planned(
        lifecycle.ProjectImageScope(proj_a), lifecycle.Intent.ENSURE
    )
    assert res_a.selected_id == docker_builds.docker.image_id(lifecycle.BASE_IMAGE)
    assert docker_builds.specs == []
    assert (
        harness_lifecycle.reconcile_planned(
            lifecycle.ProjectImageScope(proj_a), lifecycle.Intent.ENSURE
        ).status
        is lifecycle.Status.CURRENT
    )

    proj_b = _project(tmp_path / "proj-b")
    proj_docker = proj_b / ".booley" / "common" / "docker"
    proj_docker.mkdir(parents=True)
    (proj_docker / "Dockerfile").write_bytes(b"FROM booley-sandbox\nRUN true\n")
    res_b = harness_lifecycle.reconcile_planned(
        lifecycle.ProjectImageScope(proj_b), lifecycle.Intent.ENSURE
    )
    assert res_b.status is lifecycle.Status.CHANGED
    assert len(docker_builds.specs) == 1
    assert docker_builds.specs[0].labels
    assert (
        lifecycle.LABEL_ARTIFACT_ROLE,
        lifecycle.ImageRole.PROJECT_OVERLAY.value,
    ) in docker_builds.specs[0].labels

    with pytest.raises(lifecycle.ImageLifecycleError, match="--source-checkout"):
        harness_lifecycle.reconcile_planned(
            lifecycle.ProjectImageScope(proj_a), lifecycle.Intent.REFRESH
        )


def test_candidate_wheel_incremental_update_reuses_substrates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker_builds: SimpleNamespace
) -> None:
    checkout, _installed, _commit = _candidate_checkout_env(tmp_path, monkeypatch, docker_builds)
    host_plan = lifecycle.plan(
        lifecycle.HostImageScope(),
        docker=docker_builds.docker,
        artifact_policy=lifecycle.ArtifactPolicy.LOCAL_ONLY,
    )
    _install_planned_graph(docker_builds.docker, host_plan.nodes[:2])

    result = harness_lifecycle.reconcile(lifecycle.Intent.ENSURE, source_checkout=checkout)
    assert result.status is lifecycle.Status.CHANGED
    assert len(docker_builds.specs) == 1
    assert (
        lifecycle.LABEL_ARTIFACT_ROLE,
        lifecycle.ImageRole.WHEEL_OVERLAY.value,
    ) in docker_builds.specs[0].labels
    assert lifecycle.BASE_IMAGE in docker_builds.docker.images
