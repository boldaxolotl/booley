"""The import-light Bootstrap owner verifies compatibility.

Every test drives ``acquire`` or ``main`` against the shared fake Docker CLI with an
image store (``tests/fake_docker_executable.py``): nothing of Booley is patched.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.subprocess_budget import run_bounded_child

from booley.core import timefmt
from booley.runtime.images import host_base_acquisition as owner
from booley.runtime.images.docker_capacity import DockerCapacityError
from booley.runtime.images.image_build_contracts import source_image_build_contracts
from booley.runtime.images.image_contract import (
    LABEL_IMAGE_INPUT_HASH,
    LABEL_IMAGE_PARENT_ID,
    LABEL_IMAGE_SCHEMA,
)
from booley.runtime.images.image_provenance import LABEL_RUNTIME_BASE_CONTRACT

ROOT = Path(__file__).resolve().parents[2]
RECIPE = ROOT / "src/booley/data/docker/Dockerfile.base"
SKIP_PREFLIGHT = "BOOLEY_SKIP_IMAGE_DISK_PREFLIGHT"
GIB = 2**30


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Install the store-backed fake Docker CLI; call it again to restart with new state."""
    monkeypatch.setenv(SKIP_PREFLIGHT, "1")
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)

    def install(replies=None, images=None, **options) -> FakeDocker:
        return install_fake_docker(
            tmp_path / "docker-bin", monkeypatch, replies or {}, images=images or {}, **options
        )

    return install


@pytest.fixture
def current(fake) -> dict:
    """The store record of a base that one real ``acquire`` built: exactly the build's labels."""
    docker = fake()
    owner.acquire(ROOT)
    return docker.images[owner.REFERENCE]


def _stale(current: dict) -> dict:
    """The installed base with the current contract and stale schema-1 input hash."""
    return {
        owner.REFERENCE: {
            **current,
            "Labels": {**current["Labels"], LABEL_IMAGE_INPUT_HASH: "0" * 64},
        }
    }


def _flags(command: list[str], flag: str) -> dict[str, str]:
    """``KEY=value`` pairs given to *flag* in a ``docker build`` command."""
    return dict(
        command[index + 1].split("=", 1) for index, item in enumerate(command) if item == flag
    )


def _builds(docker: FakeDocker) -> list[list[str]]:
    return [call for call in docker.calls if call[0] == "build"]


@pytest.mark.parametrize(
    "case", ["missing", "stale", "stale-label", "forbidden-parent", "refresh"]
)
def test_acquire_builds_missing_stale_or_refreshed_base(fake, current, case) -> None:
    images = {
        "missing": {},
        "stale": {
            owner.REFERENCE: {
                **current,
                "Labels": {**current["Labels"], LABEL_RUNTIME_BASE_CONTRACT: "old"},
            }
        },
        "stale-label": _stale(current),
        "forbidden-parent": {
            owner.REFERENCE: {
                **current,
                "Labels": {**current["Labels"], LABEL_IMAGE_PARENT_ID: f"sha256:{'a' * 64}"},
            }
        },
        "refresh": {owner.REFERENCE: current},
    }[case]
    docker = fake(images=images)

    image_id = owner.acquire(ROOT, rebuild=case == "refresh")

    (build,) = _builds(docker)
    assert build[-5:] == ["-t", owner.REFERENCE, "-f", str(RECIPE), str(ROOT)]
    assert not any(call[0] == "tag" or call[:2] == ["image", "rm"] for call in docker.calls)
    for removed in ("_upgrade", "_verified_upgrade", "_tag", "_cleanup_migration"):
        assert not hasattr(owner, removed)
    labels = _flags(build, "--label")
    contract = source_image_build_contracts(ROOT).runtime_base
    assert labels[LABEL_RUNTIME_BASE_CONTRACT] == contract
    assert not [
        key
        for key in labels
        if key.startswith(("io.booley.provenance.", "io.booley.artifact.", "io.booley.build."))
    ]
    assert labels[LABEL_IMAGE_SCHEMA] == "1"
    assert LABEL_IMAGE_PARENT_ID not in labels
    from booley.runtime.images.image_contract import (
        ImageLayer,
        compute_input_hash,
        repo_layer_inputs,
    )

    expected_hash = compute_input_hash(repo_layer_inputs(ROOT, ImageLayer.RUNTIME_BASE))
    assert labels[LABEL_IMAGE_INPUT_HASH] == expected_hash
    build_args = _flags(build, "--build-arg")
    assert set(build_args) == {
        "BOOLEY_BASE_CONTRACT",
        "BOOLEY_IMAGE_SCHEMA",
        "BOOLEY_IMAGE_INPUT_HASH",
    }
    assert "--provenance=false" in build
    assert build_args["BOOLEY_BASE_CONTRACT"] == contract
    assert build_args["BOOLEY_IMAGE_SCHEMA"] == "1"
    assert build_args["BOOLEY_IMAGE_INPUT_HASH"] == expected_hash
    assert image_id == docker.images[owner.REFERENCE]["Id"]
    assert (image_id != current["Id"]) is (case != "missing")  # the empty store restarts its IDs


def test_acquire_reuses_current_base_without_docker_changes(fake, current) -> None:
    docker = fake(images={owner.REFERENCE: current})

    assert owner.acquire(ROOT) == current["Id"]
    assert docker.calls == [["image", "inspect", owner.REFERENCE, "--format", "{{json .}}"]]


@pytest.mark.parametrize("case", ["build fails", "no image", "CLI missing", "capacity"])
def test_acquire_build_failures(fake, monkeypatch, case) -> None:
    replies = {
        "build fails": {"build": (1, "boom")},
        "no image": {"build": (0, "")},
        "CLI missing": {},
        "capacity": {"info": (1, "daemon down")},
    }[case]
    if case == "capacity":
        monkeypatch.delenv(SKIP_PREFLIGHT)
    fake(replies, remove_after="image" if case == "CLI missing" else "")

    if case == "no image":
        with pytest.raises(RuntimeError, match="incomplete provenance"):
            owner.acquire(ROOT)
    elif case == "capacity":
        with pytest.raises(
            DockerCapacityError, match="could not query Docker storage root"
        ) as caught:
            owner.acquire(ROOT)
        assert "BOOLEY_SKIP_IMAGE_DISK_PREFLIGHT=1" in str(caught.value)
    else:
        with pytest.raises(owner.RuntimeBaseBuildError) as caught:
            owner.acquire(ROOT)
        if case == "build fails":
            assert caught.value.result.returncode == 1
        else:
            assert caught.value.result is None
            assert isinstance(caught.value.__cause__, FileNotFoundError)


@pytest.mark.parametrize("detail", ["Cannot connect to Docker daemon", "permission denied", ""])
def test_acquire_preserves_inspect_failure_before_build(fake, detail) -> None:
    docker = fake({"image": (1, detail)})

    with pytest.raises(RuntimeError, match="cannot inspect Docker image") as caught:
        owner.acquire(ROOT)

    assert owner.REFERENCE in str(caught.value)
    assert (detail or "Docker exited 1") in str(caught.value)
    assert not _builds(docker)


@pytest.mark.parametrize(
    "body",
    [
        "not JSON",
        "[]",
        "{}",
        "null",
        '[{"Id": "base"}, {"Id": "other"}]',
        '{"Config": {}, "RootFS": {"Layers": []}}',
        '{"Id": "base", "Config": {"Labels": []}, "RootFS": {"Layers": []}}',
        '{"Id": "base", "Config": {"Labels": {"role": 42}}, "RootFS": {"Layers": []}}',
        '{"Id": "base", "Config": {}, "RootFS": null}',
        '{"Id": "base", "Config": {}, "RootFS": {"Layers": [42]}}',
    ],
)
def test_acquire_controls_malformed_inspect_metadata_before_build(fake, body) -> None:
    docker = fake({"image": (0, body)})

    with pytest.raises(RuntimeError, match="cannot inspect Docker image"):
        owner.acquire(ROOT)

    assert not _builds(docker)


@pytest.mark.parametrize("case", ["ok", "failure"])
def test_cli_reports_acquisition_result(fake, monkeypatch, capsys, case) -> None:
    replies = {"ok": {}, "failure": {"image": (1, "Cannot connect to the Docker daemon")}}[case]
    fake(replies)
    monkeypatch.setattr(sys, "argv", ["owner", "--repo", str(ROOT)])

    status = owner.main()

    error = capsys.readouterr().err
    assert status == (0 if case == "ok" else 2)
    assert ("Bootstrap runtime-base acquisition failed: " in error) is (case != "ok")
    assert "Traceback" not in error


@pytest.mark.parametrize(
    ("free_gib", "refused"), [(39, True), (40, False)], ids=["below 40 GiB", "at 40 GiB"]
)
def test_acquire_checks_required_capacity_floor(
    fake, tmp_path, monkeypatch, free_gib, refused
) -> None:
    monkeypatch.delenv(SKIP_PREFLIGHT)
    monkeypatch.setattr(
        "shutil.disk_usage", lambda _path: SimpleNamespace(total=0, used=0, free=free_gib * GIB)
    )
    fake({"info": (0, json.dumps({"DockerRootDir": str(tmp_path)}))})

    if refused:
        with pytest.raises(DockerCapacityError, match=r"40\.0 GiB required"):
            owner.acquire(ROOT, required_gib=40)
    else:
        owner.acquire(ROOT, required_gib=40)

    if refused:
        monkeypatch.setattr(
            "shutil.disk_usage", lambda _path: SimpleNamespace(total=0, used=0, free=34 * GIB)
        )
        with pytest.raises(DockerCapacityError, match=r"35\.0 GiB required"):
            owner.acquire(ROOT)
    else:
        monkeypatch.setattr(
            "shutil.disk_usage", lambda _path: SimpleNamespace(total=0, used=0, free=10 * GIB)
        )
        monkeypatch.setattr(
            sys, "argv", ["owner", "--repo", str(ROOT), "--refresh", "--required-gib", "10"]
        )
        assert owner.main() == 0
        monkeypatch.setattr(
            "shutil.disk_usage", lambda _path: SimpleNamespace(total=0, used=0, free=9 * GIB)
        )
        assert owner.main() == 2
        monkeypatch.setattr(sys, "argv", ["owner", "--repo", str(ROOT), "--plan-file", "p.json"])
        with pytest.raises(SystemExit) as caught:
            owner.main()
        assert caught.value.code == 2


def test_bootstrap_and_maintenance_paths_build_the_same_base(fake, monkeypatch) -> None:
    docker = fake()

    class Clock(datetime):  # boundary: the wall clock
        moment = datetime(2026, 1, 1, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.moment

    monkeypatch.setattr(timefmt, "datetime", Clock)
    owner.acquire(ROOT, rebuild=True)  # the call Host Bootstrap makes
    Clock.moment = datetime(2027, 6, 7, 8, 9, 10, tzinfo=UTC)
    monkeypatch.setattr(sys, "argv", ["owner", "--repo", str(ROOT), "--refresh"])
    assert owner.main() == 0

    bootstrap, maintenance = _builds(docker)
    assert bootstrap == maintenance


def test_build_timeout_reads_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOLEY_IMAGE_BUILD_TIMEOUT", "321")
    assert owner.build_timeout() == 321


def test_owner_cli_imports_with_only_standard_library():
    result = run_bounded_child(
        [sys.executable, "-S", "-m", "booley.runtime.images.host_base_acquisition", "--help"],
        env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
    )
    assert result.returncode == 0, result.stderr
    assert "--refresh" in result.stdout
