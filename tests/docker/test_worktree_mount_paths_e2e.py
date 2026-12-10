"""Actual Docker bind mounts prove host and Sandbox worktree identity."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from uuid import uuid4

import pytest
from tests.docker.isolation.container_names import next_ci_container_name
from tests.subprocess_budget import run_bounded_child
from tests.time_budget import hang_guard_s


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
    return inspect.stdout.strip()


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
            f"--user={os.getuid()}:{os.getgid()}",
            "--name",
            next_ci_container_name() or f"booley-worktree-test-{uuid4().hex}",
            "--entrypoint=python3",
            *(argument for bind in binds for argument in ("--mount", bind)),
            "-e",
            "PYTHONPATH=/opt/booley-test-src",
            "-e",
            "BOOLEY_DIR=/work/.booley",
            image,
            "-c",
            script,
        ]
    )


@pytest.mark.slow
def test_canonical_mount_pins_state_and_preserves_discovery_boundary(tmp_path: Path, docker_image):
    root, state = _repository(tmp_path)
    result = _container(
        docker_image,
        root,
        {"/work/.booley": state},
        """
import errno
import os
import subprocess
from pathlib import Path
assert not os.path.lexists('/booley')
assert Path('/booley-docs/TROUBLESHOOTING.md').is_file()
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
