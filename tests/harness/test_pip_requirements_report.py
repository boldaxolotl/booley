"""`init` and `session refresh` report `pip_requirements` lines the image leaves out (#2574)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import booley
from booley.harness import image_lifecycle as harness_lifecycle
from booley.harness import init_cmd
from booley.harness import session_refresh as harness_refresh
from booley.harness.setup.common import InitContext
from booley.runtime.images import build_execution
from booley.runtime.images import image_lifecycle as lifecycle
from booley.runtime.version_attribution import VersionOrigin
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.harness.test_image_lifecycle import pin_image_inputs

LEFT_OUT_REQUIREMENTS = "-e ./local\nfusesoc==2.3\ncocotb==1.5.1\nnumpy\n"


def _project(tmp_path: Path, requirements: str, *, image: str | None = None) -> Path:
    root = tmp_path / "project"
    (root / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (root / "requirements.txt").write_text(requirements, encoding="utf-8")
    toml = '[sandbox]\npip_requirements = ["requirements.txt"]\n'
    if image is not None:
        toml += f'image = "{image}"\n'
    (root / ".booley" / "config" / "booley.toml").write_text(toml, encoding="utf-8")
    return root


@pytest.fixture
def docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    """An empty daemon whose base image has cocotb and numpy installed."""
    fake = install_fake_docker(tmp_path / "docker-bin", monkeypatch, {}, images={})
    fake.answer("run", stdout="cocotb==2.1.0\nnumpy==2.0\n")  # pip list --format=freeze
    return fake


def _current_result() -> lifecycle.LifecycleResult:
    return lifecycle.LifecycleResult("booley-sandbox", None, lifecycle.Status.CURRENT)


def test_init_check_warns_once_through_real_planning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    docker: FakeDocker,
) -> None:
    # Private seam: init's image step needs a whole Project and host install, so call it directly.
    root = _project(tmp_path, LEFT_OUT_REQUIREMENTS)
    monkeypatch.setattr(
        booley,
        "version_attribution",
        SimpleNamespace(origin=VersionOrigin.DISTRIBUTION, version="0.2.6", source_root=None),
    )
    monkeypatch.setattr(build_execution, "embedded_official_release", lambda: True)
    pin_image_inputs(monkeypatch, contracts=lifecycle.ImageBuildContracts("a" * 64, "b" * 64))

    init_cmd._reconcile_initialized_image(InitContext(project_root=root, check_only=True))

    assert not any(call[0] == "run" for call in docker.calls)  # check-only runs no container
    out = capsys.readouterr().out
    assert out.count("'-e ./local'") == 1
    assert "install it at runtime" in out
    assert out.count("'fusesoc==2.3'") == 1
    assert "image's version wins" in out
    assert "project wins" not in out


def test_init_notes_each_curated_override_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    docker: FakeDocker,
) -> None:
    # Private seam: init's image step needs a whole Project and host install, so call it directly.
    root = _project(tmp_path, LEFT_OUT_REQUIREMENTS)
    monkeypatch.setattr(
        init_cmd.image_lifecycle, "reconcile_planned", lambda *a, **k: _current_result()
    )

    init_cmd._reconcile_initialized_image(InitContext(project_root=root))

    out = capsys.readouterr().out
    assert out.count("pin 'cocotb==1.5.1' overrides") == 1
    assert out.count("(project wins)") == 1
    assert out.count("'-e ./local'") == 1
    assert out.count("'fusesoc==2.3'") == 1
    assert "numpy" not in out


def test_session_refresh_converge_reports_left_out_lines(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    docker: FakeDocker,
) -> None:
    # Private seam: `session refresh` needs a whole Project and host install, so call `_RuntimeImages`.
    root = _project(tmp_path, LEFT_OUT_REQUIREMENTS)
    converged = lifecycle.LifecycleResult(
        "booley-sandbox", "sha256:converged", lifecycle.Status.CURRENT
    )
    monkeypatch.setattr(harness_lifecycle, "reconcile_planned", lambda *_a, **_k: converged)

    image = harness_refresh._RuntimeImages().converge(root, verbose=False)

    assert image.selected_id == "sha256:converged"
    out = capsys.readouterr().out
    assert out.count("'-e ./local'") == 1
    assert out.count("'fusesoc==2.3'") == 1
    assert out.count("pin 'cocotb==1.5.1' overrides") == 1


@pytest.mark.parametrize(
    "shape", ["clean", "external-image", "hand-written-dockerfile", "hand-edited-requirements"]
)
def test_no_new_output_without_left_out_lines(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    shape: str,
    docker: FakeDocker,
) -> None:
    # Private seam: init's image step needs a whole Project and host install, so call it directly.
    if shape == "clean":
        root = _project(tmp_path, "numpy\ncocotb==2.1.0\n")
    elif shape == "external-image":
        root = _project(tmp_path, LEFT_OUT_REQUIREMENTS, image="example/custom")
    elif shape == "hand-edited-requirements":
        root = _project(tmp_path, LEFT_OUT_REQUIREMENTS)
        docker_dir = root / ".booley" / "common" / "docker"
        docker_dir.mkdir(parents=True)
        (docker_dir / "requirements.txt").write_text("numpy\n", encoding="utf-8")
    else:
        root = _project(tmp_path, LEFT_OUT_REQUIREMENTS)
        docker_dir = root / ".booley" / "common" / "docker"
        docker_dir.mkdir(parents=True)
        (docker_dir / "Dockerfile").write_text("FROM booley-sandbox\n", encoding="utf-8")
    monkeypatch.setattr(
        init_cmd.image_lifecycle, "reconcile_planned", lambda *a, **k: _current_result()
    )

    init_cmd._reconcile_initialized_image(InitContext(project_root=root))

    out = capsys.readouterr().out
    assert "left out" not in out
    assert "project wins" not in out
