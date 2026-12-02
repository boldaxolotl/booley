"""Tests for the Sandbox Image build behind the lifecycle's Host Bootstrap build port.

The build runs against the shared fakes of its two command boundaries, the Docker CLI
and the wheel build (``tests/fake_docker_executable.py``, ``tests/wheel_build_fake.py``),
so the real fingerprints, labels, capacity plan, runtime-base acquisition and build runner
execute. The setup module's own helpers (staleness verdict, build scripts) are tested here too.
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
from datetime import UTC, datetime
from pathlib import Path

import pytest

import booley
from booley.harness import image_lifecycle as harness_lifecycle
from booley.harness import init_cmd
from booley.harness.setup import docker_image as init_docker_image
from booley.runtime import host_base_acquisition as owner
from booley.runtime import timefmt
from booley.runtime.build_stamp import (
    resolve_payload_fingerprint,
    resolve_wheel_source_fingerprint,
)
from booley.runtime.docker_build import DockerBuildResult
from booley.runtime.docker_capacity import SKIP_PREFLIGHT_ENV
from booley.runtime.image_lifecycle import (
    BASE_IMAGE,
    ArtifactSource,
    BuildProvenance,
    ImageLifecycleError,
    ImageNode,
    PayloadProvenance,
)
from booley.runtime.image_provenance import (
    LABEL_PARENT_ARTIFACT,
    LABEL_PARENT_ARTIFACT_KIND,
    LABEL_WHEEL_SOURCE_FINGERPRINT,
    PARENT_ARTIFACT_LOCAL_IMAGE_ID,
)
from booley.runtime.packaged_docs import SHIPPED_DOCS
from booley.runtime.version_attribution import VersionAttribution, VersionOrigin
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.git_support import git, repository
from tests.subprocess_budget import run_bounded_child
from tests.wheel_build_fake import WheelBuild, install_wheel_build

VERSION = "0.2.6"
SANDBOX = init_docker_image.DOCKER_IMAGE
BASE = init_docker_image.LOCAL_RUNTIME_BASE_IMAGE
FINGERPRINT = init_docker_image.LABEL_FINGERPRINT
OCI_VERSION = init_docker_image.LABEL_VERSION
WHEEL_SOURCE = LABEL_WHEEL_SOURCE_FINGERPRINT
#: Label placeholders that resolve to the checkout's own current fingerprints.
CURRENT = "<current>"
CURRENT_WHEEL = "<current-wheel>"

#: The tracked files the local build reads; the wheel step writes to its checkout, so the
#: tests build in a copy of these, never in the live repository.
_CHECKOUT_FILES = (
    ".dockerignore",
    "VERSION",
    "CHANGELOG.md",
    "pyproject.toml",
    "src/booley/data/docker",
    "src/booley/data/edalize/verible.py",
    "src/booley/runtime/docker_base_contract.py",
    "crates/bwave/Cargo.toml",
    "crates/bwave/Cargo.lock",
    "crates/bwave/src",
    "crates/bwave/schema",
    "crates/bwave/docs",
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


def _seed_source(root: Path) -> None:
    """Minimal checkout the payload fingerprint hashes (no Dockerfile: a build stops early)."""
    pkg = root / "src" / "booley"
    pkg.mkdir(parents=True)
    (pkg / "incontainer_register.py").write_text("x = 1\n", encoding="utf-8")
    (root / ".dockerignore").write_text(".git\n", encoding="utf-8")
    (root / "pyproject.toml").write_text("[project]\nname='booley'\n", encoding="utf-8")
    (root / "VERSION").write_text(f"{VERSION}\n", encoding="utf-8")
    bwave = root / "crates" / "bwave"
    (bwave / "src").mkdir(parents=True)
    (bwave / "src" / "main.rs").write_text("fn main() {}\n", encoding="utf-8")
    (bwave / "Cargo.toml").write_text("[package]\n", encoding="utf-8")


def _point_at(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Make *root* the Booley tree the step inspects; the install location is the host's."""
    monkeypatch.setattr(
        init_docker_image, "docker_data_dir", lambda: root / "src" / "booley" / "data" / "docker"
    )


def _host_build(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    *,
    verbose: bool = False,
    force: bool = False,
    source: ArtifactSource = ArtifactSource.LOCAL_BUILD,
) -> str | None:
    """Build the Sandbox Image of the Booley tree at *root* through the Host Bootstrap port."""
    requested = verbose
    monkeypatch.setattr(
        harness_lifecycle, "docker_data_dir", lambda: root / "src" / "booley" / "data" / "docker"
    )
    monkeypatch.setattr(
        booley,
        "version_attribution",
        VersionAttribution(version=VERSION, origin=VersionOrigin.SOURCE, source_root=root),
    )
    node = ImageNode(
        BASE_IMAGE,
        root / "Dockerfile",
        PayloadProvenance("1", VERSION, "payload"),
        BuildProvenance("recipe", None),
    )
    adapter = harness_lifecycle._build_adapter(
        root, harness_lifecycle._docker_adapter(), verbose=verbose
    )
    build_image = harness_lifecycle._docker_build_image

    def spy(spec: object, *, verbose: bool) -> int:
        assert verbose is requested
        return build_image(spec, verbose=verbose)

    # private: the spy passes every build through; it shows the adapter's verbosity reaches
    # the Docker build with no initialization context to carry it.
    monkeypatch.setattr(  # boundary: the Docker build
        harness_lifecycle, "_docker_build_image", spy
    )
    return adapter.build(node, force=force, source=source)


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


def _add_image(docker: FakeDocker, name: str, root: Path, labels: dict[str, str]) -> None:
    """Add an image whose ``CURRENT`` and ``CURRENT_WHEEL`` labels name *root*'s fingerprints."""
    current = {
        CURRENT: resolve_payload_fingerprint(root),
        CURRENT_WHEEL: resolve_wheel_source_fingerprint(root),
    }
    _put_image(docker, name, {k: current.get(v, v) or "" for k, v in labels.items()})


def _count(docker: FakeDocker, *prefix: str) -> int:
    return sum(call[: len(prefix)] == list(prefix) for call in docker.calls)


def _build_tags(docker: FakeDocker, since: int = 0) -> list[str]:
    return [call[call.index("-t") + 1] for call in docker.calls[since:] if call[0] == "build"]


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        pytest.param(
            {"parent_artifact": "sha256:" + "a" * 64},
            [
                ["--label", f"{LABEL_PARENT_ARTIFACT_KIND}={PARENT_ARTIFACT_LOCAL_IMAGE_ID}"],
                ["--label", f"{LABEL_PARENT_ARTIFACT}=sha256:{'a' * 64}"],
            ],
            id="parent-labels",
        ),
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
        pytest.param(
            {"image": SANDBOX},
            [
                ["--build-arg", "BOOLEY_SOURCE_REVISION={revision}"],
                ["--build-arg", "BOOLEY_SOURCE_UPDATED_AT=2026-08-10T10:00:00+02:00"],
                ["--build-arg", "BOOLEY_VERSION={version}"],
                ["--build-arg", "BOOLEY_PAYLOAD_FINGERPRINT={payload}"],
            ],
            id="booley-sandbox-provenance",
        ),
    ],
)
def test_build_command_carries_provenance_labels_and_contexts(
    tmp_path, monkeypatch, fields, expected
) -> None:
    repo = repository(tmp_path / "repo")
    (repo / "VERSION").write_text("1.2.3\n", encoding="utf-8")
    (repo / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    git(repo, "add", ".")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-08-10T10:00:00+02:00")
    git(repo, "commit", "-q", "-m", "seed")
    facts = {
        "revision": git(repo, "rev-parse", "--short", "HEAD"),
        "version": "1.2.3",
        "payload": resolve_payload_fingerprint(repo),
    }
    fields = {"image": "project-image", **fields}
    # private: extra labels and a non-default image come only from Project image plans,
    # which no Host Bootstrap build reaches, so the command is built from the spec directly.
    spec = harness_lifecycle._DockerBuildSpec(
        dockerfile=repo / "Dockerfile", context=repo, exists=False, **fields
    )
    command = harness_lifecycle._docker_build_command(spec)

    pairs = [command[i : i + 2] for i in range(len(command) - 1)]
    for fragment in expected:
        assert [part.format(**facts) for part in fragment] in pairs
    assert command[:3] == ["docker", "build", "--provenance=false"]

    class Clock(datetime):  # boundary: the wall clock
        @classmethod
        def now(cls, tz=None):
            return datetime(2031, 5, 6, 7, 8, 9, tzinfo=UTC)

    monkeypatch.setattr(timefmt, "datetime", Clock)
    assert harness_lifecycle._docker_build_command(spec) == command


@pytest.mark.parametrize(
    ("checkout", "labels", "expected"),
    [
        pytest.param(False, {FINGERPRINT: "whatever"}, None, id="no-checkout"),
        pytest.param(True, {}, None, id="unlabeled"),
        pytest.param(True, {FINGERPRINT: ""}, None, id="empty-label"),
        pytest.param(True, None, None, id="image-absent"),
        pytest.param(True, {FINGERPRINT: "pulled:0.1.0"}, None, id="pulled"),
        pytest.param(True, {FINGERPRINT: CURRENT, OCI_VERSION: VERSION}, False, id="current"),
        pytest.param(True, {FINGERPRINT: CURRENT, OCI_VERSION: "0.1.0"}, True, id="old-version"),
        pytest.param(True, {FINGERPRINT: "other"}, True, id="drifted"),
        pytest.param(
            True, {FINGERPRINT: CURRENT, WHEEL_SOURCE: "b" * 64}, True, id="wheel-source-differs"
        ),
        pytest.param(
            True, {FINGERPRINT: "other", WHEEL_SOURCE: CURRENT_WHEEL}, False, id="wheel-matches"
        ),
    ],
)
def test_source_fingerprint_mismatch_verdicts(
    tmp_path, monkeypatch, docker, checkout, labels, expected
) -> None:
    if checkout:
        _seed_source(tmp_path)
    if labels is not None:
        _add_image(docker, "img", tmp_path, labels)
    _point_at(monkeypatch, tmp_path)

    assert init_docker_image.source_fingerprint_mismatch("img") is expected


@pytest.mark.parametrize(
    ("override", "warning"),
    [
        pytest.param(None, "", id="default"),
        pytest.param("1", "", id="override"),
        pytest.param("never", "invalid BOOLEY_IMAGE_PULL_TIMEOUT='never'", id="invalid"),
    ],
)
def test_registry_pull_timeout(tmp_path, monkeypatch, capsys, docker, override, warning) -> None:
    monkeypatch.delenv("BOOLEY_IMAGE_PULL_TIMEOUT", raising=False)
    if override is not None:
        monkeypatch.setenv("BOOLEY_IMAGE_PULL_TIMEOUT", override)
    if override != "1":  # the override case keeps the real default, so ignoring it hangs
        monkeypatch.setattr(  # boundary: the pull deadline; a 7200 s wait is out of reach
            harness_lifecycle, "DEFAULT_IMAGE_PULL_TIMEOUT_S", 1
        )
    docker.pause_after("pull")

    failure = _failure(
        lambda: _host_build(monkeypatch, tmp_path, source=ArtifactSource.VERIFIED_RELEASE_PULL)
    )
    docker.resume()

    output = capsys.readouterr().out
    assert failure is not None
    assert "could not pull" in failure
    assert "pull timed out after 1 seconds" in output
    assert "override with BOOLEY_IMAGE_PULL_TIMEOUT" in output
    assert warning in output


def test_expected_version_falls_back_to_the_distribution_version(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(booley, "__version__", "9.9.9")

    assert harness_lifecycle._expected_version(tmp_path) == "9.9.9"


def test_staged_pull_leaves_canonical_adoption_to_lifecycle(tmp_path, monkeypatch, docker) -> None:
    pulled = _host_build(monkeypatch, tmp_path, source=ArtifactSource.VERIFIED_RELEASE_PULL)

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


def _new_id(docker: FakeDocker) -> None:
    _put_image(docker, BASE, docker.images[BASE]["Labels"])


def _unreadable(docker: FakeDocker, *template: str) -> None:
    docker.answer("image", "inspect", BASE, *template, code=1, stderr="daemon down")


_ID = ("--format", "{{json .Id}}")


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


@pytest.mark.parametrize(
    ("runs", "held", "edit", "status", "detail", "builds"),
    [
        pytest.param(1, None, None, "ok", "built", [BASE, SANDBOX], id="base-absent"),
        pytest.param(2, None, None, "ok", "built", [SANDBOX], id="base-reused"),
        pytest.param(
            1,
            None,
            _unreadable,
            "err",
            "Sandbox Image capacity check failed: cannot inspect",
            [],
            id="capacity-check-cannot-inspect",
        ),
        pytest.param(
            1,
            ("build", BASE),
            lambda docker: docker.answer(
                "image", "inspect", BASE, *_ID, stdout='"sha256:' + "f" * 64 + '"'
            ),
            "err",
            "runtime-base identity changed",
            [BASE],
            id="base-retagged-before-candidate",
        ),
        pytest.param(
            1,
            ("build", SANDBOX),
            _new_id,
            "err",
            "runtime-base identity changed",
            [BASE, SANDBOX],
            id="base-retagged-during-candidate",
        ),
        pytest.param(
            1,
            ("build", BASE),
            lambda docker: _unreadable(docker, *_ID),
            "err",
            "cannot inspect Docker image",
            [BASE],
            id="base-unreadable-before-candidate",
        ),
        pytest.param(
            1,
            ("build", SANDBOX),
            _unreadable,
            "err",
            "daemon down",
            [BASE, SANDBOX],
            id="base-unreadable-after-candidate",
        ),
    ],
)
def test_local_build_guards_the_runtime_base(
    source_checkout, monkeypatch, docker, runs, held, edit, status, detail, builds
) -> None:
    if edit is not None and held is None:
        edit(docker)
    step = functools.partial(_host_build, monkeypatch, source_checkout)
    for _ in range(runs):
        docker.images.pop(SANDBOX, None)
        start = len(docker.calls)
        failure = _failure(
            step if held is None else lambda: _edit_during(docker, (held, edit), step)
        )

    assert _build_tags(docker, start) == builds
    assert (failure is None) is (status == "ok")
    assert failure is None or detail in failure
    if status == "ok":
        base_id = docker.images[BASE]["Id"]
        candidate = next(c for c in docker.calls[start:] if c[0] == "build" and SANDBOX in c)
        pairs = [candidate[i : i + 2] for i in range(len(candidate) - 1)]
        assert ["--build-context", f"booley-runtime-base=docker-image://{BASE}"] in pairs
        assert ["--build-arg", f"BOOLEY_RUNTIME_BASE_IMAGE={base_id}"] in pairs
        assert ["--label", f"{LABEL_PARENT_ARTIFACT}={base_id}"] in pairs
        assert [
            "--label",
            f"{LABEL_PARENT_ARTIFACT_KIND}={PARENT_ARTIFACT_LOCAL_IMAGE_ID}",
        ] in pairs


_PYVER = f"{sys.version_info.major}.{sys.version_info.minor}"


@pytest.mark.parametrize(
    ("prepare", "detail", "present", "absent"),
    [
        pytest.param(
            # The CLI vanishes after the last Docker call before the runtime-base build.
            lambda docker, wheel, root: (
                (BASE, *_ID),
                lambda held: setattr(held, "remove_after", f"image inspect {BASE}"),
            ),
            "No such file or directory",
            ("docker build failed:",),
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
                "build", SANDBOX, code=1, stdout="ERROR: checksum mismatch\n"
            ),
            "build failed",
            ("docker build failed", "ERROR: checksum mismatch"),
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


@pytest.mark.parametrize(
    ("output", "shown", "force"),
    [
        # A raw 0x81 is neither UTF-8 nor cp1252; the locale codec once killed a long rebuild.
        pytest.param(
            ">>> Building \u2713 \udc81 from source\n",
            ">>> Building \u2713 \ufffd from source",
            False,
            id="byte-outside-cp1252",
        ),
        pytest.param(">>> ok\n", ">>> ok", True, id="forced-keeps-layer-cache"),
    ],
)
def test_local_build_streams_docker_output_as_utf8(
    source_checkout, monkeypatch, capsys, docker, output, shown, force
) -> None:
    # An unclosed output pipe fails the test too: ``filterwarnings`` makes it an error.
    docker.answer("build", SANDBOX, stdout=output)

    _host_build(monkeypatch, source_checkout, force=force, verbose=True)

    assert shown in capsys.readouterr().out
    builds = [call for call in docker.calls if call[0] == "build"]
    assert len(builds) == 2
    assert not any("--no-cache" in call for call in builds)


def test_runtime_base_build_timeout_names_the_override(tmp_path, monkeypatch, capsys) -> None:
    # A real build timeout needs a real wait, so ``acquire`` reports it directly. private: the
    # runtime-base report is reached only through the local build of a whole Sandbox Image.
    monkeypatch.delenv("BOOLEY_IMAGE_BUILD_TIMEOUT", raising=False)
    failure = owner.RuntimeBaseBuildError(
        "build failed", DockerBuildResult(None, timed_out=True, diagnostics=("slow",))
    )

    def acquire(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(harness_lifecycle, "acquire", acquire)

    with pytest.raises(ImageLifecycleError, match="build timed out"):
        harness_lifecycle._acquire_runtime_base(tmp_path, rebuild=False, verbose=False)

    output = capsys.readouterr().out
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
        assert "booley.runtime.docker_capacity" in text
        assert "run_docker_build " in text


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


def _fake_riscv_build_tools(tmp_path: Path, *, build_marker: Path, plan_marker: Path) -> Path:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_python = fake_bin / "python"
    fake_python.write_text(
        """#!/bin/bash
set -e
case "$*" in
  *"import build"*) exit 0 ;;
  *"sys.executable"*) echo "$0" ;;
  *"-m build"*)
    while [ "$#" -gt 0 ]; do
      if [ "$1" = "--outdir" ]; then shift; mkdir -p "$1"; touch "$1/booley_rtl-0.whl"; exit 0; fi
      shift
    done
    exit 2 ;;
  *"booley.runtime.docker_capacity"*|*"booley.runtime.host_base_acquisition"*)
    while [ "$#" -gt 0 ]; do
      if [ "$1" = "--plan-file" ]; then shift; plan="$1"; break; fi
      shift
    done
    count=$(grep -o managed_image "$plan" | wc -l)
    printf '%s' "$count" >"$PLAN_MARKER"
    [ "$count" -eq 5 ] || exit 8
    exit 9 ;;
  *) echo fingerprint ;;
esac
""",
        encoding="utf-8",
    )
    fake_python.chmod(0o755)
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(f"#!/bin/bash\ntouch {build_marker}\nexit 0\n", encoding="utf-8")
    fake_docker.chmod(0o755)
    return fake_bin


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell-script execution")
def test_riscv_script_refuses_five_image_plan_before_first_docker_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker_dir = _seed_riscv_script_tree(tmp_path)
    build_marker = tmp_path / "docker-build-ran"
    plan_marker = tmp_path / "plan-count"
    fake_bin = _fake_riscv_build_tools(
        tmp_path, build_marker=build_marker, plan_marker=plan_marker
    )
    fake_python = fake_bin / "python"
    monkeypatch.setenv("PYTHON", str(fake_python))
    monkeypatch.setenv("PLAN_MARKER", str(plan_marker))
    monkeypatch.setenv("PATH", f"{fake_bin}:/usr/bin:/bin")

    result = subprocess.run(
        [str(docker_dir / "build-riscv.sh")], capture_output=True, text=True, check=False
    )

    assert result.returncode == 9
    assert plan_marker.read_text(encoding="utf-8") == "5"
    assert not build_marker.exists()


# ---------------------------------------------------------------------------
# Step-number drift in comments (fpu F-12)
# ---------------------------------------------------------------------------
# Banner numbers are allocated at print time from the steps that actually run
# (InitContext.step_banner), so a hardcoded "Step 9b" in a section comment goes
# stale the moment a step is added, skipped, or retired. Steps are named by
# their record key instead.

_INIT_MODULES = ("init_cmd.py", "setup/docker_image.py", "setup/git_hooks.py")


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
        harness_lifecycle, "run_docker_build", build
    )
    spec = harness_lifecycle._DockerBuildSpec(
        dockerfile=tmp_path / "Dockerfile", context=tmp_path, exists=False
    )
    with pytest.raises(ImageLifecycleError, match="build timed out"):
        harness_lifecycle._docker_build_image(spec, verbose=False)
    output = capsys.readouterr().out
    assert "timed out after 1h 01m" in output
    assert ("last build output" in output) is not raises
