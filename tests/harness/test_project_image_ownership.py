"""Project image transactions may only mutate their own descendants."""

import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from booley.config.sandbox import project_image_name
from booley.runtime.images import image_lifecycle as lifecycle
from booley.runtime.images.image_contract import LABEL_IMAGE_INPUT_HASH, LABEL_IMAGE_PARENT_ID
from booley.runtime.images.image_identity import ImageMetadata
from tests.booley_checkouts_support import committed_linked_worktree, isolate_git
from tests.harness.test_image_lifecycle import (
    RISCV_ENVIRONMENT,
    FakeBuilder,
    FakeDocker,
    _project,
    _stage_registry_candidate,
    _wire,
    pin_image_inputs,
)

RELEASE_ID = "sha256:" + "e" * 64
CHANGED_ID = "sha256:" + "c" * 64


def _bootstrap_base(monkeypatch, docker):
    _wire(monkeypatch, docker)


def test_same_slug_projects_have_disjoint_writable_images(tmp_path: Path):
    assert project_image_name(tmp_path / "a" / "design") != project_image_name(
        tmp_path / "b" / "design"
    )


def test_local_project_requires_bootstrap_before_any_build(tmp_path, monkeypatch):
    root = _project(tmp_path)
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    docker.images.clear()
    with pytest.raises(lifecycle.ImageLifecycleError, match="booley bootstrap"):
        lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    assert docker.mutations == []


def test_refresh_reuses_base_and_builds_only_project_outputs(tmp_path, monkeypatch):
    root = _project(tmp_path)
    docker = FakeDocker({})
    _bootstrap_base(monkeypatch, docker)
    planned = lifecycle.plan(
        lifecycle.ProjectImageScope(root), docker=docker, intent=lifecycle.Intent.REFRESH
    )
    assert planned.steps[0].action is lifecycle.PlanAction.REUSE
    assert all(node.reference.startswith(project_image_name(root)) for node in planned.nodes[1:])
    result = lifecycle.execute(planned, docker=docker, builder=FakeBuilder(docker))
    assert lifecycle.STABLE_RUNTIME_BASE_IMAGE not in result.changed_images
    assert all(ref.startswith(project_image_name(root)) for ref in result.changed_images)


@pytest.mark.parametrize("image", [None, "booley-sandbox", "booley-sandbox-riscv"])
@pytest.mark.parametrize("intent", list(lifecycle.Intent))
def test_project_matrix_never_mutates_shared_tags(tmp_path, monkeypatch, image, intent):
    root = _project(tmp_path, image)
    docker = FakeDocker({})
    _bootstrap_base(monkeypatch, docker)
    shared = dict(docker.images)
    planned = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker, intent=intent)
    if intent is lifecycle.Intent.CHECK:
        result = lifecycle.planned_result(planned, docker)
        assert result.status is lifecycle.Status.STALE
        assert docker.mutations == []
    else:
        lifecycle.execute(planned, docker=docker, builder=FakeBuilder(docker))
    assert all(docker.images[ref] == value for ref, value in shared.items())
    assert not any(
        row[0] == "tag"
        and row[-1]
        in {lifecycle.BASE_IMAGE, *lifecycle.FLAVOR_RECIPES, lifecycle.STABLE_RUNTIME_BASE_IMAGE}
        for row in docker.mutations
    )


@pytest.mark.parametrize(
    "parent",
    [
        "booley-sandbox-riscv",
        "booley-sandbox-riscv:latest",
        "docker.io/library/booley-sandbox-riscv:latest",
    ],
)
def test_matching_manual_recipe_stays_above_wheel_and_preserves_from(
    tmp_path, monkeypatch, parent
):
    root = _project(tmp_path, "booley-sandbox-riscv")
    docker = FakeDocker({})
    _bootstrap_base(monkeypatch, docker)
    recipe = root / ".booley/common/docker/Dockerfile"
    recipe.parent.mkdir(parents=True)
    body = f"FROM {parent}\nRUN echo custom\n"
    recipe.write_text(body)
    planned = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    assert planned.nodes[-1].role is lifecycle.ImageRole.PROJECT_OVERLAY
    assert planned.nodes[-2].role is lifecycle.ImageRole.WHEEL_OVERLAY
    assert planned.nodes[-1].manual_parent == parent
    assert recipe.read_text() == body


@pytest.mark.parametrize(
    "body",
    [
        "FROM booley-sandbox\n",
        "FROM scratch\nFROM booley-sandbox-riscv\n",
        "# booley:parent=booley-sandbox-riscv\nFROM scratch\n",
    ],
)
def test_mismatched_or_false_manual_parent_is_ignored(tmp_path, monkeypatch, caplog, body):
    root = _project(tmp_path, "booley-sandbox-riscv")
    docker = FakeDocker({})
    _bootstrap_base(monkeypatch, docker)
    recipe = root / ".booley/common/docker/Dockerfile"
    recipe.parent.mkdir(parents=True)
    recipe.write_text(body)
    planned = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    assert planned.nodes[-1].role is lifecycle.ImageRole.WHEEL_OVERLAY
    assert "recipe ignored" in caplog.text
    assert recipe.read_text() == body


def test_reused_host_tag_replacement_is_rejected_before_tagging(tmp_path, monkeypatch):
    root = _project(tmp_path)
    docker = FakeDocker({})
    _bootstrap_base(monkeypatch, docker)
    host_plan = lifecycle.plan(lifecycle.HostImageScope(), docker=docker)
    lifecycle.execute(host_plan, docker=docker, builder=FakeBuilder(docker))
    planned = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    assert planned.steps[-1].action is lifecycle.PlanAction.REUSE
    assert planned.steps[-1].source_reference == lifecycle.BASE_IMAGE

    old = docker.images[lifecycle.BASE_IMAGE]
    docker.images[lifecycle.BASE_IMAGE] = (CHANGED_ID, old[1])
    docker.mutations.clear()
    with pytest.raises(lifecycle.ImageLifecycleError, match="changed after planning") as caught:
        lifecycle.execute(planned, docker=docker, builder=FakeBuilder(docker))
    assert lifecycle.BASE_IMAGE in str(caught.value)
    assert CHANGED_ID in str(caught.value)
    assert docker.image_id(planned.selected_reference) is None
    assert not any(
        row[0] == "tag" and row[-1] == planned.selected_reference for row in docker.mutations
    )


def test_external_selection_does_not_require_local_base(tmp_path):
    root = _project(tmp_path, "external:custom")
    docker = FakeDocker({"external:custom": ("sha256:external", {})})
    observed = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    assert lifecycle.planned_result(observed, docker).status is lifecycle.Status.EXTERNAL
    assert docker.mutations == []


def test_manual_final_scratch_cannot_claim_parent_with_labels(tmp_path, monkeypatch):
    from booley.runtime.images import build_execution

    # Private seam: the real adapter checks ancestry and build context only inside a
    # real `docker build`, so the manual-final-scratch check is called directly.
    layers = {"parent": ("base", "wheel"), "child": ()}
    docker = SimpleNamespace(
        inspect=lambda ref: ImageMetadata(ref, f"sha256:{ref}", {}, {}, layers[ref])
    )
    adapter = build_execution._ImageBuildAdapter(tmp_path, docker, verbose=False)
    with pytest.raises(lifecycle.ImageLifecycleError, match="does not descend"):
        adapter._verify_manual_ancestry("child", "parent")


def test_never_initialized_project_check_does_not_create_files(tmp_path, monkeypatch):
    docker = FakeDocker({})
    _bootstrap_base(monkeypatch, docker)
    observed = lifecycle.plan(
        lifecycle.ProjectImageScope(tmp_path), docker=docker, intent=lifecycle.Intent.CHECK
    )
    assert lifecycle.planned_result(observed, docker).status is lifecycle.Status.STALE
    assert list(tmp_path.iterdir()) == []
    assert docker.mutations == []


@pytest.mark.parametrize("logical", ["booley-sandbox", "booley-sandbox-riscv"])
def test_complete_release_adopts_two_private_outputs_without_runtime_base(
    tmp_path, monkeypatch, logical
):
    docker = FakeDocker({})
    pin_image_inputs(monkeypatch)
    policy = lifecycle.ArtifactPolicy.VERIFIED_RELEASE_ONLY
    shared = lifecycle.plan(
        lifecycle.ProjectImageScope(_project(tmp_path / "probe", logical)),
        docker=docker,
        artifact_policy=policy,
    ).nodes[0]
    _stage_registry_candidate(
        docker,
        shared,
        logical,
        image_id=RELEASE_ID,
        label_overrides={lifecycle.LABEL_WHEEL_SHA256: "f" * 64},
    )
    labels = docker.images[logical][1]
    if logical == "booley-sandbox-riscv":
        docker.environments[RELEASE_ID] = RISCV_ENVIRONMENT
    for directory in ["first", "second"]:
        project = _project(tmp_path / directory, logical)
        observed = lifecycle.plan(
            lifecycle.ProjectImageScope(project), docker=docker, artifact_policy=policy
        )
        result = lifecycle.execute(observed, docker=docker, builder=FakeBuilder(docker))
        assert result.selected_reference == project_image_name(project)
        assert result.selected_id == RELEASE_ID
    assert docker.images[logical] == (RELEASE_ID, labels)
    assert lifecycle.STABLE_RUNTIME_BASE_IMAGE not in docker.images


def test_stale_base_requires_bootstrap_and_is_never_repaired(tmp_path, monkeypatch):
    root = _project(tmp_path)
    docker = FakeDocker({})
    _bootstrap_base(monkeypatch, docker)
    docker.images[lifecycle.STABLE_RUNTIME_BASE_IMAGE][1][LABEL_IMAGE_INPUT_HASH] = "0" * 64
    with pytest.raises(lifecycle.ImageLifecycleError, match="booley bootstrap --update"):
        lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    assert docker.mutations == []


def _wire_init_to_image_step(monkeypatch, docker) -> list[lifecycle.Intent]:
    """Route ``run_init`` straight to its image step; return the recorded bootstrap intents."""
    from contextlib import nullcontext

    from booley.harness import init_cmd

    intents: list[lifecycle.Intent] = []
    monkeypatch.setattr(
        init_cmd,
        "reconcile_bootstrap",
        lambda intent, **_kw: intents.append(intent) or init_cmd.BootstrapResult(intent, ()),
    )
    # Private seam: init's other steps need a whole Project and host install, so these
    # stand-ins route `run_init` to its image step.
    monkeypatch.setattr(
        init_cmd, "_resolve_agent_selection", lambda *_args: SimpleNamespace(provider="codex")
    )
    monkeypatch.setattr(init_cmd, "_plan_existing_guidance", lambda _ctx: (None, True))
    monkeypatch.setattr(init_cmd, "init_booley_dir_scope", lambda _root: nullcontext())
    monkeypatch.setattr(
        init_cmd,
        "_run_project_init_steps",
        lambda ctx, *_args, **_kw: (
            init_cmd._step_image_lifecycle(ctx),
            init_cmd._print_summary(ctx),
        )[-1],
    )
    return intents


@pytest.mark.parametrize("base_state", ["missing", "stale", "unavailable"])
@pytest.mark.parametrize("force", [False, True])
def test_run_init_observes_bootstrap_only_and_fails_base_before_project_mutation(
    tmp_path, monkeypatch, base_state, force
):
    from booley.harness import init_cmd
    from tests.harness.test_init_bootstrap import _args

    root = _project(tmp_path)
    docker = FakeDocker({})
    _bootstrap_base(monkeypatch, docker)
    if base_state == "missing":
        docker.images.clear()
    elif base_state == "stale":
        docker.images[lifecycle.STABLE_RUNTIME_BASE_IMAGE][1][LABEL_IMAGE_INPUT_HASH] = "0" * 64
    else:
        monkeypatch.setattr(
            docker,
            "inspect",
            lambda _image: (_ for _ in ()).throw(
                lifecycle.ImageLifecycleError("Docker unavailable")
            ),
        )
    intents = _wire_init_to_image_step(monkeypatch, docker)
    assert init_cmd.run_init(_args(force=force), root) == 2
    assert intents == [lifecycle.Intent.CHECK]
    assert docker.mutations == []


def test_init_ignores_a_journal_in_the_real_home_config(tmp_path, monkeypatch):
    """A journal under the real home config must not be recovered by init (#3837)."""
    from booley.harness import init_cmd
    from booley.runtime.session import issuance_invalidation
    from tests.harness.test_init_bootstrap import _args

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    other_project = (tmp_path / "other-project").resolve()
    # Plant where a host with no XDG override keeps its journals.
    with monkeypatch.context() as inherited:
        inherited.delenv("XDG_CONFIG_HOME", raising=False)
        issuance_invalidation.prepare(str(other_project))
        planted = issuance_invalidation.journal_store().path(str(other_project))
    assert planted.is_relative_to(home / ".config")
    assert planted.exists()
    recovered: list[str] = []
    monkeypatch.setattr(
        issuance_invalidation,
        "recover_project_locked",
        lambda root: recovered.append(root) or True,
    )

    root = _project(tmp_path)
    docker = FakeDocker({})
    _bootstrap_base(monkeypatch, docker)
    docker.images.clear()
    intents = _wire_init_to_image_step(monkeypatch, docker)
    assert init_cmd.run_init(_args(force=False), root) == 2
    assert recovered == []
    assert intents == [lifecycle.Intent.CHECK]


def test_generated_file_symlink_is_user_owned(tmp_path):
    from booley.runtime.images import project_image

    target = tmp_path / "user-recipe"
    target.write_text("FROM scratch\n")
    recipe = tmp_path / "Dockerfile"
    recipe.symlink_to(target)
    assert not project_image.is_managed_generated_file(recipe)
    target.unlink()
    assert not project_image.is_managed_generated_file(recipe)


def test_external_node_preserves_layout_parent_provenance(tmp_path):
    root = _project(tmp_path, "external:custom")
    labels = {
        lifecycle.LABEL_WHEEL_SOURCE_FINGERPRINT: "wheel-source",
        lifecycle.LABEL_RUNTIME_BASE_CONTRACT: "runtime-contract",
        lifecycle.LABEL_STANDARD_SUBSTRATE_CONTRACT: "substrate-contract",
    }
    docker = FakeDocker({"external:custom": ("sha256:external", labels)})
    node = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker).nodes[0]
    assert node.wheel_source_fingerprint == "wheel-source"
    assert node.runtime_base_contract == "runtime-contract"
    assert node.standard_substrate_contract == "substrate-contract"


# Private seam: the real adapter's context and ancestry checks run only inside a real `docker build`.
class _PreservingDependencyBuilder(FakeBuilder):
    def __init__(self, root, docker, *, recipe_dir=None):
        super().__init__(docker)
        self.root = root
        self.directory = recipe_dir or root / ".booley/common/docker"
        self.docker_dir = self.directory

    def build(self, node, **kwargs):
        from booley.runtime.images.build_execution import _ImageBuildAdapter

        directory = self.directory
        before = (directory / "requirements.txt").read_bytes()
        adapter = _ImageBuildAdapter(self.root, self.docker, verbose=False)
        adapter._materialize_managed_project_recipe(node)
        if node.role in {
            lifecycle.ImageRole.PROJECT_SUBSTRATE,
            lifecycle.ImageRole.PROJECT_OVERLAY,
        }:
            with adapter._role_context(node, directory) as (_, context):
                assert (context / "requirements.txt").read_bytes() == before
            _, contexts, _ = adapter._role_build_inputs(node, None, kwargs["parent_reference"])
            assert contexts == (
                (
                    node.manual_parent or lifecycle.project_image.MANAGED_PROJECT_PARENT,
                    f"docker-image://{kwargs['parent_reference']}",
                ),
            )
        return super().build(node, **kwargs)


@pytest.mark.parametrize("keep", [False, True])
@pytest.mark.parametrize("legacy_recipe", [False, True])
@pytest.mark.parametrize("image", [None, "booley-sandbox-riscv"])
def test_lone_user_requirements_build_and_remain_current(
    tmp_path, monkeypatch, keep, legacy_recipe, image
):
    root = _project(tmp_path, image)
    docker = FakeDocker({})
    _bootstrap_base(monkeypatch, docker)
    directory = root / ".booley/common/docker"
    directory.mkdir(parents=True)
    requirements = directory / "requirements.txt"
    body = b"# user dependencies\r\nrequests==2.32.0\r\n"
    if keep:
        body += b"# booley:keep\r\n"
    requirements.write_bytes(body)
    recipe = directory / "Dockerfile"
    if legacy_recipe:
        recipe.write_bytes(
            lifecycle.project_image.managed_project_image_files("")[0].encode("utf-8")
        )
    before_recipe = recipe.read_bytes() if recipe.exists() else None
    planned = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    assert planned.nodes[-2].role is lifecycle.ImageRole.PROJECT_SUBSTRATE
    assert lifecycle.planned_result(planned, docker).status is lifecycle.Status.STALE
    assert (recipe.read_bytes() if recipe.exists() else None) == before_recipe
    assert requirements.read_bytes() == body

    builder = _PreservingDependencyBuilder(root, docker)
    result = lifecycle.execute(planned, docker=docker, builder=builder)
    assert result.selected_reference == project_image_name(root)
    assert requirements.read_bytes() == body
    assert recipe.is_file()
    dep_ref = planned.nodes[-2].reference
    assert docker.images[dep_ref][1][LABEL_IMAGE_PARENT_ID] == docker.image_id(
        planned.nodes[-3].reference
    )
    assert docker.images[result.selected_reference][1][LABEL_IMAGE_PARENT_ID] == docker.image_id(
        dep_ref
    )
    repeated = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    assert lifecycle.planned_result(repeated, docker).status is lifecycle.Status.CURRENT
    assert all(step.action is lifecycle.PlanAction.REUSE for step in repeated.steps)


def test_linked_worktree_builds_from_main_docker_recipe(tmp_path, monkeypatch):
    """``docker/`` is Common Booley State: a linked worktree builds from main's recipe."""
    root = _project(tmp_path)
    docker = FakeDocker({})
    _bootstrap_base(monkeypatch, docker)
    isolate_git(tmp_path, monkeypatch)
    worktree = committed_linked_worktree(
        root, tmp_path / "linked", monkeypatch, os.environ.get("PATH", "")
    )
    directory = root / ".booley/common/docker"
    directory.mkdir(parents=True)
    (directory / "requirements.txt").write_bytes(b"requests==2.32.0\n")

    planned = lifecycle.plan(lifecycle.ProjectImageScope(worktree), docker=docker)
    assert planned.nodes[-2].role is lifecycle.ImageRole.PROJECT_SUBSTRATE
    builder = _PreservingDependencyBuilder(worktree, docker, recipe_dir=directory)
    lifecycle.execute(planned, docker=docker, builder=builder)

    assert (directory / "Dockerfile").is_file()
    assert lifecycle.project_image.is_managed_generated_file(directory / "Dockerfile")
    assert not (worktree / ".booley/common/docker").exists()


def test_kept_manual_recipe_and_sibling_survive_convergence(tmp_path, monkeypatch):
    root = _project(tmp_path)
    docker = FakeDocker({})
    _bootstrap_base(monkeypatch, docker)
    directory = root / ".booley/common/docker"
    directory.mkdir(parents=True)
    recipe = directory / "Dockerfile"
    recipe_body = b"# booley:keep\nFROM booley-sandbox\nCOPY requirements.txt /tmp/deps\n"
    recipe.write_bytes(recipe_body)
    requirements = directory / "requirements.txt"
    requirements_body = b"# booley:keep\nrequests==2.32.0\n"
    requirements.write_bytes(requirements_body)
    planned = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    assert planned.nodes[-1].role is lifecycle.ImageRole.PROJECT_OVERLAY
    lifecycle.execute(planned, docker=docker, builder=_PreservingDependencyBuilder(root, docker))
    assert recipe.read_bytes() == recipe_body
    assert requirements.read_bytes() == requirements_body
    assert docker.images[planned.nodes[-1].reference][1][LABEL_IMAGE_PARENT_ID] == docker.image_id(
        planned.nodes[-2].reference
    )
    repeated = lifecycle.plan(lifecycle.ProjectImageScope(root), docker=docker)
    assert lifecycle.planned_result(repeated, docker).status is lifecycle.Status.CURRENT


def _pip_step(recipe: str) -> tuple[str, list[str]]:
    joined = recipe.replace("\\\n", " ")
    mount = re.search(r"^RUN (--mount=type=cache\S+)", joined, re.MULTILINE)
    flags = re.search(r"pip install (.*?)-r ", joined)
    assert mount and flags, f"no pip step with a type=cache mount in:\n{recipe}"
    return mount[1], flags[1].split()


def test_release_overlay_preserves_lone_user_requirements(tmp_path, monkeypatch):
    root = _project(tmp_path)
    docker = FakeDocker({})
    _wire(monkeypatch, docker)
    directory = root / ".booley/common/docker"
    directory.mkdir(parents=True)
    requirements = directory / "requirements.txt"
    body = b"# booley:keep\r\nrequests==2.32.0\r\n"
    requirements.write_bytes(body)
    policy = lifecycle.ArtifactPolicy.VERIFIED_RELEASE_THEN_LOCAL
    release = lifecycle.plan(
        lifecycle.ProjectImageScope(root), docker=docker, artifact_policy=policy
    ).nodes[0]
    _stage_registry_candidate(
        docker,
        release,
        lifecycle.BASE_IMAGE,
        image_id=RELEASE_ID,
        label_overrides={lifecycle.LABEL_WHEEL_SHA256: "f" * 64},
    )
    scope = lifecycle.ProjectImageScope(root)
    planned = lifecycle.plan(scope, docker=docker, artifact_policy=policy)
    assert not (directory / "Dockerfile").exists()
    packaged = planned.nodes[-1].recipe
    assert packaged.name == "Dockerfile.project-overlay"
    # The packaged recipe and the generator must run the same cached pip step.
    packaged_step = _pip_step(packaged.read_text(encoding="utf-8"))
    assert packaged_step == _pip_step(lifecycle.project_image._dockerfile_body())
    lifecycle.execute(planned, docker=docker, builder=_PreservingDependencyBuilder(root, docker))
    assert requirements.read_bytes() == body
    assert docker.images[planned.nodes[-1].reference][1][LABEL_IMAGE_PARENT_ID] == RELEASE_ID
    repeated = lifecycle.plan(scope, docker=docker, artifact_policy=policy)
    assert lifecycle.planned_result(repeated, docker).status is lifecycle.Status.CURRENT
