"""Contracts for the stable runtime-base compatibility fingerprint."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
from tests.fake_docker_executable import (
    FakeDocker,
    install_fake_docker,
    registry_image,
    registry_replies,
)
from tests.subprocess_budget import run_bounded_child

from booley.runtime.images import docker_base_contract

_SCRIPT = Path(".github/scripts/docker_base_contract.py").resolve()
_MANIFEST = Path("src/booley/data/docker/stable-base-inputs.txt")


_REFERENCE = "ghcr.io/acme/base:main"
_LABEL = "io.booley.runtime-base.contract"
_CONTRACT = {_LABEL: "contract-value"}
_INDEX, _RAW, _CONFIG = registry_image(_REFERENCE, _CONTRACT)
_INDEX_DIGEST, _IMAGE_DIGEST = f"sha256:{'a' * 64}", f"sha256:{'b' * 64}"
_MANIFEST_TYPE = "application/vnd.oci.image.manifest.v1+json"
_IN_TOTO = "application/vnd.in-toto+json"
_ATTESTATION = {"vnd.docker.reference.type": "attestation-manifest"}
_Edit = Callable[[dict[str, Any]], None]


def _registry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    edit: _Edit | None = None,
    labels: Mapping[str, str] = _CONTRACT,
    replies: Mapping[str, tuple[int, str]] | None = None,
) -> FakeDocker:
    """A ``docker`` serving one registry image, after *edit*, plus any other *replies*."""
    documents = registry_image(_REFERENCE, labels)
    if edit is not None:
        edit(documents)
    rules = registry_replies(documents) | dict(replies or {})
    return install_fake_docker(tmp_path / "bin", monkeypatch, rules)


def _pulled(
    label: str = '"contract-value"', found: str = f'["ghcr.io/acme/base@{_INDEX_DIGEST}"]'
) -> dict[str, tuple[int, str]]:
    """Reply rules for ``docker pull`` and the inspections of the pulled image."""
    return {"pull": (0, ""), "image inspect": (0, label), "image inspect .RepoDigests": (0, found)}


def _fingerprint(repo: Path) -> str:
    result = run_bounded_child(
        [sys.executable, str(_SCRIPT), "--repo", str(repo), "--manifest", "inputs.txt"], check=True
    )
    return result.stdout.strip()


def test_contract_changes_with_content_but_not_mtime(tmp_path: Path) -> None:
    (tmp_path / "inputs.txt").write_text("a.txt\nb.txt\n", encoding="utf-8")
    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("beta\n", encoding="utf-8")

    first = _fingerprint(tmp_path)
    (tmp_path / "a.txt").touch()
    assert _fingerprint(tmp_path) == first
    (tmp_path / "a.txt").write_text("changed\n", encoding="utf-8")
    assert _fingerprint(tmp_path) != first


@pytest.mark.parametrize("escape", ["parent-path", "symlink"])
def test_contract_rejects_unsafe_inputs(tmp_path: Path, escape: str) -> None:
    relative = "../outside" if escape == "parent-path" else "linked.txt"
    (tmp_path / "inputs.txt").write_text(f"{relative}\n", encoding="utf-8")
    if escape == "symlink":
        outside = tmp_path.parent / "outside-stable-input"
        outside.write_text("secret\n", encoding="utf-8")
        (tmp_path / "linked.txt").symlink_to(outside)

    result = run_bounded_child(
        [sys.executable, str(_SCRIPT), "--repo", str(tmp_path), "--manifest", "inputs.txt"],
        check=False,
    )

    assert result.returncode == 2
    assert "unsafe stable-base input" in result.stderr


@pytest.mark.parametrize("manifest", ["../inputs.txt", "/tmp/inputs.txt"])
def test_contract_rejects_manifest_outside_repo(tmp_path: Path, manifest: str) -> None:
    with pytest.raises(ValueError, match="unsafe stable-base manifest"):
        docker_base_contract.input_paths(tmp_path, manifest)


def test_base_python_requirements_is_a_stable_base_input() -> None:
    assert (
        "src/booley/data/docker/base-python-requirements.txt"
        in docker_base_contract.stable_base_inputs(Path())
    )


def test_manifest_inputs_trigger_classifier_and_publisher() -> None:
    inputs = [
        line
        for line in _MANIFEST.read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    ]
    workflow = Path(".github/workflows/docker-base-publish.yml").read_text(encoding="utf-8")

    for path in inputs:
        assert f"      - {path}\n" in workflow, path


def test_image_resolution_selects_repository_digest_and_verifies_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    digests = json.dumps([f"mirror/base@sha256:{'b' * 64}", f"ghcr.io/acme/base@{_INDEX_DIGEST}"])
    docker = install_fake_docker(tmp_path, monkeypatch, _pulled(found=digests))

    resolved = docker_base_contract.resolve_image_pull(_REFERENCE, "contract-value")

    assert resolved == f"ghcr.io/acme/base@{_INDEX_DIGEST}"
    assert docker.calls[0] == ["pull", _REFERENCE]


def _put(key: str, *path: str | int, value: object) -> _Edit:
    """Set the served document *key*, or the value at *path* inside it, to *value*."""

    def edit(documents: dict[str, Any]) -> None:
        *parents, last = (key, *path)
        target: Any = documents
        for step in parents:
            target = target[step]
        target[last] = value

    return edit


def _add_attestation(documents: dict[str, Any]) -> None:
    # Same platform as the image, so only the annotation can exclude it.
    image = documents[_INDEX]["manifests"][0]
    attestation = {"digest": f"sha256:{'d' * 64}", "annotations": _ATTESTATION}
    documents[_INDEX]["manifests"].append(image | attestation)


@pytest.mark.parametrize(
    ("edit", "digest"),
    [
        (_add_attestation, _INDEX_DIGEST),
        (
            _put(_INDEX, value={"mediaType": _MANIFEST_TYPE, "digest": _IMAGE_DIGEST}),
            _IMAGE_DIGEST,
        ),
    ],
    ids=["index-with-attestation", "single-manifest"],
)
def test_remote_resolution_selects_the_linux_amd64_image_without_pulling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit: _Edit, digest: str
) -> None:
    docker = _registry(tmp_path, monkeypatch, edit)

    resolved = docker_base_contract.resolve_image_remote(_REFERENCE, "contract-value")

    assert resolved == f"ghcr.io/acme/base@{digest}"
    assert all(call[0] != "pull" for call in docker.calls)


def _second_platform(documents: dict[str, Any]) -> None:
    twin = dict(documents[_INDEX]["manifests"][0], digest=f"sha256:{'d' * 64}")
    documents[_INDEX]["manifests"].append(twin)


def _attestation_child(documents: dict[str, Any]) -> None:
    documents[_RAW] |= {"artifactType": _IN_TOTO, "annotations": _ATTESTATION}


def _row(case: str, edit: _Edit, message: str, labels: Mapping[str, str] = _CONTRACT) -> object:
    return pytest.param(edit, labels, message, id=case)


def _labels_row(case: str, served: dict[str, str], found: str) -> object:
    message = rf"{re.escape(_LABEL)} label mismatch: expected contract-value, image has {found}"
    return _row(case, _put(_CONFIG, "config", "Labels", value=served), message)


_TOOLING_LABELS = {"io.booley.artifact.role": "riscv-tooling", "io.booley.riscv-tooling.key": "k"}
_MALFORMED = [
    _row("raw-not-object", _put(_RAW, value=[]), "invalid remote raw manifest"),
    _row("document-json", _put(_INDEX, value="not-json"), "invalid remote Manifest response"),
    _row("document-not-object", _put(_INDEX, value=[]), "invalid remote Manifest response"),
    _row("raw-json", _put(_RAW, value="not-json"), "invalid remote raw manifest"),
    _row("no-manifest-list", _put(_INDEX, "manifests", value=None), "invalid OCI image index"),
    _row("descriptor", _put(_INDEX, "manifests", value=[None]), "invalid OCI image index"),
    _row(
        "config-platform",
        _put(_CONFIG, "architecture", value="arm64"),
        "remote image configuration is not Linux/AMD64",
    ),
    _row("top-media", _put(_INDEX, "mediaType", value=_IN_TOTO), "unsupported OCI media type"),
    _row(
        "manifest-media",
        _put(_RAW, "mediaType", value=_IN_TOTO),
        "selected descriptor is not an image manifest",
    ),
    _row(
        "config-descriptor",
        _put(_RAW, "config", value=None),
        "invalid image configuration descriptor",
    ),
    _row(
        "non-image-platform",
        _put(_INDEX, "manifests", 0, "mediaType", value=_IN_TOTO),
        "Linux/AMD64 descriptor is not an image manifest",
    ),
    _row("attestation-child", _attestation_child, "selected manifest is an attestation"),
    _row("ambiguous-platform", _second_platform, "expected one Linux/AMD64 image"),
    _row("index-digest", _put(_INDEX, "digest", value="sha256:abc"), r"invalid .* digest"),
    _row(
        "descriptor-digest",
        _put(_INDEX, "manifests", 0, "digest", value="sha256:abc"),
        r"invalid .* digest",
    ),
    _row(
        "config-digest", _put(_RAW, "config", "digest", value="sha256:abc"), r"invalid .* digest"
    ),
    _labels_row("missing-label", {}, "<none>"),
    _labels_row("wrong-label", {_LABEL: "wrong-contract"}, "wrong-contract"),
    _row("index-schema", _put(_INDEX, "schemaVersion", value=1), "requires schema version 2"),
    _row("manifest-schema", _put(_RAW, "schemaVersion", value=1), "requires schema version 2"),
    _row(
        "wrong-second-label",
        _put(
            _CONFIG,
            "config",
            "Labels",
            value=_TOOLING_LABELS | {"io.booley.riscv-tooling.key": "old-key"},
        ),
        r"io\.booley\.riscv-tooling\.key label mismatch: expected k, image has old-key",
        _TOOLING_LABELS,
    ),
]


@pytest.mark.parametrize(("edit", "labels", "message"), _MALFORMED)
def test_remote_resolution_rejects_malformed_registry_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    edit: _Edit,
    labels: Mapping[str, str],
    message: str,
) -> None:
    _registry(tmp_path, monkeypatch, edit)

    with pytest.raises(ValueError, match=message):
        docker_base_contract.resolve_labeled_image_remote(_REFERENCE, labels)


def test_labeled_remote_resolution_returns_index_and_platform_digests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _registry(tmp_path, monkeypatch, labels=_TOOLING_LABELS)

    resolved = docker_base_contract.resolve_labeled_image_remote(_REFERENCE, _TOOLING_LABELS)

    assert resolved == docker_base_contract.RemoteImage(
        f"ghcr.io/acme/base@{_INDEX_DIGEST}", _IMAGE_DIGEST
    )


def test_labeled_remote_resolution_requires_an_expected_label() -> None:
    with pytest.raises(ValueError, match="at least one expected label"):
        docker_base_contract.resolve_labeled_image_remote("ghcr.io/acme/base:main", {})


def test_remote_registry_failure_keeps_the_docker_error(tmp_path: Path, monkeypatch) -> None:
    detail = "ERROR: ghcr.io/acme/base:main: not found"
    install_fake_docker(tmp_path, monkeypatch, {"imagetools inspect": (1, detail)})

    with pytest.raises(subprocess.CalledProcessError) as caught:
        docker_base_contract.resolve_labeled_image_remote("ghcr.io/acme/base:main", {"k": "v"})

    assert (caught.value.returncode, caught.value.stderr.strip()) == (1, detail)


@pytest.mark.parametrize(
    ("replies", "message"),
    [
        (_pulled(label="null"), "image has <none>"),
        (_pulled(found="null"), "invalid Docker RepoDigests"),
        (_pulled(found='["ghcr.io/acme/base@sha256:abc"]'), "did not resolve to an immutable"),
    ],
    ids=["missing-label", "digest-inventory", "matching-digest"],
)
def test_image_resolution_pull_rejects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replies: dict[str, tuple[int, str]],
    message: str,
) -> None:
    install_fake_docker(tmp_path, monkeypatch, replies)

    with pytest.raises(ValueError, match=message):
        docker_base_contract.resolve_image_pull(_REFERENCE, "contract-value")


@pytest.mark.parametrize(
    ("resolver", "pulled_digest", "pulls", "reads_registry"),
    [
        ("shadow", _INDEX_DIGEST, True, True),
        ("remote", _INDEX_DIGEST, False, True),
        ("pull", _INDEX_DIGEST, True, False),
        ("shadow", f"sha256:{'e' * 64}", True, True),
    ],
    ids=["shadow", "remote", "pull", "shadow-disagree"],
)
def test_cli_resolves_the_image_with_the_requested_resolver(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    resolver: str,
    pulled_digest: str,
    pulls: bool,
    reads_registry: bool,
) -> None:
    repo = _metadata_repo(tmp_path)
    contract = docker_base_contract.contract(repo, "inputs.txt")
    pulled = _pulled(json.dumps(contract), f'["ghcr.io/acme/base@{pulled_digest}"]')
    docker = _registry(tmp_path, monkeypatch, labels={_LABEL: contract}, replies=pulled)
    arguments = ["--repo", str(repo), "--manifest", "inputs.txt"]
    arguments += ["--resolve-image", _REFERENCE, "--resolver", resolver]
    monkeypatch.setattr(sys, "argv", ["docker_base_contract.py", *arguments])

    status = docker_base_contract.main()

    captured = capsys.readouterr()
    if pulled_digest == _INDEX_DIGEST:
        assert (status, captured.out.strip()) == (0, f"ghcr.io/acme/base@{_INDEX_DIGEST}")
    else:
        assert status == 2
        assert "remote and pull resolvers disagree" in captured.err
    assert any(call[0] == "pull" for call in docker.calls) is pulls
    assert any("imagetools" in call for call in docker.calls) is reads_registry


_PYPROJECT = """\
[project]
name = "demo"
dependencies = [
  "alpha>=1.0",
  "beta==2.0; sys_platform == 'win32'",
]

[project.optional-dependencies]
dev = ["pytest>=8"]

[tool.ruff]
line-length = 100
"""


def _metadata_repo(tmp_path: Path, pyproject: str = _PYPROJECT) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "inputs.txt").write_text("pyproject.toml\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    return tmp_path


def test_contract_ignores_project_metadata_outside_runtime_dependencies(tmp_path: Path) -> None:
    repo = _metadata_repo(tmp_path)
    first = _fingerprint(repo)
    edits = (
        _PYPROJECT.replace('"pytest>=8"', '"pytest>=9", "extra-tool"'),
        _PYPROJECT.replace("line-length = 100", "line-length = 88\n[tool.other]\nx = 1"),
        "# a comment\n" + _PYPROJECT,
        _PYPROJECT.replace(
            'dependencies = [\n  "alpha>=1.0",\n  "beta==2.0; sys_platform == \'win32\'",\n]',
            'dependencies = ["alpha>=1.0", "beta==2.0; sys_platform == \'win32\'"]',
        ),
    )
    for edited in edits:
        (repo / "pyproject.toml").write_text(edited, encoding="utf-8")
        assert _fingerprint(repo) == first
    # Line endings are not a dependency change (a Windows checkout may use CRLF).
    (repo / "pyproject.toml").write_bytes(_PYPROJECT.replace("\n", "\r\n").encode())
    assert _fingerprint(repo) == first


def test_contract_tracks_runtime_dependency_changes(tmp_path: Path) -> None:
    repo = _metadata_repo(tmp_path)
    seen = {_fingerprint(repo)}
    for edited in _dependency_edits():
        (repo / "pyproject.toml").write_text(edited, encoding="utf-8")
        seen.add(_fingerprint(repo))
    assert len(seen) == 5


def _dependency_edits() -> tuple[str, ...]:
    return (
        _PYPROJECT.replace("alpha>=1.0", "alpha>=1.1"),
        _PYPROJECT.replace('  "alpha>=1.0",\n', '  "alpha>=1.0",\n  "gamma",\n'),
        _PYPROJECT.replace('  "alpha>=1.0",\n', ""),
        _PYPROJECT.replace("sys_platform == 'win32'", "sys_platform == 'linux'"),
    )


def test_contract_contents_rejects_unusable_project_metadata() -> None:
    with pytest.raises(ValueError):
        docker_base_contract.contract_contents("pyproject.toml", b"[project]\nname = 'x'\n")


def test_contract_contents_keeps_other_inputs_verbatim() -> None:
    assert docker_base_contract.contract_contents("Dockerfile.base", b"raw\n") == b"raw\n"


_BASE_REFERENCE = "ghcr.io/boldaxolotl/booley-sandbox-base:main"


@pytest.mark.parametrize(
    ("published", "verdict"),
    [("current", "false"), ("stale-label", "true"), ("registry-error", "true")],
)
def test_publish_decision_follows_the_published_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, published: str, verdict: str
) -> None:
    repo = _metadata_repo(tmp_path)
    contract = docker_base_contract.contract(repo, "inputs.txt")
    label = contract if published == "current" else "older"
    replies = registry_replies(registry_image(_BASE_REFERENCE, {_LABEL: label}))
    if published == "registry-error":
        replies = {f"imagetools inspect {_BASE_REFERENCE}": (1, "registry unavailable")}
    install_fake_docker(tmp_path / "bin", monkeypatch, replies)
    output = repo / "github-output.txt"
    arguments = ["--repo", str(repo), "--manifest", "inputs.txt"]
    arguments += ["--publish-decision", _BASE_REFERENCE, "--github-output", str(output)]
    monkeypatch.setattr(sys, "argv", ["docker_base_contract.py", *arguments])

    assert docker_base_contract.main() == 0

    assert f"publish={verdict}" in output.read_text(encoding="utf-8").splitlines()


def _run_cli(monkeypatch: pytest.MonkeyPatch, repo: Path, *args: str) -> int:
    argv = ["docker_base_contract.py", "--repo", str(repo), "--manifest", "inputs.txt", *args]
    monkeypatch.setattr(sys, "argv", argv)
    return docker_base_contract.main()


@pytest.mark.parametrize(
    ("case", "digest", "err", "publish", "main_hit"),
    [
        ("contract-tag-hit", f"sha256:{'1' * 64}", None, "false", False),
        ("fallback-to-main", f"sha256:{'3' * 64}", None, "false", True),
        ("contract-label-mismatch", None, "label mismatch", "true", False),
        ("contract-registry-error", None, "503 Service Unavailable", "true", False),
        ("fallback-label-mismatch", None, "label mismatch", "true", True),
    ],
)
def test_contract_tag_resolution_fallback_and_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    digest: str | None,
    err: str | None,
    publish: str,
    main_hit: bool,
) -> None:
    repo = _metadata_repo(tmp_path)
    c = docker_base_contract.contract(repo, "inputs.txt")
    base = "ghcr.io/boldaxolotl/booley-sandbox-base"
    c_ref = f"{base}:contract-{c}"
    m_lbl = "older" if case in {"contract-tag-hit", "fallback-label-mismatch"} else c
    replies = registry_replies(
        registry_image(_BASE_REFERENCE, {_LABEL: m_lbl}, index="3" * 64, image="4" * 64)
    )
    if case in {"fallback-to-main", "fallback-label-mismatch"}:
        replies[f"imagetools inspect {c_ref}"] = (1, f"ERROR: {c_ref}: not found")
    elif case == "contract-registry-error":
        replies[f"imagetools inspect {c_ref}"] = (1, "503 Service Unavailable")
    else:
        lbl = c if case == "contract-tag-hit" else "wrong"
        replies |= registry_replies(
            registry_image(c_ref, {_LABEL: lbl}, index="1" * 64, image="2" * 64)
        )
    docker = install_fake_docker(tmp_path / "bin", monkeypatch, replies)
    r_out, p_out = repo / "r.out", repo / "p.out"
    r_args = ("--try-contract-tag", "--resolver", "remote", "--resolve-image", _BASE_REFERENCE)
    rc = _run_cli(monkeypatch, repo, *r_args, "--github-output", str(r_out))
    out, stderr = capsys.readouterr()
    probed = [x[3] for x in docker.calls if x[:3] == ["buildx", "imagetools", "inspect"]]
    assert probed[0] == c_ref and (_BASE_REFERENCE in probed) is main_hit
    if digest is not None:
        want = f"{base}@{digest}"
        assert (rc, out.strip()) == (0, want)
        assert f"image={want}" in r_out.read_text(encoding="utf-8").splitlines()
    else:
        assert rc == 2 and err and err in stderr and not r_out.exists()
    p_args = ("--try-contract-tag", "--publish-decision", _BASE_REFERENCE, "--github-output")
    assert _run_cli(monkeypatch, repo, *p_args, str(p_out)) == 0
    assert f"publish={publish}" in p_out.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--resolver", "remote", "--resolve-image", f"ghcr.io/acme/base@{_INDEX_DIGEST}"], "tag"),
        (["--publish-decision", f"ghcr.io/acme/base@{_INDEX_DIGEST}"], "tag"),
        (["--resolver", "pull", "--resolve-image", _REFERENCE], "--resolver remote"),
        (["--resolver", "shadow", "--resolve-image", _REFERENCE], "--resolver remote"),
        ([], "--resolve-image or --publish-decision"),
    ],
    ids=["resolve-digest", "publish-digest", "resolver-pull", "resolver-shadow", "standalone"],
)
def test_try_contract_tag_rejects_invalid_cli_combinations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
    message: str,
) -> None:
    repo = _metadata_repo(tmp_path)
    assert _run_cli(monkeypatch, repo, "--try-contract-tag", *extra) == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("bad_contract", ["", "a/b", "x" * 120])
def test_contract_tag_rejects_invalid_contract_value(bad_contract: str) -> None:
    with pytest.raises(ValueError, match="invalid contract tag value"):
        docker_base_contract.resolve_image_remote(
            _BASE_REFERENCE, bad_contract, try_contract_tag=True
        )
    with pytest.raises(ValueError, match="invalid contract tag value"):
        docker_base_contract.publish_needed(_BASE_REFERENCE, bad_contract, try_contract_tag=True)
