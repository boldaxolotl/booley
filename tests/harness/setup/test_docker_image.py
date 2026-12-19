"""Tests for the Sandbox Image build behind the lifecycle's Host Bootstrap build port.

The build runs against the shared fakes of its two command boundaries, the Docker CLI
and the wheel build (``tests/fake_docker_executable.py``, ``tests/wheel_build_fake.py``),
so the real fingerprints, labels, capacity plan, runtime-base acquisition and build runner
execute. The setup module's own helpers (build scripts) are tested here too.
"""

from __future__ import annotations

import functools
import re
import secrets
import shutil
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import booley
from booley.harness import image_lifecycle as harness_lifecycle
from booley.harness import init_cmd
from booley.harness.setup import docker_image as init_docker_image
from booley.runtime.images import build_execution, project_image
from booley.runtime.images import host_base_acquisition as owner
from booley.runtime.images import image_lifecycle as runtime_lifecycle
from booley.runtime.images.build_stamp import resolve_wheel_source_fingerprint
from booley.runtime.images.docker_build import DockerBuildResult
from booley.runtime.images.docker_capacity import SKIP_PREFLIGHT_ENV, DockerCapacityError
from booley.runtime.images.image_contract import LABEL_IMAGE_PARENT_ID
from booley.runtime.images.image_lifecycle import (
    BASE_IMAGE,
    ArtifactPolicy,
    ImageLifecycleError,
    ImageNode,
    ImageRole,
    Intent,
    LifecycleResult,
    ProjectImageScope,
    Status,
)
from booley.runtime.images.image_provenance import (
    LABEL_WHEEL_SHA256,
    LABEL_WHEEL_SOURCE_FINGERPRINT,
)
from booley.runtime.images.packaged_docs import SHIPPED_DOCS
from booley.runtime.version_attribution import VersionAttribution, VersionOrigin
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.subprocess_budget import run_bounded_child
from tests.wheel_build_fake import WheelBuild, install_wheel_build

VERSION = "0.2.6"
SANDBOX = init_docker_image.DOCKER_IMAGE
BASE = init_docker_image.LOCAL_RUNTIME_BASE_IMAGE
WHEEL_SOURCE = LABEL_WHEEL_SOURCE_FINGERPRINT

#: The tracked files the local build reads; the wheel step writes to its checkout, so the
#: tests build in a copy of these, never in the live repository.
_CHECKOUT_FILES = (
    ".dockerignore",
    "VERSION",
    "CHANGELOG.md",
    "pyproject.toml",
    "src/booley/data/docker",
    "src/booley/data/edalize/verible.py",
    "src/booley/runtime/images/docker_base_contract.py",
    "crates/bwave/Cargo.toml",
    "crates/bwave/Cargo.lock",
    "crates/bwave/src",
    "crates/bwave/schema",
    "crates/bwave/docs",
    "crates/bwave/vendor",
    ".github/scripts/validate_installed_artifact.py",
    *SHIPPED_DOCS,
)


@pytest.fixture
def wheel(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> WheelBuild:
    return install_wheel_build(tmp_path_factory.mktemp("wheel"), monkeypatch)


@pytest.fixture
def docker(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch, wheel: WheelBuild
) -> FakeDocker:
    # The disk preflight is the build runner's subject (tests/runtime/test_docker_build.py).
    monkeypatch.setenv(SKIP_PREFLIGHT_ENV, "1")
    return install_fake_docker(tmp_path_factory.mktemp("docker"), monkeypatch, {}, images={})


@pytest.fixture(scope="session")
def _checkout_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    repo = Path(__file__).resolve().parents[3]
    listed = run_bounded_child(
        ["git", "ls-files", "-z", "--", *_CHECKOUT_FILES], cwd=repo, check=True
    ).stdout
    template = tmp_path_factory.mktemp("checkout-template")
    for name in filter(None, listed.split("\0")):
        (template / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repo / name, template / name)
    return template


@pytest.fixture
def source_checkout(
    _checkout_template: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """A plain copy of the files the local build reads, safe for the wheel step to write to."""
    root = tmp_path / "checkout"
    shutil.copytree(_checkout_template, root)
    # No enclosing repository may supply a source revision to a copy that has none.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    return root


def _host_pull(monkeypatch: pytest.MonkeyPatch, root: Path) -> str | None:
    """Pull the published image of the Booley tree at *root* through the Host Bootstrap port."""
    monkeypatch.setattr(
        booley,
        "version_attribution",
        VersionAttribution(version=VERSION, origin=VersionOrigin.SOURCE, source_root=root),
    )
    node = ImageNode(
        BASE_IMAGE,
        root / "Dockerfile",
        version=VERSION,
        role=ImageRole.WHEEL_OVERLAY,
        acquisition_policy=ArtifactPolicy.VERIFIED_RELEASE_ONLY,
    )
    # The pull deadline's public path needs an official-release install, so reach its adapter.
    adapter = build_execution._transaction_build_adapter(
        None,
        runtime_lifecycle.docker_adapter(),
        verbose=False,
        reporter=harness_lifecycle._HARNESS_REPORTER,
    )
    return adapter.prepare(node, parent_reference=None, iidfile=root / "iid")


def _use_checkout(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Make the source checkout copy at *root* the Booley tree the host plan reads."""
    data = root / "src" / "booley" / "data" / "docker"
    monkeypatch.setattr(runtime_lifecycle, "docker_data_dir", lambda: data)
    monkeypatch.setattr(
        booley,
        "version_attribution",
        VersionAttribution(version=VERSION, origin=VersionOrigin.SOURCE, source_root=root),
    )


def _host_build(
    monkeypatch: pytest.MonkeyPatch, root: Path, *, verbose: bool = False, force: bool = False
) -> LifecycleResult:
    """Build the Sandbox Image of the Booley tree at *root* through Host Bootstrap."""
    requested = verbose
    _use_checkout(monkeypatch, root)
    build_image = build_execution._docker_build_image

    def spy(spec: object, *, verbose: bool, reporter: object = None) -> int:
        assert verbose is requested
        return build_image(spec, verbose=verbose, reporter=reporter)

    # private: the spy passes every build through; it shows Bootstrap's verbosity reaches
    # the Docker build with no initialization context to carry it.
    monkeypatch.setattr(  # boundary: the Docker build
        build_execution, "_docker_build_image", spy
    )
    return harness_lifecycle.reconcile(Intent.REFRESH if force else Intent.ENSURE, verbose=verbose)


def _failure(call: Callable[[], object]) -> str | None:
    """The lifecycle error text *call* raises, or ``None`` when it completes."""
    try:
        call()
    except ImageLifecycleError as error:
        return str(error)
    return None


def _put_image(docker: FakeDocker, name: str, labels: dict[str, str]) -> None:
    """Put an image under *name* with a fresh Id."""
    docker.images[name] = {"Id": f"sha256:{secrets.token_hex(32)}", "Labels": labels}


def _count(docker: FakeDocker, *prefix: str) -> int:
    return sum(call[: len(prefix)] == list(prefix) for call in docker.calls)


def _build_tags(docker: FakeDocker, since: int = 0) -> list[str]:
    return [
        call[call.index("-t") + 1] if "-t" in call else "<staged>"
        for call in docker.calls[since:]
        if call[0] == "build"
    ]


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        pytest.param(
            {"labels": (("io.booley.wheel.sha256", "f" * 64),)},
            [["--label", "io.booley.wheel.sha256=" + "f" * 64]],
            id="extra-labels",
        ),
        pytest.param(
            {"build_contexts": (("booley-runtime-base", "docker-image://base-image"),)},
            [["--build-context", "booley-runtime-base=docker-image://base-image"]],
            id="build-contexts",
        ),
        pytest.param({"network": "none"}, [["--network", "none"]], id="layout"),
        pytest.param({}, [["--iidfile", "staged.iid"]], id="staged-untagged"),
        pytest.param(
            {"metadata_file": Path("staged.metadata.json")},
            [["--iidfile", "staged.iid"], ["--metadata-file", "staged.metadata.json"]],
            id="metadata-file",
        ),
    ],
)
def test_build_command_carries_provenance_labels_and_contexts(tmp_path, fields, expected) -> None:
    fields = {"image": "project-image", **fields}
    # private: the command is built from the spec directly; each field comes from a plan node.
    spec = build_execution._DockerBuildSpec(
        dockerfile=tmp_path / "Dockerfile",
        context=tmp_path,
        exists=False,
        iidfile=Path("staged.iid"),
        **fields,
    )
    command = build_execution._docker_build_command(spec)
    assert "-t" not in command

    pairs = [command[i : i + 2] for i in range(len(command) - 1)]
    for fragment in expected:
        assert fragment in pairs
    assert command[:3] == ["docker", "build", "--provenance=false"]


def test_expected_version_falls_back_to_the_distribution_version(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(booley, "__version__", "9.9.9")

    assert build_execution._expected_version(tmp_path) == "9.9.9"


def test_staged_pull_leaves_canonical_adoption_to_lifecycle(tmp_path, monkeypatch, docker) -> None:
    pulled = _host_pull(monkeypatch, tmp_path)

    assert pulled == init_docker_image.remote_tag(BASE_IMAGE, VERSION)
    assert _count(docker, "pull") == 1
    assert _count(docker, "tag") == 0


@pytest.mark.parametrize(
    ("df", "present", "absent"),
    [
        pytest.param(
            "Images\t2GB\t1GB\nBuild Cache\t29.3GB\t29.3GB\n",
            (
                "docker build cache: 29.3GB",
                "(29.3GB reclaimable)",
                "docker builder prune",
                "evict layers",
            ),
            (),
            id="large",
        ),
        pytest.param("Build Cache\t10GiB\t1GiB\n", ("docker builder prune",), (), id="gibibytes"),
        pytest.param(
            "Build Cache\t512MB\t0B\n", ("docker build cache: 512MB",), ("prune",), id="megabytes"
        ),
        pytest.param("Build Cache\t2TB\t0B\n", ("docker builder prune",), (), id="terabytes"),
        pytest.param(
            "Build Cache\t9.9GB\t0B\n", ("docker build cache: 9.9GB",), ("prune",), id="below"
        ),
        pytest.param("Build Cache\t10GB\t0B\n", ("docker builder prune",), (), id="threshold"),
        pytest.param(
            "Build Cache\t10000000kB\t0B\n", ("docker builder prune",), (), id="kilobytes"
        ),
        pytest.param("Build Cache\t9000000kB\t0B\n", (), ("prune",), id="kilobytes-below"),
        pytest.param("Build Cache\t10000000000B\t0B\n", ("docker builder prune",), (), id="bytes"),
        pytest.param(
            "Build Cache\tN/A\tN/A\n", ("docker build cache: N/A",), ("prune",), id="unparseable"
        ),
        pytest.param(None, (), ("docker build cache",), id="docker-fails"),
    ],
)
def test_built_image_reports_build_cache(
    source_checkout, monkeypatch, capsys, docker, df, present, absent
) -> None:
    docker.answer("system", "df", code=int(df is None), stdout=df or "")

    _host_build(monkeypatch, source_checkout)

    output = capsys.readouterr().out
    assert all(fragment in output for fragment in present)
    assert not any(fragment in output for fragment in absent)


_Hold = tuple[tuple[str, ...], Callable]  # the words of the held call, the edit


def _edit_during(docker: FakeDocker, hold: _Hold, step: Callable) -> object:
    """Run *step* in a worker and apply the edit while the call holding the words is held."""
    words, edit = hold
    docker.pause_after(*words)
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(step)
        docker.wait_until_paused()
        edit(docker)
        docker.resume()
        return running.result()


SUBSTRATE = runtime_lifecycle.STANDARD_SUBSTRATE_IMAGE


def _parent_id(docker: FakeDocker, reference: str) -> str:
    return docker.images[reference]["Labels"][LABEL_IMAGE_PARENT_ID]


@pytest.mark.parametrize("store", ["classic", "containerd"])
def test_local_bootstrap_builds_booley_sandbox_on_the_host_standard_substrate(
    source_checkout, monkeypatch, docker, store
) -> None:
    docker.containerd_store = store == "containerd"
    _host_build(monkeypatch, source_checkout)

    assert _parent_id(docker, SANDBOX) == docker.images[SUBSTRATE]["Id"]
    assert _parent_id(docker, SUBSTRATE) == docker.images[BASE]["Id"]
    labels = docker.images[SANDBOX]["Labels"]
    assert labels[WHEEL_SOURCE] == resolve_wheel_source_fingerprint(source_checkout)
    assert labels[LABEL_WHEEL_SHA256]
    assert not [name for name in docker.images if name.startswith("booley-lifecycle-")]
    substrate, overlay = [call for call in docker.calls if call[0] == "build"][1:]
    for call in (substrate, overlay):
        assert "--iidfile" in call and "--metadata-file" in call and "-t" not in call
    assert any(
        word.startswith("booley-substrate=docker-image://booley-lifecycle-")
        and word.endswith(":parent")
        for word in overlay
    )
    tagged = {call[-1] for call in docker.calls if call[0] == "tag"}
    assert {tag for tag in tagged if not tag.endswith(":parent")} <= {BASE, SUBSTRATE, SANDBOX}
    if store == "containerd":
        inspected = [
            call[2] for call in docker.calls if call[:2] == ["image", "inspect"] and len(call) > 2
        ]
        assert any(ref.startswith("sha256:c") for ref in inspected)


def _stale_previous_host_path_image(docker: FakeDocker) -> None:
    """A pre-schema-1 ``booley-sandbox`` lacking schema-1 provenance labels."""
    _put_image(docker, SANDBOX, {"org.opencontainers.image.version": "0.5.0"})


@pytest.mark.parametrize(
    ("start", "expected", "floor"),
    [
        pytest.param("empty", {BASE, SUBSTRATE, SANDBOX}, 35, id="empty"),
        pytest.param("bootstrapped", set(), None, id="bootstrapped"),
        pytest.param("previous-host-path", {SUBSTRATE, SANDBOX}, 10, id="previous-host-path"),
    ],
)
def test_bootstrap_check_predicts_the_run_and_a_rerun_builds_nothing(
    source_checkout, monkeypatch, docker, start, expected, floor
) -> None:
    if start == "bootstrapped":
        _host_build(monkeypatch, source_checkout)
    if start == "previous-host-path":
        owner.acquire(source_checkout, verbose=False)
        _stale_previous_host_path_image(docker)
    _use_checkout(monkeypatch, source_checkout)
    first = len(docker.calls)

    checked = harness_lifecycle.reconcile(Intent.CHECK)
    predicted = {item.message.split(": ", 1)[0] for item in checked.diagnostics}
    required = harness_lifecycle.host_required_capacity_gib(Intent.ENSURE)
    ran = _host_build(monkeypatch, source_checkout)

    assert required == floor
    assert predicted == set(ran.changed_images) == expected
    assert (BASE in _build_tags(docker, first)) is (BASE in expected)
    calls = len(docker.calls)
    assert harness_lifecycle.reconcile(Intent.CHECK).status is Status.CURRENT
    assert _host_build(monkeypatch, source_checkout).status is Status.CURRENT
    assert not [call for call in docker.calls[calls:] if call[0] in {"build", "tag"}]


def test_forced_bootstrap_rebuilds_every_host_image_and_an_unforced_one_builds_nothing(
    source_checkout, monkeypatch, docker
) -> None:
    _host_build(monkeypatch, source_checkout)
    first = len(docker.calls)

    _host_build(monkeypatch, source_checkout)
    assert not _build_tags(docker, first)

    _host_build(monkeypatch, source_checkout, force=True)
    tags = _build_tags(docker, first)
    assert len(tags) == 3
    assert BASE in tags


@pytest.mark.parametrize("recipe", ["default", "manual-recipe"])
def test_project_after_bootstrap_builds_only_its_own_recipe(
    source_checkout, tmp_path, monkeypatch, docker, recipe
) -> None:
    _host_build(monkeypatch, source_checkout)
    project = tmp_path / "project"
    (project / ".booley" / "common" / "docker").mkdir(parents=True)
    (project / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (project / ".booley" / "config" / "booley.toml").write_bytes(b"[sandbox]\n")
    if recipe == "manual-recipe":
        (project / ".booley" / "common" / "docker" / "Dockerfile").write_bytes(
            b"FROM booley-sandbox\nRUN true\n"
        )
    host_id = docker.images[SANDBOX]["Id"]
    first = len(docker.calls)

    result = harness_lifecycle.reconcile_planned(ProjectImageScope(project), Intent.ENSURE)

    builds = [call for call in docker.calls[first:] if call[0] == "build"]
    own = docker.images[project_image.project_image_name(project)]
    if recipe == "default":
        assert not builds
        assert own["Id"] == host_id
    else:
        (build,) = builds
        assert build[build.index("-f") + 1] == str(
            project / ".booley" / "common" / "docker" / "Dockerfile"
        )
        assert any(word.startswith("booley-sandbox=docker-image://") for word in build), (
            "the recipe's FROM booley-sandbox resolves to the host image"
        )
        assert own["Labels"][LABEL_IMAGE_PARENT_ID] == host_id
    assert result.selected_id == own["Id"]


@pytest.mark.parametrize("recipe", ["manual-recipe", "requirements"])
def test_containerd_store_stages_project_images(
    source_checkout, tmp_path, monkeypatch, docker, recipe
) -> None:
    docker.containerd_store = True
    _host_build(monkeypatch, source_checkout)
    project = tmp_path / "project"
    (project / ".booley" / "common" / "docker").mkdir(parents=True)
    (project / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    manual = recipe == "manual-recipe"
    toml = b"[sandbox]\n" if manual else b'[sandbox]\npip_requirements = ["requirements.txt"]\n'
    (project / ".booley" / "config" / "booley.toml").write_bytes(toml)
    if manual:
        (project / ".booley" / "common" / "docker" / "Dockerfile").write_bytes(
            b"FROM booley-sandbox\nRUN true\n"
        )
    else:
        (project / "requirements.txt").write_bytes(b"cocotb==2.0.0\n")
    first = len(docker.calls)

    result = harness_lifecycle.reconcile_planned(ProjectImageScope(project), Intent.ENSURE)

    builds = [call for call in docker.calls[first:] if call[0] == "build"]
    assert builds and all(
        "--iidfile" in c and "--metadata-file" in c and "-t" not in c for c in builds
    )
    name = project_image.project_image_name(project)
    own = docker.images[name]
    assert result.selected_id == own["Id"]
    parent_ref = SANDBOX if manual else f"{name}-substrate"
    assert own["Labels"][LABEL_IMAGE_PARENT_ID] == docker.images[parent_ref]["Id"]
    assert not [tag for tag in docker.images if tag.startswith("booley-lifecycle-")]


@pytest.mark.parametrize(
    ("containerd", "match"),
    [
        pytest.param(
            True,
            r"neither --iidfile digest sha256:c[0-9a-f]{63} "
            r"nor build metadata manifest digest sha256:[0-9a-f]{64} is inspectable",
            id="containerd",
        ),
        pytest.param(False, r"build metadata reported the same digest", id="classic-same-digest"),
    ],
)
def test_staged_build_fails_cleanly_when_neither_digest_is_inspectable(
    source_checkout, monkeypatch, docker, containerd, match
) -> None:
    owner.acquire(source_checkout, verbose=False)
    docker.containerd_store = containerd
    docker.after_build = {"<output>": None}
    with pytest.raises(ImageLifecycleError, match=match):
        _host_build(monkeypatch, source_checkout)


_PYVER = f"{sys.version_info.major}.{sys.version_info.minor}"


@pytest.mark.parametrize(
    ("prepare", "detail", "present", "absent"),
    [
        pytest.param(
            # The CLI vanishes after capturing prior tags right before runtime-base acquisition.
            lambda docker, wheel, root: setattr(
                docker, "remove_after", f"image inspect {SANDBOX} --format {{{{json .Id}}}}"
            ),
            "No such file or directory",
            ("runtime-base acquisition failed:",),
            (),
            id="docker-cli-missing",
        ),
        pytest.param(
            lambda docker, wheel, root: docker.answer("build", BASE, code=1, stdout="boom\n"),
            "runtime-base build failed",
            ("stable runtime-base build failed", "boom"),
            (),
            id="runtime-base-exits-1",
        ),
        pytest.param(
            lambda docker, wheel, root: docker.answer(
                "build",
                str(root / "src/booley/data/docker/Dockerfile.wheel"),
                code=1,
                stdout="ERROR: checksum mismatch\n",
            ),
            "wheel-overlay build failed",
            ("ERROR: checksum mismatch",),
            (),
            id="candidate-exits-1",
        ),
        pytest.param(
            lambda docker, wheel, root: wheel.answer(
                1, stdout="* Creating isolated environment\nboom: real cause"
            ),
            "wheel build failed",
            ("boom: real cause",),
            (),
            id="wheel-reports-on-stdout",
        ),
        pytest.param(
            lambda docker, wheel, root: wheel.answer(1, stderr="stderr side of the story"),
            "wheel build failed",
            ("stderr side of the story",),
            (),
            id="wheel-reports-on-stderr",
        ),
        pytest.param(
            lambda docker, wheel, root: wheel.answer(
                1,
                stdout="* Creating isolated environment: venv+pip...\n"
                "The virtual environment was not created successfully because "
                "ensurepip is not available.",
            ),
            "wheel build failed",
            (f"apt install python{_PYVER}-venv", "--no-isolation"),
            (),
            id="wheel-ensurepip-missing",
        ),
        pytest.param(
            lambda docker, wheel, root: wheel.answer(1, stdout="No module named build"),
            "wheel build failed",
            ("pip install build",),
            (),
            id="wheel-build-module-missing",
        ),
        pytest.param(
            lambda docker, wheel, root: (root / SHIPPED_DOCS[0]).unlink(),
            "wheel build failed",
            (SHIPPED_DOCS[0],),
            ("pip install build",),
            id="shipped-doc-missing",
        ),
    ],
)
def test_local_build_reports_build_failures(
    source_checkout, monkeypatch, capsys, docker, wheel, prepare, detail, present, absent
) -> None:
    held = prepare(docker, wheel, source_checkout)
    step = functools.partial(_host_build, monkeypatch, source_checkout)

    failure = _failure(step if held is None else lambda: _edit_during(docker, held, step))

    output = capsys.readouterr().out
    assert failure is not None
    assert detail in failure
    # Each message and the retained Docker output are shown once.
    assert all(output.count(fragment) == 1 for fragment in present)
    assert not any(fragment in output for fragment in absent)


@pytest.mark.parametrize("capacity", [False, True], ids=["timeout", "capacity"])
def test_runtime_base_build_timeout_names_the_override(
    source_checkout, monkeypatch, capsys, docker, capacity: bool
) -> None:
    # A real build timeout needs a real wait, so ``acquire`` reports it directly. private: the
    # runtime-base report is reached only through the local build of a whole Sandbox Image.
    monkeypatch.delenv("BOOLEY_IMAGE_BUILD_TIMEOUT", raising=False)
    failure = owner.RuntimeBaseBuildError(
        "build failed", DockerBuildResult(None, timed_out=True, diagnostics=("slow",))
    )

    def acquire(*_args, **_kwargs):
        raise DockerCapacityError("capacity refused") if capacity else failure

    monkeypatch.setattr(owner, "acquire", acquire)

    expected = DockerCapacityError if capacity else ImageLifecycleError
    with pytest.raises(expected, match="capacity refused" if capacity else "build timed out"):
        _host_build(monkeypatch, source_checkout)

    output = capsys.readouterr().out
    if capacity:
        assert "runtime-base acquisition failed" not in output
        return
    assert (
        "docker build timed out after 2h 00m (override with BOOLEY_IMAGE_BUILD_TIMEOUT)" in output
    )
    assert "slow" in output


# ---------------------------------------------------------------------------
# build.sh Python-selection guard (source invariant)
# ---------------------------------------------------------------------------
# The guard picks an interpreter that ships the *pypa* `build` module. Its probe
# MUST run under the same `-P` isolation the wheel step uses: without it, `-c`
# puts the cwd on sys.path and the repo-root `build/` setuptools artifact dir (a
# bare namespace package) satisfies `import build`, so the probe green-lights a
# Python whose `-P -m build` then fails with "No module named build" — a stale
# wheel gets baked into the image. These are source invariants: cheap guards that
# fail loudly if the `-P` (or the freshness assertion) is ever dropped.

_BUILD_SH = Path(__file__).resolve().parents[3] / "src" / "booley" / "data" / "docker" / "build.sh"


def test_build_sh_probe_uses_dash_p_isolation() -> None:
    """The candidate-Python probe must use `-P`, matching the wheel invocation."""
    text = _BUILD_SH.read_text(encoding="utf-8")
    # The probe line runs each candidate against `import build` inside the loop.
    probe = next((l for l in text.splitlines() if "import build" in l and '"$cand"' in l), None)
    assert probe is not None, "guard probe line not found in build.sh"
    assert re.search(r'"\$cand"\s+-P\s+-c', probe), (
        f"probe must isolate with -P so the repo-root build/ dir cannot shadow "
        f"the pypa build module; got: {probe.strip()!r}"
    )


def test_build_sh_asserts_a_fresh_wheel() -> None:
    """A freshness check must guard against the docker COPY baking a stale wheel."""
    text = _BUILD_SH.read_text(encoding="utf-8")
    assert "-newer" in text and "booley_rtl-*.whl" in text, (
        "build.sh must assert the wheel was (re)written this run before the docker build COPYs it"
    )


def test_build_sh_removes_stale_staging_tree() -> None:
    """Deleted packages must not survive in setuptools' incremental build/lib."""
    text = _BUILD_SH.read_text(encoding="utf-8")
    assert 'rm -rf "$BOOLEY_ROOT/build"' in text


def test_manual_image_build_scripts_run_shared_capacity_preflight() -> None:
    """Every shipped manual Sandbox Image build must use the shared guard."""
    scripts = (_BUILD_SH, _BUILD_SH.with_name("build-riscv.sh"))
    for script in scripts:
        text = script.read_text(encoding="utf-8")
        assert "booley.runtime.images.docker_capacity" in text
        assert "run_docker_build " in text
        assert "--required-gib" in text
        assert "--plan-file" not in text
        assert "--current-index" not in text
        assert "BOOLEY_IMAGE_BUILD_PLAN" not in text


def _seed_riscv_script_tree(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    docker_dir = root / "src" / "booley" / "data" / "docker"
    docker_dir.mkdir(parents=True)
    for name in (
        "build.sh",
        "build-riscv.sh",
        "Dockerfile.base",
        "Dockerfile.substrate",
        "Dockerfile.wheel",
        "Dockerfile.riscv",
    ):
        source = _BUILD_SH.with_name(name)
        target = docker_dir / name
        target.write_bytes(source.read_bytes())
        target.chmod(0o755 if name.endswith(".sh") else 0o644)
    (root / "VERSION").write_text("0.0.0\n", encoding="utf-8")
    return docker_dir


_REAL_REPO = Path(__file__).resolve().parents[3]


def _fake_script_build_tools(
    tmp_path: Path, *, build_log: Path, capacity_log: Path, contract_log: Path, refuse_first: bool
) -> Path:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    fake_python = fake_bin / "python"
    exit_code = "9" if refuse_first else "0"
    wheel_fp = "f" * 64
    fake_python.write_text(
        f"""#!/bin/bash
set -e
case "$*" in
  *"import build"*|*"import booley.runtime.images.docker_capacity"*) exit 0 ;;
  *"sys.executable"*) echo "$0" ;;
  *"-m build"*)
    while [ "$#" -gt 0 ]; do
      if [ "$1" = "--outdir" ]; then shift; mkdir -p "$1"; touch -d '+2 seconds' "$1/booley_rtl-0.whl"; exit 0; fi
      shift
    done
    exit 2 ;;
  *"booley.runtime.images.docker_capacity"*|*"booley.runtime.images.host_base_acquisition"*)
    printf '%s\\n' "$*" >>"{capacity_log}"
    exit {exit_code} ;;
  *"booley.runtime.images.image_contract"*)
    printf '%s\\n' "$*" >>"{contract_log}"
    forwarded=()
    while [ "$#" -gt 0 ]; do
      if [ "$1" = "--repo" ]; then forwarded+=("--repo" "{_REAL_REPO}"); shift 2; continue; fi
      forwarded+=("$1"); shift
    done
    PYTHONPATH="{_REAL_REPO}/src" exec "{sys.executable}" "${{forwarded[@]}}" ;;
  *"resolve_wheel_source_fingerprint"*) echo "{wheel_fp}" ;;
  *) echo fingerprint ;;
esac
""",
        encoding="utf-8",
        newline="\n",
    )
    fake_python.chmod(0o755)
    fake_docker = fake_bin / "docker"
    base_id, std_id, riscv_id = f"sha256:{'1' * 64}", f"sha256:{'2' * 64}", f"sha256:{'3' * 64}"
    fake_docker.write_text(
        f"""#!/bin/bash
printf '%s\\n' "$*" >>"{build_log}"
if [ "$1" = "image" ] && [ "$2" = "inspect" ]; then
  case "$*" in
    *"Labels"*) echo "fingerprint" ;;
    *"booley-runtime-base:local"*) echo "{base_id}" ;;
    *"booley-sandbox-standard-substrate:local"*) echo "{std_id}" ;;
    *"booley-sandbox-riscv-substrate:local"*) echo "{riscv_id}" ;;
    *) echo "{base_id}" ;;
  esac
fi
exit 0
""",
        encoding="utf-8",
        newline="\n",
    )
    fake_docker.chmod(0o755)
    return fake_bin


def _assert_script_schema_v1_builds(
    build_lines: list[str], contract_log: Path, script_name: str
) -> None:
    hex64 = r"[0-9a-f]{64}"
    for line in build_lines:
        assert "--build-arg BOOLEY_IMAGE_SCHEMA=1" in line
        assert re.search(rf"--build-arg BOOLEY_IMAGE_INPUT_HASH={hex64}\b", line)
        assert re.search(rf"--build-arg BOOLEY_IMAGE_PARENT_ID=sha256:{hex64}\b", line)
        assert "--label io.booley.image.schema=1" in line
        assert re.search(rf"--label io\.booley\.image\.input-hash={hex64}\b", line)
        assert re.search(rf"--label io\.booley\.image\.parent-id=sha256:{hex64}\b", line)
        for retired in (
            "io.booley.provenance.schema",
            "io.booley.artifact.",
            "io.booley.build.",
            "io.booley.sandbox.selection-fingerprint",
        ):
            assert retired not in line, f"retired v3 label {retired!r} still in: {line}"
        if "Dockerfile.wheel" in line:
            assert f"--build-arg BOOLEY_WHEEL_SOURCE_FINGERPRINT={'f' * 64}" in line
    contract_calls = contract_log.read_text(encoding="utf-8").splitlines()
    expected_layers = ["--layer standard-substrate", "--layer wheel-overlay --flavor standard"]
    if script_name == "build-riscv.sh":
        expected_layers += ["--layer riscv-substrate", "--layer wheel-overlay --flavor riscv"]
    assert len(contract_calls) == len(expected_layers)
    for call, fragment in zip(contract_calls, expected_layers, strict=True):
        assert fragment in call


@pytest.mark.docker_cli
@pytest.mark.parametrize(
    ("script_name", "expected_upfront", "expected_inner"),
    [("build.sh", "40", 3), ("build-riscv.sh", "47", 5)],
)
def test_build_scripts_enforce_capacity_floors_and_cli_args(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script_name: str,
    expected_upfront: str,
    expected_inner: int,
) -> None:
    docker_dir = _seed_riscv_script_tree(tmp_path)
    refuse_dir = tmp_path / "refuse"
    refuse_build_log, refuse_cap_log = refuse_dir / "docker.log", refuse_dir / "capacity.log"
    refuse_bin = _fake_script_build_tools(
        refuse_dir,
        build_log=refuse_build_log,
        capacity_log=refuse_cap_log,
        contract_log=refuse_dir / "contract.log",
        refuse_first=True,
    )
    monkeypatch.setenv("PYTHON", str(refuse_bin / "python"))
    monkeypatch.setenv("PATH", f"{refuse_bin}:/usr/bin:/bin")

    refused = run_bounded_child([str(docker_dir / script_name)])

    assert refused.returncode == 9 and not refuse_build_log.exists()
    assert (
        f"--required-gib {expected_upfront}"
        in refuse_cap_log.read_text(encoding="utf-8").splitlines()[0]
    )

    pass_dir = tmp_path / "pass"
    pass_build_log, pass_cap_log, pass_contract_log = (
        pass_dir / "docker.log",
        pass_dir / "capacity.log",
        pass_dir / "contract.log",
    )
    pass_bin = _fake_script_build_tools(
        pass_dir,
        build_log=pass_build_log,
        capacity_log=pass_cap_log,
        contract_log=pass_contract_log,
        refuse_first=False,
    )
    monkeypatch.setenv("PYTHON", str(pass_bin / "python"))
    monkeypatch.setenv("PATH", f"{pass_bin}:/usr/bin:/bin")

    passed = run_bounded_child([str(docker_dir / script_name), "--refresh-base", "--no-cache"])

    assert passed.returncode == 0, passed.stderr
    cap_lines = pass_cap_log.read_text(encoding="utf-8").splitlines()
    assert (
        len(cap_lines) == 1 + expected_inner
        and f"--required-gib {expected_upfront}" in cap_lines[0]
    )
    assert all("--required-gib 10" in line for line in cap_lines[1:])
    assert any("host_base_acquisition" in line and "--refresh" in line for line in cap_lines[1:])
    build_lines = [
        line
        for line in pass_build_log.read_text(encoding="utf-8").splitlines()
        if line.startswith("build ")
    ]
    assert build_lines and all(
        "--no-cache" in line and "--refresh-base" not in line for line in build_lines
    )
    _assert_script_schema_v1_builds(build_lines, pass_contract_log, script_name)


# ---------------------------------------------------------------------------
# Step-number drift in comments (fpu F-12)
# ---------------------------------------------------------------------------
# Banner numbers are allocated at print time from the steps that actually run
# (InitContext.step_banner), so a hardcoded "Step 9b" in a section comment goes
# stale the moment a step is added, skipped, or retired. Steps are named by
# their record key instead.

_INIT_MODULES = ("init_cmd.py", "setup/docker_image.py", "setup/git_repo_policy.py")


def test_init_sources_carry_no_hardcoded_step_numbers() -> None:
    src = Path(init_cmd.__file__).parent
    offenders = []
    for name in _INIT_MODULES:
        for lineno, line in enumerate(
            src.joinpath(name).read_text(encoding="utf-8").splitlines(), 1
        ):
            # `Step 0`-`Step 4` are the booley-setup skill's own steps (a real,
            # user-facing numbering) — only init's internal numbering drifts.
            for m in re.finditer(r"Step (\d+)([a-z]?)", line):
                if int(m.group(1)) > 4 or m.group(2):
                    offenders.append(f"{name}:{lineno}: {line.strip()}")
    assert not offenders, "hardcoded init step numbers drift (F-12):\n" + "\n".join(offenders)


@pytest.mark.parametrize("raises", [False, True])
def test_build_timeout_uses_human_duration(monkeypatch, tmp_path, capsys, raises):
    # A 3661 s timeout renders as ``1h 01m``; no real wait can reach it, so the runner is
    # replaced. private: the build step is reached only through a whole local build.
    def build(*_a, **_k):
        if raises:
            raise subprocess.TimeoutExpired("docker build", 3661)
        return DockerBuildResult(None, timed_out=True, diagnostics=("last build output",))

    monkeypatch.setenv("BOOLEY_IMAGE_BUILD_TIMEOUT", "3661")
    monkeypatch.setattr(  # boundary: the Docker build runner
        build_execution, "run_docker_build", build
    )
    spec = build_execution._DockerBuildSpec(
        dockerfile=tmp_path / "Dockerfile",
        context=tmp_path,
        exists=False,
        iidfile=tmp_path / "iid",
    )
    with pytest.raises(ImageLifecycleError, match="build timed out"):
        build_execution._docker_build_image(
            spec, verbose=False, reporter=harness_lifecycle._HARNESS_REPORTER
        )
    output = capsys.readouterr().out
    assert "timed out after 1h 01m" in output
    assert ("last build output" in output) is not raises
