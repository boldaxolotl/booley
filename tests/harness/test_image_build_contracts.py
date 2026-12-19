"""Distribution-safe Sandbox Image compatibility contracts."""

from __future__ import annotations

import importlib.util
import json
import os
import posixpath
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from booley.runtime.images import image_build_contracts as contracts
from booley.runtime.images.build_stamp import BuildProfile, write_build_stamp
from booley.runtime.images.packaged_docs import SHIPPED_DOCS, render_packaged_doc
from booley.runtime.version_attribution import VersionAttribution, VersionOrigin
from tests.installed_wheel_support import install_package
from tests.source_checkout_support import copy_source_checkout
from tests.subprocess_budget import run_bounded_child

SOURCE_ROOT = Path(__file__).resolve().parents[2]


def _source_tree(root: Path) -> Path:
    docker = root / "src" / "booley" / "data" / "docker"
    docker.mkdir(parents=True)
    (docker / "stable-base-inputs.txt").write_text("base.txt\n", encoding="utf-8")
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    edalize = root / "src" / "booley" / "data" / "edalize" / "verible.py"
    edalize.parent.mkdir(parents=True)
    edalize.write_text("adapter\n", encoding="utf-8")
    bwave = root / "crates" / "bwave"
    for relative in ("Cargo.toml", "Cargo.lock", "src/lib.rs", "schema/q.json", "docs/a.md"):
        path = bwave / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(relative + "\n", encoding="utf-8")
    return root


@pytest.mark.parametrize(
    "edited",
    # Both installed Verible module names share the adapter source; its subclass change is
    # hashed. Dockerfile-only edits do not independently imply this result.
    ["crates/bwave/src/lib.rs", "src/booley/data/edalize/verible.py"],
)
def test_source_contracts_are_deterministic_and_independently_scoped(
    tmp_path: Path, edited: str
) -> None:
    root = _source_tree(tmp_path)
    initial = contracts.source_image_build_contracts(root)
    (root / edited).write_text("changed\n", encoding="utf-8")
    changed = contracts.source_image_build_contracts(root)

    assert changed.runtime_base == initial.runtime_base
    assert changed.standard_substrate != initial.standard_substrate
    assert len(initial.runtime_base) == len(initial.standard_substrate) == 64


def _contract_lines(runtime: str, standard: str | None) -> bytes:
    lines = [f"RUNTIME_BASE_CONTRACT = {runtime!r}"]
    if standard is not None:
        lines.append(f"STANDARD_SUBSTRATE_CONTRACT = {standard!r}")
    return ("\n".join(lines) + "\n").encode()


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (_contract_lines("a" * 63, "b" * 64), None),
        (_contract_lines("A" * 64, "b" * 64), None),
        (_contract_lines("a" * 64, "computed"), None),
        (_contract_lines("a" * 64, None), None),
        (b"RUNTIME_BASE_CONTRACT = 'a' * 64\nSTANDARD_SUBSTRATE_CONTRACT = 'b' * 64\n", "invalid"),
        (b"RUNTIME_BASE_CONTRACT = (\n", "invalid"),
        (b"\xff\xfe", "lacks"),
    ],
    ids=["short", "uppercase", "not-hex", "missing", "dynamic", "unparseable", "undecodable"],
)
def test_embedded_contracts_reject_invalid_stamps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: bytes, message: str | None
) -> None:
    (tmp_path / "_build_commit.py").write_bytes(content)
    install_package(monkeypatch, tmp_path)

    with pytest.raises(contracts.ImageBuildContractMetadataError, match=message):
        contracts.embedded_image_build_contracts()


def test_origin_resolver_uses_only_attributed_source_root(tmp_path: Path) -> None:
    root = _source_tree(tmp_path / "source")
    attribution = VersionAttribution("1.0.0", VersionOrigin.SOURCE, source_root=root)

    assert contracts.expected_image_build_contracts(attribution) == (
        contracts.source_image_build_contracts(root)
    )


def test_publisher_and_build_stamp_share_standard_contract_calculator() -> None:
    workflow = (SOURCE_ROOT / ".github" / "workflows" / "docker-publish.yml").read_text(
        encoding="utf-8"
    )
    stamp = (SOURCE_ROOT / "src" / "booley" / "runtime" / "images" / "build_stamp.py").read_text(
        encoding="utf-8"
    )
    owner = (
        SOURCE_ROOT / "src" / "booley" / "runtime" / "images" / "image_build_contracts.py"
    ).read_text(encoding="utf-8")
    test_workflow = (SOURCE_ROOT / ".github" / "workflows" / "test.yml").read_text(
        encoding="utf-8"
    )
    picorv32_workflow = (SOURCE_ROOT / ".github" / "workflows" / "picorv32-demo.yml").read_text(
        encoding="utf-8"
    )

    assert "image_build_contracts import standard_substrate_contract" in workflow
    assert workflow.count("io.booley.runtime-base.contract=") >= 2
    assert workflow.count("io.booley.standard-substrate.contract=") >= 2
    assert "--expected-runtime-base-contract" in workflow
    assert "--expected-standard-substrate-contract" in workflow
    assert "source_image_build_contracts(booley_root)" in stamp
    assert "standard_substrate_contract(root)" in owner
    assert "profile=BuildProfile.RUNTIME_IMAGE" in test_workflow
    assert "profile=BuildProfile.RUNTIME_IMAGE" in picorv32_workflow


def test_unmet_build_requirement_is_named_not_fetched(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[build-system]\nrequires = ["setuptools>=9999"]\n')
    built = run_bounded_child([sys.executable, "-m", "build", "--no-isolation"], cwd=tmp_path)
    assert "setuptools>=9999" in built.stderr
    assert "pip" not in built.stderr


_PROBE_RELEASE = "## Unreleased\n\n## 99.0.0 - 01 JAN 2099\n\n### Upgrade notes\n\n- Probe.\n"


@pytest.fixture(scope="module")
def official_build(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, Path]:
    """Build the official sdist and the wheel built from it, as ``publish.yml`` does.

    The checkout copy holds only Git-listed files, so the Git-ignored packaged docs
    exist only if the build step renders them. Returns the checkout copy, the sdist
    and the wheel, so tests share one full copy and one ``python -m build``.
    """
    base = tmp_path_factory.mktemp("official-wheel")
    checkout = base / "checkout"
    copy_source_checkout(SOURCE_ROOT, checkout)
    # A probe release only a copy made at build time can hold.
    changelog = checkout / "CHANGELOG.md"
    text = changelog.read_text(encoding="utf-8")
    changelog.write_bytes(text.replace("## Unreleased\n", _PROBE_RELEASE, 1).encode("utf-8"))
    write_build_stamp(checkout, profile=BuildProfile.OFFICIAL_RELEASE)
    dist = base / "dist"
    built = run_bounded_child(
        [sys.executable, "-m", "build", "--no-isolation", "--outdir", str(dist)],
        cwd=checkout,
        env={**os.environ, "PIP_NO_INDEX": "1"},
    )
    assert built.returncode == 0, built.stderr or built.stdout
    return checkout, next(dist.glob("booley_rtl-*.tar.gz")), next(dist.glob("booley_rtl-*.whl"))


def test_official_wheel_renders_shipped_docs_from_sources(
    official_build: tuple[Path, Path, Path],
) -> None:
    checkout, _sdist, wheel = official_build
    with zipfile.ZipFile(wheel) as archive:
        packed = {
            source: archive.read(f"booley/data/docs/{posixpath.basename(source)}")
            for source in SHIPPED_DOCS
        }
        changelog = archive.read("booley/data/refs/CHANGELOG.md")

    assert changelog == (checkout / "CHANGELOG.md").read_bytes()

    for source, content in packed.items():
        expected = render_packaged_doc(source, (checkout / source).read_bytes().decode("utf-8"))
        assert content == expected.encode("utf-8"), source


def test_official_sdist_contains_every_shipped_doc(
    official_build: tuple[Path, Path, Path],
) -> None:
    """The release sdist carries the rendered docs the wheel is built from (#3658)."""
    checkout, sdist, _wheel = official_build
    with tarfile.open(sdist) as archive:
        # Members are ``booley_rtl-<version>/<path>``; drop the leading directory.
        packed = {
            member.name.split("/", 1)[1]: member
            for member in archive.getmembers()
            if member.isfile()
        }
        for source in SHIPPED_DOCS:
            member = packed.get(f"src/booley/data/docs/{posixpath.basename(source)}")
            assert member is not None, f"sdist lacks the rendered {source}"
            extracted = archive.extractfile(member)
            assert extracted is not None
            expected = render_packaged_doc(
                source, (checkout / source).read_bytes().decode("utf-8")
            )
            assert extracted.read() == expected.encode("utf-8"), source
        member = packed.get("src/booley/data/refs/CHANGELOG.md")
        assert member is not None, "sdist lacks the packaged changelog"
        extracted = archive.extractfile(member)
        assert extracted is not None
        assert extracted.read() == (checkout / "CHANGELOG.md").read_bytes()


def test_validator_names_shipped_docs_missing_from_the_wheel(
    official_build: tuple[Path, Path, Path],
) -> None:
    checkout, _sdist, wheel = official_build
    spec = importlib.util.spec_from_file_location(
        "validate_installed_artifact_under_test",
        SOURCE_ROOT / ".github" / "scripts" / "validate_installed_artifact.py",
    )
    assert spec is not None and spec.loader is not None
    validator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validator)
    with zipfile.ZipFile(wheel) as archive:
        files = validator._package_files(set(archive.namelist()))
        changelog = archive.read("booley/data/refs/CHANGELOG.md")

    validator._assert_resources(files)
    assert changelog == (checkout / "CHANGELOG.md").read_bytes()

    lacking = files - {
        "booley/data/docs/CONFIG.md",
        "booley/data/docs/TESTS.md",
        "booley/data/refs/CHANGELOG.md",
    }
    with pytest.raises(validator.ArtifactValidationError) as raised:
        validator._assert_resources(lacking)
    assert "booley/data/docs/CONFIG.md" in str(raised.value)
    assert "booley/data/docs/TESTS.md" in str(raised.value)
    assert "booley/data/refs/CHANGELOG.md" in str(raised.value)


def _installed_environment(installed: Path) -> dict[str, str]:
    """The environment of a child that imports Booley from *installed*, without coverage."""
    environment = os.environ.copy()
    for name in tuple(environment):
        if name.startswith(("COV_CORE_", "COVERAGE_PROCESS_")) or name == "COVERAGE_FILE":
            environment.pop(name)
    environment.update({"PYTHONNOUSERSITE": "1", "PYTHONPATH": str(installed)})
    return environment


def test_installed_wheel_plans_and_prepares_hybrid_graph_without_checkout_access(
    tmp_path: Path, official_build: tuple[Path, Path, Path]
) -> None:
    checkout, _sdist, wheel = official_build
    expected = contracts.source_image_build_contracts(checkout)
    build_python = sys.executable
    installed = tmp_path / "site-packages"
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(installed)
    project = tmp_path / "project"
    config = project / ".booley" / "config" / "booley.toml"
    config.parent.mkdir(parents=True)
    (project / "requirements.txt").write_text("cocotb==2.0.1\n", encoding="utf-8")
    config.write_text('[sandbox]\npip_requirements = ["requirements.txt"]\n', encoding="utf-8")
    driver = tmp_path / "driver.py"
    driver.write_text(_INSTALLED_WHEEL_DRIVER, encoding="utf-8")
    completed = run_bounded_child(
        [build_python, "-P", str(driver), str(project), str(SOURCE_ROOT)],
        cwd=tmp_path,
        env=_installed_environment(installed),
        check=True,
    )
    observed = json.loads(completed.stdout)

    assert observed["origin"] == "distribution"
    assert observed["contracts"] == [expected.runtime_base, expected.standard_substrate]
    from booley.config.sandbox import project_image_name

    selected = project_image_name(project)
    assert observed["references"] == [selected + "-release", selected]
    assert observed["roles"] == ["wheel-overlay", "project-overlay"]
    assert observed["actions"] == ["pull", "build"]
    assert observed["prepared"] == 2


def test_installed_wheel_acknowledges_upgrade_from_its_packaged_changelog(
    tmp_path: Path, official_build: tuple[Path, Path, Path]
) -> None:
    """The installed wheel acknowledges an upgrade from its own changelog copy (#4356)."""
    checkout, _sdist, wheel = official_build
    installed = tmp_path / "site-packages"
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(installed)
    completed = run_bounded_child(
        [
            sys.executable,
            "-P",
            "-c",
            _ACKNOWLEDGE_DRIVER,
            str(tmp_path / "booley"),
            str(checkout),
            str(SOURCE_ROOT),
        ],
        cwd=tmp_path,
        env=_installed_environment(installed),
    )

    assert completed.stdout.strip() == "current", completed.stderr


def test_official_wheel_and_sdist_package_dashboard_templates(
    tmp_path: Path, official_build: tuple[Path, Path, Path]
) -> None:
    """Sdist and wheel ship the Dashboard Jinja2 templates and render from the installed copy."""
    from booley.harness.dashboard.web_templates import DASHBOARD_TEMPLATES

    checkout, sdist, wheel = official_build
    template_dir = checkout / "src" / "booley" / "data" / "dashboard_templates"
    template_names = sorted(p.name for p in template_dir.glob("*.html"))
    assert template_names and set(DASHBOARD_TEMPLATES) == set(template_names)
    expected_wheel = {f"booley/data/dashboard_templates/{name}" for name in template_names}
    with zipfile.ZipFile(wheel) as archive:
        wheel_names = set(archive.namelist())
        assert expected_wheel <= wheel_names, (
            f"wheel missing dashboard templates: {sorted(expected_wheel - wheel_names)}"
        )

    expected_sdist = {f"src/booley/data/dashboard_templates/{name}" for name in template_names}
    with tarfile.open(sdist) as archive:
        sdist_names = {
            member.name.split("/", 1)[1] for member in archive.getmembers() if member.isfile()
        }
        assert expected_sdist <= sdist_names, (
            f"sdist missing dashboard templates: {sorted(expected_sdist - sdist_names)}"
        )

    spec = importlib.util.spec_from_file_location(
        "validate_installed_artifact_templates_test",
        SOURCE_ROOT / ".github" / "scripts" / "validate_installed_artifact.py",
    )
    assert spec is not None and spec.loader is not None
    validator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validator)
    files = validator._package_files(wheel_names)
    validator._assert_resources(files)
    with pytest.raises(validator.ArtifactValidationError) as raised:
        validator._assert_resources(files - {"booley/data/dashboard_templates/base.html"})
    assert "booley/data/dashboard_templates/base.html" in str(raised.value)

    installed = tmp_path / "site-packages"
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(installed)
    marker = "<!-- booley-installed-base-marker -->"
    base_copy = installed / "booley" / "data" / "dashboard_templates" / "base.html"
    base_copy.write_text(
        base_copy.read_text(encoding="utf-8").replace("</body>", f"{marker}\n</body>", 1),
        encoding="utf-8",
        newline="\n",
    )
    completed = run_bounded_child(
        [
            sys.executable,
            "-P",
            "-c",
            _DASHBOARD_TEMPLATES_DRIVER,
            marker,
            str(checkout),
            str(SOURCE_ROOT),
        ],
        cwd=tmp_path,
        env=_installed_environment(installed),
        check=True,
    )
    assert completed.stdout.strip() == "ok", completed.stderr


_DASHBOARD_TEMPLATES_DRIVER = """\
import sys
from pathlib import Path

marker = sys.argv[1]
forbidden = [Path(arg).resolve() for arg in sys.argv[2:]]
def audit(event, args):
    if event == "open" and args and isinstance(args[0], (str, bytes)):
        path = Path(args[0]).resolve()
        if any(path.is_relative_to(root) for root in forbidden):
            raise RuntimeError(f"forbidden checkout read: {path}")
sys.addaudithook(audit)

from booley.harness.dashboard import web, web_files, web_job_report, web_report
from booley.harness.dashboard.jobs import JobView
from booley.runtime.job_records import JobRecord

wt = Path("/wt")
job = JobView(
    root=Path("/jobs"),
    record=JobRecord(
        run_id="r1",
        endpoint="sim",
        started_at="2026-10-08T10:00:00Z",
        timeout_s=60,
        argv=[],
        status="done",
        exit_code=0,
        work_dir=str(wt),
        ended_at="2026-10-08T10:00:05Z",
    ),
    state="done",
    handle="sim",
    checkout=str(wt),
)
sample = Path.cwd() / "sample.txt"
sample.write_bytes(b"hello\\n")
file_page = web_files.render_file_response(
    web_files.ViewableFile(sample, str(sample), "artifact"), wt
)
assert file_page is not None
pages = {
    "picker": web._picker([(wt, "main")]).body.decode("utf-8"),
    "markdown_report": web_report.render_report_page(wt, "main", "measurement", "# Hi").decode("utf-8"),
    "file_viewer": file_page.body.decode("utf-8"),
    "file_index": web_files.render_index_response("Transcripts", "/wt/t", wt, (), empty_message="none").body.decode("utf-8"),
    "job_report": web_job_report.render_report_page(
        job, b'{"flow":"sim","exit_code":0}', dashboard_url="/?worktree=/wt", raw_report_url="/api/report"
    ).decode("utf-8"),
}
for name, body in pages.items():
    assert marker in body, f"marker missing in {name}"
print("ok")
"""


_ACKNOWLEDGE_DRIVER = """\
import sys
from pathlib import Path

forbidden = [Path(arg).resolve() for arg in sys.argv[2:]]
def audit(event, args):
    if event == "open" and args and isinstance(args[0], (str, bytes)):
        path = Path(args[0]).resolve()
        if any(path.is_relative_to(root) for root in forbidden):
            raise RuntimeError(f"forbidden checkout read: {path}")
sys.addaudithook(audit)

from booley.harness import upgrade_review

booley_dir = Path(sys.argv[1])
(booley_dir / "common" / "runtime").mkdir(parents=True)
upgrade_review.observe(booley_dir, current_version="0.5.1")
upgrade_review.observe(booley_dir, current_version="99.0.0")
print(upgrade_review.acknowledge(booley_dir, "99.0.0", current_version="99.0.0").condition.value)
"""


_INSTALLED_WHEEL_DRIVER = r"""\
import json
import sys
from pathlib import Path

forbidden = Path(sys.argv[2]).resolve()
def audit(event, args):
    if event != "open" or not args or not isinstance(args[0], (str, bytes)):
        return
    path = Path(args[0]).resolve()
    if path.is_relative_to(forbidden):
        raise RuntimeError(f"forbidden checkout read: {path}")
sys.addaudithook(audit)

import booley
from booley.harness import image_lifecycle as harness_lifecycle
from booley.runtime.images import build_execution
from booley.runtime.images import image_lifecycle as lifecycle
from booley.core.file_hash import file_sha256
from booley.runtime.images.image_build_contracts import expected_image_build_contracts
from booley.runtime.images.image_contract import (
    LABEL_IMAGE_INPUT_HASH as IMAGE_INPUT_HASH_LABEL,
    LABEL_IMAGE_PARENT_ID as IMAGE_PARENT_ID_LABEL,
    LABEL_IMAGE_SCHEMA as IMAGE_SCHEMA_LABEL,
    ImageLayer,
    LayerInputs,
    SandboxFlavor,
    build_contract_labels,
    collect_context_digests,
)
from booley.runtime.images.image_identity import ImageMetadata

# DockerPort and TransactionBuildPort stand-ins: the logic above them under test is planning and
# preparing the hybrid image graph from an installed wheel.
class Docker:
    def __init__(self): self.images = {}
    def image_id(self, ref): return self.images.get(ref, (None, {}))[0]
    def image_ids(self): return frozenset(row[0] for row in self.images.values())
    def inspect(self, ref):
        record = self.images.get(ref) or next((row for row in self.images.values() if row[0] == ref), None)
        if record is None: return None
        return ImageMetadata(ref, record[0], dict(record[1]), {}, self._layers(ref))
    def _layers(self, ref):
        record = self.images.get(ref) or next((row for row in self.images.values() if row[0] == ref), None)
        if record is None: return ()
        parent = record[1].get(IMAGE_PARENT_ID_LABEL)
        return (*self._layers(parent), record[0]) if parent and parent.startswith("sha256:") else (record[0],)
    def repo_digests(self, ref): return ()
    def image_references(self): return ()
    def container_image_ids(self): return frozenset()
    def tag(self, source, target): self.images[target] = self.images[source]
    def remove_tag(self, ref): self.images.pop(ref, None)

def _retained_labels(node):
    # The retained (non-provenance) metadata of a built image; no v3 provenance label.
    labels = {"org.opencontainers.image.version": node.version}
    if node.wheel_source_fingerprint is not None: labels[lifecycle.LABEL_WHEEL_SOURCE_FINGERPRINT] = node.wheel_source_fingerprint
    if node.runtime_base_contract is not None: labels[lifecycle.LABEL_RUNTIME_BASE_CONTRACT] = node.runtime_base_contract
    if node.standard_substrate_contract is not None: labels[lifecycle.LABEL_STANDARD_SUBSTRATE_CONTRACT] = node.standard_substrate_contract
    return labels

class Builder:
    source_root = None  # an installed wheel has no verified checkout

    def __init__(self, docker, project): self.docker, self.project = docker, project
    def prepare(self, node, *, parent_reference, iidfile):
        labels = _retained_labels(node)
        if node.acquisition_policy is lifecycle.ArtifactPolicy.VERIFIED_RELEASE_ONLY:
            labels.update({
                IMAGE_SCHEMA_LABEL: "1",
                IMAGE_INPUT_HASH_LABEL: "0" * 64,
                IMAGE_PARENT_ID_LABEL: "ghcr.io/boldaxolotl/base@sha256:" + "d" * 64,
                lifecycle.LABEL_WHEEL_SHA256: "e" * 64,
            })
        else:
            parent_id = self.docker.image_id(parent_reference)
            generated = {name: body.encode() for name, body in node.generated_files}
            digests = collect_context_digests(lifecycle._project_docker_dir(self.project), overrides=generated)
            inputs = LayerInputs(
                ImageLayer.PROJECT_OVERLAY, SandboxFlavor.STANDARD, file_sha256(node.recipe),
                context_file_digests=digests, parent_id=parent_id,
                requirements_sha256=digests["requirements.txt"],
            )
            labels.update(build_contract_labels(inputs))
            labels[lifecycle.LABEL_WHEEL_SHA256] = self.docker.images[parent_reference][1].get(lifecycle.LABEL_WHEEL_SHA256)
        built = "sha256:" + f"{len(self.docker.images) + 1:064x}"
        if node.acquisition_policy is lifecycle.ArtifactPolicy.VERIFIED_RELEASE_ONLY:
            self.docker.images[node.reference] = (built, labels)
            return node.reference
        self.docker.images[built] = (built, labels)
        iidfile.write_text(built, encoding="utf-8")
        return built

docker = Docker()
build_execution._docker_adapter = lambda: docker
plan = harness_lifecycle.plan(lifecycle.ProjectImageScope(Path(sys.argv[1])))
prepared = lifecycle.prepare(plan, docker=docker, builder=Builder(docker, Path(sys.argv[1])))
image_contracts = expected_image_build_contracts(booley.version_attribution)
print(json.dumps({
    "origin": booley.version_attribution.origin.value,
    "contracts": [image_contracts.runtime_base, image_contracts.standard_substrate],
    "references": [node.reference for node in plan.nodes],
    "roles": [node.role.value for node in plan.nodes],
    "actions": [step.action.value for step in plan.steps],
    "prepared": len(prepared.candidates),
}))
"""
