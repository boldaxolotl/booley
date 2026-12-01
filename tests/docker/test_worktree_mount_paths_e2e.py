"""Actual Docker bind mounts prove host and Sandbox worktree identity."""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from tests.docker.isolation.container_names import next_ci_container_name
from tests.subprocess_budget import run_bounded_child
from tests.time_budget import hang_guard_s

from booley.core.booley_dir import reset_cache
from booley.harness import image_lifecycle as harness
from booley.runtime import image_identity, project_image
from booley.runtime import image_lifecycle as lifecycle
from booley.runtime.paths import docker_data_dir


def _run(args: list[str], *, cwd: Path | None = None):
    return run_bounded_child(args, cwd=cwd, timeout=3 * hang_guard_s())


@pytest.fixture(scope="module")
def docker_image():
    required = os.environ.get("BOOLEY_REQUIRE_WORKTREE_DOCKER") == "1"
    if not required:
        pytest.skip("set BOOLEY_REQUIRE_WORKTREE_DOCKER=1 for required bind-mount acceptance")
    assert shutil.which("docker"), "required Docker acceptance needs Docker"
    image = os.environ.get("BOOLEY_WORKTREE_DOCKER_IMAGE", "booley-sandbox:latest")
    inspect = _run(["docker", "image", "inspect", "--format", "{{.Id}}", image])
    assert inspect.returncode == 0, inspect.stderr
    body = (
        _canonical_alias_recipe()
        + f"LABEL io.booley.wheel.sha256={'a' * 64}\n"
        + "LABEL io.booley.wheel.source-fingerprint=fixture-source\n"
        + f"LABEL io.booley.sandbox.selection-fingerprint={'c' * 64}\n"
    )
    with _derived_image(inspect.stdout.strip(), body) as alias_id:
        yield alias_id


@contextmanager
def _derived_image(parent_id: str, body: str) -> Iterator[str]:
    """Build *parent_id* plus the *body* Dockerfile lines, run as root; yield the image ID."""
    output = f"booley-derived-test-{uuid4().hex}:local"
    tag = f"127.0.0.1:1/booley-derived-parent-{uuid4().hex}:local"
    assert _run(["docker", "tag", parent_id, tag]).returncode == 0
    try:
        with tempfile.TemporaryDirectory(prefix="booley-derived-image-") as directory:
            recipe = Path(directory) / "Dockerfile"
            recipe.write_text(f"FROM parent\nUSER root\n{body}USER agent\n", "utf-8", newline="\n")
            build = _run(
                [
                    "docker",
                    "build",
                    "--pull=false",
                    "--network=none",
                    "--progress=plain",
                    "--build-context",
                    f"parent=docker-image://{tag}",
                    "-f",
                    str(recipe),
                    "-t",
                    output,
                    directory,
                ]
            )
        assert build.returncode == 0, build.stderr
        inspect = _run(["docker", "image", "inspect", "--format", "{{.Id}}", output])
        assert inspect.returncode == 0, inspect.stderr
        yield inspect.stdout.strip()
    finally:
        _run(["docker", "image", "rm", output, tag])


def _repository(tmp_path: Path):
    root = tmp_path / "project"
    root.mkdir()
    state = root / ".booley"
    state.mkdir()
    for args in (
        ("init", "-q"),
        ("config", "user.email", "fixture@example.test"),
        ("config", "user.name", "Fixture"),
        ("commit", "--allow-empty", "-qm", "initial"),
    ):
        result = _run(["git", *args], cwd=root)
        assert result.returncode == 0, result.stderr
    return root, state


def _container(image: str, root: Path, mounts: dict[str, Path], script: str):
    """Run *script* in *image* with *root* at ``/work`` plus *mounts* (target -> source)."""
    source = Path(__file__).resolve().parents[2] / "src"
    binds = [
        f"type=bind,source={origin},target={target}"
        for target, origin in {"/work": root, **mounts}.items()
    ]
    binds.append(f"type=bind,source={source},target=/opt/booley-test-src,readonly")
    return _run(
        [
            "docker",
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            f"--user={os.getuid()}:{os.getgid()}" if os.name != "nt" else "--user=0:0",
            "--name",
            next_ci_container_name() or f"booley-worktree-test-{uuid4().hex}",
            "--entrypoint=python3",
            *(argument for bind in binds for argument in ("--mount", bind)),
            "-e",
            "PYTHONPATH=/opt/booley-test-src",
            "-e",
            "BOOLEY_DIR=/booley",
            image,
            "-c",
            script,
        ]
    )


# Current images resolve the alias bind canonically; reproduce metadata written
# by the retired directory layout without introducing a legacy image producer.
_LEGACY_RELATIVE_METADATA = """
from pathlib import Path
checkout = Path('/work/.booley/worktrees/demo')
metadata = Path('/work/.git/worktrees/demo')
subprocess.run(['git', '-C', '/work', 'config', 'core.repositoryformatversion', '1'], check=True)
subprocess.run(['git', '-C', '/work', 'config', 'extensions.relativeWorktrees', 'true'], check=True)
(checkout / '.git').write_text('gitdir: ../../../work/.git/worktrees/demo\\n')
(metadata / 'gitdir').write_text('../../../../former-mount/worktrees/demo/.git\\n')
"""


@pytest.fixture
def layout_builder(tmp_path: Path, docker_image, monkeypatch):
    """Build layout images for one Project through the guarded builder; remove them after."""

    root = tmp_path / "project"
    root.mkdir()
    parent = project_image.inspect_layout_image(docker_image)
    # Private seam: public ``prepare`` builds a layout only inside a whole planned Project
    # graph, which needs the full source-built image chain.
    docker = harness._docker_adapter()
    # Private for the same reason: the guarded builder behind public ``prepare``.
    adapter = harness._IncrementalBuildAdapter(root, docker, verbose=False)
    references: list[str] = []

    def build(external: Path) -> str:
        external.mkdir(exist_ok=True)
        monkeypatch.setenv("BOOLEY_DIR", str(external))
        reset_cache()
        node = _layout_fixture_node(root, docker_image, parent)
        references.append(node.reference)
        built = adapter.prepare(
            node, candidate_reference=node.reference, parent_reference=docker_image
        )
        assert built == node.reference
        return built

    try:
        yield SimpleNamespace(root=root, parent_id=docker_image, docker=docker, build=build)
    finally:
        for reference in references:
            if docker.image_id(reference) is not None:
                docker.remove_tag(reference)
        reset_cache()


@pytest.mark.slow
def test_external_directory_layout_uses_actual_guarded_builder(tmp_path: Path, layout_builder):
    external = tmp_path / "external"
    external.mkdir()
    (external / "proof").write_text("external-state\n", "utf-8", newline="\n")
    root, parent_id = layout_builder.root, layout_builder.parent_id

    output = layout_builder.build(external)

    child = project_image.inspect_layout_image(output)
    project_image.verify_layout_parent_identity(child["Id"], parent_id)
    assert child["Config"]["Labels"][lifecycle.LABEL_WHEEL_SHA256] == "a" * 64
    _assert_layout_logical_selection(output, parent_id, root)
    result = _container(
        output,
        root,
        {"/booley": external},
        "from pathlib import Path; assert not Path('/booley').is_symlink(); "
        "assert Path('/booley/proof').read_text() == 'external-state\\n'; "
        "assert not Path('/work/.booley').exists()",
    )
    assert result.returncode == 0, result.stderr
    assert not (root / ".booley").exists()


@pytest.mark.slow
def test_canonical_mount_pins_state_and_preserves_discovery_boundary(tmp_path: Path, docker_image):
    root, state = _repository(tmp_path)
    result = _container(
        docker_image,
        root,
        {"/work/.booley": state},
        """
import errno
import subprocess
from pathlib import Path
assert Path('/booley').resolve() == Path('/work/.booley')
try:
    Path('/work/.booley').rename('/work/replaced-state')
except OSError as exc:
    assert exc.errno == errno.EBUSY, exc
else:
    raise AssertionError('Booley Directory was replaceable despite its pinned mount')
for path in ['/tmp', '/']:
    result = subprocess.run(['git', '-C', path, 'rev-parse', '--show-toplevel'], capture_output=True, text=True)
    assert result.returncode != 0, result.stdout
assert not Path('/.git').exists()
""",
    )
    assert result.returncode == 0, result.stderr
    assert state.is_dir()
    assert not (root / "replaced-state").exists()


@pytest.mark.slow
def test_layout_probe_reads_real_images(docker_image):
    layouts = {
        "rm -rf /booley": None,
        "rm -rf /booley && mkdir /booley && chown root:root /booley": False,
        "rm -rf /booley && mkdir /booley && chown agent:agent /booley": None,
    }
    project_image.project_data_alias_capable.cache_clear()

    assert project_image.project_data_alias_capable(docker_image) is True
    for run, capable in layouts.items():
        with _derived_image(docker_image, f"RUN {run}\n") as image_id:
            if capable is None:
                with pytest.raises(project_image.ImageLayoutMissingError):
                    project_image.project_data_alias_capable(image_id)
            else:
                assert project_image.project_data_alias_capable(image_id) is capable


def _canonical_alias_recipe() -> str:
    recipe_root = Path(__file__).resolve().parents[2] / "src/booley/data/docker"
    wheel = (recipe_root / "Dockerfile.wheel").read_text()
    legacy = (recipe_root / "Dockerfile").read_text()
    start = wheel.index("RUN if test -e /booley")
    alias = wheel[start : wheel.index("USER agent", start)]
    assert alias in legacy
    return alias


def _layout_fixture_node(root: Path, parent_id: str, parent: dict):
    labels = parent["Config"]["Labels"]
    upstream = lifecycle.ImageNode(
        parent_id,
        docker_data_dir() / "Dockerfile.wheel",
        lifecycle.PayloadProvenance(
            "3", labels[lifecycle.LABEL_VERSION], labels.get(lifecycle.LABEL_PAYLOAD_FINGERPRINT)
        ),
        lifecycle.BuildProvenance(labels[lifecycle.LABEL_RECIPE_FINGERPRINT], None),
        role=lifecycle.ImageRole.WHEEL_OVERLAY,
        wheel_source_fingerprint="fixture-source",
        logical_selection_fingerprint=labels[lifecycle.LABEL_LOGICAL_SELECTION_FINGERPRINT],
    )
    # Private: public ``plan`` yields this node only inside a whole planned Project graph.
    return lifecycle._layout_node(project_image.layout_topology(root), upstream, parent_id)


def _assert_layout_logical_selection(output: str, parent_id: str, root: Path) -> None:
    def inspect(reference):
        return image_identity.decode_image_metadata(
            reference, [project_image.inspect_layout_image(reference)]
        )

    assert (
        image_identity.compare_logical_selection(
            output, parent_id, inspect, project_root=root
        ).status
        is image_identity.Status.MATCH
    )


@pytest.mark.slow
def test_layout_cleanup_uses_actual_docker_latest_inventory(tmp_path: Path, layout_builder):
    stale = layout_builder.build(tmp_path / "first")
    current = layout_builder.build(tmp_path / "second")
    # Private: public lifecycle intents run this cleanup only after a whole Project graph.
    cleaned = lifecycle._reconcile_layout_tag_cleanup(
        layout_builder.root, current, lifecycle.Intent.ENSURE, layout_builder.docker
    )

    assert cleaned.removed == (stale + ":latest",)
    assert layout_builder.docker.image_id(stale) is None
    assert layout_builder.docker.image_id(current) is not None
