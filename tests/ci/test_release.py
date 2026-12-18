"""Contracts for the release tool: set the release version and check its surfaces."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from tests.ci.https_opener_fake import Answer, HttpsOpenerFake
from tests.conftest import add_git_command_config, running_as_root
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.git_support import commit_files, git, repository
from tests.path_tool_fake import PathToolFake
from tests.subprocess_budget import SUBPROCESS_TIMEOUT_S, run_bounded_child

_REPOSITORY = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPOSITORY / ".github/scripts"))

import release
import release_github
from demo_contract_codec import load_contract

_SCRIPT = _REPOSITORY / ".github/scripts/release.py"
_REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"
_NOTES = "\n- Fixed a thing.\n"


def _url(version: str, repository_name: str = "booley") -> str:
    # Built here so that this module is never itself a carrier of a tag-pinned URL.
    return (
        f"https://raw.githubusercontent.com/boldaxolotl/{repository_name}/"
        f"v{version}/crates/bwave/schema/bwave.json"
    )


def _tree(version: str) -> dict[str, str]:
    """Every release surface at *version*; the ``memchr`` dependency stays at 1.2.2."""
    return {
        "VERSION": f"{version}\n",
        "crates/bwave/Cargo.toml": (
            f'[package]\nname = "bwave"\nversion = "{version}"\n\n'
            '[dependencies]\nmemchr = { version = "1.2.2" }\n'
        ),
        "crates/bwave/Cargo.lock": (
            "version = 4\n\n"
            f'[[package]]\nname = "bwave"\nversion = "{version}"\n'
            'dependencies = [\n "memchr",\n]\n\n'
            f'[[package]]\nname = "memchr"\nversion = "1.2.2"\nsource = "{_REGISTRY}"\n'
        ),
        "crates/bwave/fuzz/Cargo.lock": (
            "version = 4\n\n"
            f'[[package]]\nname = "bwave"\nversion = "{version}"\n'
            'dependencies = [\n "memchr",\n]\n\n'
            '[[package]]\nname = "bwave-fuzz"\nversion = "0.0.0"\n'
            'dependencies = [\n "bwave",\n]\n\n'
            f'[[package]]\nname = "memchr"\nversion = "1.2.2"\nsource = "{_REGISTRY}"\n'
        ),
        "crates/bwave/src/output.rs": f'const SCHEMA: &str =\n    "{_url(version)}";\n',
        "crates/bwave/schema/bwave.json": f'{{\n  "$id": "{_url(version)}"\n}}\n',
        # Found by discovery only, whatever the case of the repository name.
        "docs/reference.md": f"Schema: <{_url(version, 'Booley')}>\n",
        "THIRD_PARTY_NOTICES.md": (
            "The dependency versions below describe the lockfile at\n"
            f"Booley {version}. Where a crate offers a choice of licenses.\n"
        ),
        "CHANGELOG.md": f"# Changelog\n\n## Unreleased\n\n## 1.2.3 - 02 JAN 2026\n{_NOTES}",
    }


def _commit(tmp_path: Path, files: dict[str, str]) -> Path:
    repo = repository(tmp_path / "repo")
    commit_files(repo, dict(files))
    return repo


def _contents(repo: Path, names: dict[str, str]) -> dict[str, bytes]:
    return {name: (repo / name).read_bytes() for name in names}


def _encoded(files: dict[str, str]) -> dict[str, bytes]:
    return {name: text.encode() for name, text in files.items()}


def _release(*args: str) -> subprocess.CompletedProcess[str]:
    return run_bounded_child([sys.executable, str(_SCRIPT), *args])


def _run(repo: Path, command: str, target: str, *extra: str) -> subprocess.CompletedProcess[str]:
    return _release("--repo", str(repo), command, "--target", target, *extra)


def test_set_version_updates_every_surface_and_check_sync_passes(tmp_path: Path) -> None:
    repo = _commit(tmp_path, _tree("1.2.2"))

    result = _run(repo, "set-version", "1.2.3")

    assert result.returncode == 0, result.stderr
    assert _contents(repo, _tree("1.2.3")) == _encoded(_tree("1.2.3"))
    checked = _run(repo, "check-sync", "1.2.3")
    assert checked.returncode == 0, checked.stderr


@pytest.mark.parametrize(
    ("label", "name"),
    [
        ("VERSION", "VERSION"),
        ("bwave package version", "crates/bwave/Cargo.toml"),
        ("bwave lockfile entry", "crates/bwave/Cargo.lock"),
        ("bwave fuzz lockfile entry", "crates/bwave/fuzz/Cargo.lock"),
        ("B-Wave schema URL", "crates/bwave/src/output.rs"),
        ("B-Wave schema URL", "crates/bwave/schema/bwave.json"),
        ("B-Wave schema URL", "docs/reference.md"),
        ("third-party notices release label", "THIRD_PARTY_NOTICES.md"),
    ],
)
def test_check_sync_names_the_disagreeing_surface(tmp_path: Path, label: str, name: str) -> None:
    files = _tree("1.2.3")
    files[name] = files[name].replace("1.2.3", "1.2.0")
    repo = _commit(tmp_path, files)

    result = _run(repo, "check-sync", "1.2.3")

    assert result.stderr.splitlines() == [f"{label} ({name}) holds 1.2.0, not 1.2.3"], (
        result.stderr
    )
    assert result.returncode == 2


@pytest.mark.parametrize(
    ("entry", "refusal"),
    [
        (
            f'[[package]]\nname = "bwave"\nversion = "1.2.2"\nsource = "{_REGISTRY}"\n',
            f"bwave 1.2.2 ({_REGISTRY})",
        ),
        ('[[patch.unused]]\nname = "bwave"\nversion = "1.2.2"\n', "content outside [[package]]"),
    ],
)
def test_set_version_refuses_a_lockfile_change_to_a_dependency(
    tmp_path: Path, entry: str, refusal: str
) -> None:
    files = _tree("1.2.2")
    files["crates/bwave/Cargo.lock"] += f"\n{entry}"
    repo = _commit(tmp_path, files)

    result = _run(repo, "set-version", "1.2.3")

    assert refusal in result.stderr, result.stderr
    assert result.returncode == 2
    assert _contents(repo, files) == _encoded(files)


@pytest.mark.parametrize(
    ("target", "refusal"),
    [
        ("1.2.3-rc.1", "unsupported version '1.2.3-rc.1'"),
        ("1.2.2", "target 1.2.2 is not greater than VERSION 1.2.2"),
        ("1.2.1", "target 1.2.1 is not greater than VERSION 1.2.2"),
    ],
)
def test_set_version_refuses_a_target_not_above_version(
    tmp_path: Path, target: str, refusal: str
) -> None:
    files = _tree("1.2.2")
    repo = _commit(tmp_path, files)

    result = _run(repo, "set-version", target)

    assert refusal in result.stderr, result.stderr
    assert result.returncode == 2
    assert _contents(repo, files) == _encoded(files)


@pytest.mark.parametrize(
    ("label", "name", "text"),
    [
        (
            "B-Wave schema URL",
            "crates/bwave/src/output.rs",
            'const SCHEMA: &str =\n    "https://raw.githubusercontent.com/boldaxolotl/booley/'
            'abc1234/crates/bwave/schema/bwave.json";\n',
        ),
        (
            "third-party notices release label",
            "THIRD_PARTY_NOTICES.md",
            "The dependency versions below describe the current lockfile.\n",
        ),
        (
            # The inherited version must not make the edit run into a dependency table.
            "bwave package version",
            "crates/bwave/Cargo.toml",
            '[package]\nname = "bwave"\nversion.workspace = true\n'
            '  [dependencies.memchr]\nversion = "1.2.3"\n',
        ),
    ],
)
def test_a_surface_without_its_version_is_refused(
    tmp_path: Path, label: str, name: str, text: str
) -> None:
    files = {**_tree("1.2.3"), name: text}
    repo = _commit(tmp_path, files)

    checked = _run(repo, "check-sync", "1.2.3")
    expected = [f"{label} ({name}) holds nothing, not 1.2.3"]
    assert checked.stderr.splitlines() == expected, checked.stderr
    assert checked.returncode == 2

    result = _run(repo, "set-version", "1.2.4")
    assert f"{label} ({name}) holds no version" in result.stderr, result.stderr
    assert result.returncode == 2
    assert _contents(repo, files) == _encoded(files)


@pytest.mark.skipif(running_as_root(), reason="needs a directory that refuses writes")
def test_set_version_can_be_rerun_after_a_failed_write(tmp_path: Path) -> None:
    repo = _commit(tmp_path, _tree("1.2.2"))
    locked = repo / "crates/bwave/schema"
    locked.chmod(0o500)
    try:
        failed = _run(repo, "set-version", "1.2.3")
    finally:
        locked.chmod(0o700)

    assert failed.returncode == 2, failed.stderr
    assert (repo / "VERSION").read_bytes() == b"1.2.2\n"
    rerun = _run(repo, "set-version", "1.2.3")
    assert rerun.returncode == 0, rerun.stderr
    assert _contents(repo, _tree("1.2.3")) == _encoded(_tree("1.2.3"))


@pytest.mark.parametrize(
    "name", ["crates/bwave/Cargo.toml", "crates/bwave/Cargo.lock", "crates/bwave/fuzz/Cargo.lock"]
)
def test_check_sync_names_the_file_it_cannot_parse(tmp_path: Path, name: str) -> None:
    repo = _commit(tmp_path, {**_tree("1.2.3"), name: "<<<<<<< HEAD\n"})

    result = _run(repo, "check-sync", "1.2.3")

    assert f"{name}: not valid TOML" in result.stderr, result.stderr
    assert result.returncode == 2


def test_check_sync_refuses_when_it_cannot_search_for_urls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Not a Git repository: discovery must fail, not report that nothing else carries a URL.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    plain = tmp_path / "plain"
    plain.mkdir()

    result = _run(plain, "check-sync", "1.2.3")

    assert "cannot search for B-Wave schema URLs" in result.stderr, result.stderr
    assert result.returncode == 2


def test_check_sync_passes_on_this_repository() -> None:
    version = (_REPOSITORY / "VERSION").read_text(encoding="utf-8").strip()

    result = _release("check-sync", "--target", version)

    assert result.returncode == 0, result.stderr


def test_check_sync_with_notes_fails_when_notes_differ(tmp_path: Path) -> None:
    repo = _commit(tmp_path, _tree("1.2.3"))
    notes = tmp_path / "notes.md"
    notes.write_bytes(b"\n- Something else.\n")

    differing = _run(repo, "check-sync", "1.2.3", "--notes-file", str(notes))
    assert "differ from changelog entry 1.2.3" in differing.stderr, differing.stderr
    assert differing.returncode == 2

    notes.write_bytes(_NOTES.encode())
    matching = _run(repo, "check-sync", "1.2.3", "--notes-file", str(notes))
    assert matching.returncode == 0, matching.stderr


_DEMO_URL = "https://github.com/boldaxolotl/booley-prj-picorv32.git"
_IMAGE = "ghcr.io/boldaxolotl/booley-sandbox-riscv"
_INDEX = "sha256:" + "a" * 64
_PLATFORM_MANIFEST = "sha256:" + "c" * 64
_PINNED = f"{_IMAGE}:1.2.3@{_INDEX}"
_TAG_PIN = f"{_IMAGE}:0.5.1"
_DIGEST_PIN = f"{_IMAGE}@sha256:" + "b" * 64
_DOCKERFILE = "fly/Dockerfile"
_DEMO_GUARD = ".github/scripts/confidential_content_guard.py"
_BRANCH = "repin/booley-1.2.3"
_PR_URL = "https://github.com/boldaxolotl/booley-prj-picorv32/pull/7"
_RELEASE_CALL = ["api", "--method", "GET", "repos/boldaxolotl/booley/releases/tags/v1.2.3"]
# Stands for the demo repository's own guard: logs what it was given and exits as told.
_GUARD_STUB = """\
import json, os, subprocess, sys

args, records = sys.argv[1:], sys.stdin.read()
found = subprocess.run(
    ["git", "-C", args[1], "cat-file", "-e", records.split()[1]], check=False, timeout=60
).returncode == 0
entry = {{
    "args": args,
    "records": records,
    "env": sorted(os.environ),
    "config_b64": os.environ.get("BOOLEY_LEAK_GUARD_CONFIG_B64"),
    "config_path": os.environ.get("BOOLEY_LEAK_GUARD_CONFIG"),
    "found": found,
}}
with open({log!r}, "a", encoding="utf-8") as handle:
    handle.write(json.dumps(entry) + "\\n")
raise SystemExit({code})
"""


def _dockerfile(image: str) -> str:
    """CRLF, a comment, and an unrelated FROM around the pin's --platform and AS."""
    return (
        "# syntax=docker/dockerfile:1\r\n"
        f"FROM {_IMAGE}-tools:0.0.1 AS tools\r\n"
        f"FROM --platform=linux/amd64 {image} AS demo\r\n"
        "COPY --from=tools /bin/sh /bin/sh\r\n"
    )


class _Demo(NamedTuple):
    booley: Path
    remote: Path
    guard_log: Path
    gh: PathToolFake
    docker: FakeDocker


def _registry(missing: bool) -> dict[str, tuple[int, str]]:
    if missing:
        return {"buildx imagetools inspect": (1, f"ERROR: {_IMAGE}:1.2.3: not found")}
    manifest = "application/vnd.oci.image.manifest.v1+json"
    index = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "digest": _INDEX,
        "manifests": [
            {
                "mediaType": manifest,
                "digest": _PLATFORM_MANIFEST,
                "platform": {"os": "linux", "architecture": "amd64"},
            }
        ],
    }
    config = {"mediaType": "application/vnd.oci.image.config.v1+json", "digest": _INDEX}
    raw = {"schemaVersion": 2, "mediaType": manifest, "config": config}
    labels = {"org.opencontainers.image.version": "1.2.3"}
    image = {"os": "linux", "architecture": "amd64", "config": {"Labels": labels}}
    return {
        "buildx imagetools inspect {{json .Manifest}}": (0, json.dumps(index)),
        "buildx imagetools inspect --raw": (0, json.dumps(raw)),
        "buildx imagetools inspect {{json .Image}}": (0, json.dumps(image)),
    }


def _sealed_booley(tmp_path: Path, term: str) -> Path:
    """A Booley repository whose real guard refuses *term*."""
    repo = repository(tmp_path / "booley")
    (repo / ".github").mkdir()
    config = f'[guard]\nallowed_authors = ["A <a@example.invalid>"]\nwords = ["{term}"]\n'
    (repo / ".git/booley-leak-guard.toml").write_bytes(config.encode())
    guard = str(_REPOSITORY / ".github/scripts/confidential_content_guard.py")
    run_bounded_child([sys.executable, guard, "--repo", str(repo), "seal-config"], check=True)
    return repo


def _demo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    image: str = _TAG_PIN,
    guard_code: int = 0,
    term: str = "zzqx-forbidden-codename",
    release: bool = True,
    image_tag: bool = True,
    pr_code: int = 0,
) -> _Demo:
    """A demo repository, a Booley repository, and fakes of ``gh`` and ``docker``."""
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("BOOLEY_LEAK_GUARD_CONFIG", raising=False)
    monkeypatch.delenv("BOOLEY_LEAK_GUARD_CONFIG_B64", raising=False)
    monkeypatch.setenv("BOOLEY_LEAK_GUARD_KEY_DIR", str(tmp_path / "keys"))
    booley = _sealed_booley(tmp_path, term)
    remote = repository(tmp_path / "demo")
    log = tmp_path / "demo-guard.jsonl"
    stub = _GUARD_STUB.format(log=str(log), code=guard_code)
    commit_files(remote, {_DOCKERFILE: _dockerfile(image), _DEMO_GUARD: stub})
    # Only the fixture remote is reachable: any other URL needs a refused protocol.
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    add_git_command_config(monkeypatch, f"url.{remote.as_posix()}.insteadOf", _DEMO_URL)
    gh = PathToolFake.install(tmp_path / "gh", "gh", monkeypatch)
    if release:
        gh.answer("api", stdout=json.dumps({"tag_name": "v1.2.3"}))
    else:
        gh.answer("api", stderr="gh: Not Found (HTTP 404)\n", returncode=1)
    gh.answer("pr", "create", stdout=f"{_PR_URL}\n", returncode=pr_code, reads_input=True)
    docker = install_fake_docker(tmp_path / "docker", monkeypatch, _registry(not image_tag))
    return _Demo(booley, remote, log, gh, docker)


def _repin(demo: _Demo, *extra: str) -> subprocess.CompletedProcess[str]:
    identity = ("--git-name", "Release Bot", "--git-email", "bot@example.invalid")
    return _release(
        "--repo", str(demo.booley), "repin-demo", "--target", "1.2.3", *identity, *extra
    )


def _refs(demo: _Demo) -> str:
    return git(demo.remote, "for-each-ref", "--format=%(refname) %(objectname)")


def _blob(repo: Path, revision: str) -> bytes:
    command = ["git", "-C", str(repo), "cat-file", "blob", f"{revision}:{_DOCKERFILE}"]
    return subprocess.run(
        command, capture_output=True, check=True, timeout=SUBPROCESS_TIMEOUT_S
    ).stdout


@pytest.mark.parametrize("image", [_TAG_PIN, _DIGEST_PIN], ids=["tag", "digest"])
def test_repin_demo_pins_only_the_image_by_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, image: str
) -> None:
    demo = _demo(tmp_path, monkeypatch, image=image)
    main = git(demo.remote, "rev-parse", "main")
    monkeypatch.setenv("GH_TOKEN", "token")
    monkeypatch.setenv("BOOLEY_LEAK_GUARD_KEY_B64", "key")
    monkeypatch.setenv("BOOLEY_LEAK_GUARD_CONFIG", "   \t ")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Somebody Else")

    result = _repin(demo, "--push")

    assert result.returncode == 0, result.stderr
    assert _blob(demo.remote, _BRANCH) == _dockerfile(_PINNED).encode()
    assert git(demo.remote, "diff", "--name-only", "main", _BRANCH) == _DOCKERFILE
    author = git(demo.remote, "log", "-1", "--format=%an <%ae>|%cn <%ce>", _BRANCH)
    assert author == "|".join(["Release Bot <bot@example.invalid>"] * 2)
    assert git(demo.remote, "rev-parse", "main") == main
    head = git(demo.remote, "rev-parse", _BRANCH)
    scan = json.loads(demo.guard_log.read_text(encoding="utf-8"))
    assert scan["args"][2:] == ["pre-push"]
    assert scan["records"] == f"refs/heads/{_BRANCH} {head} refs/heads/main {main}\n"
    assert scan["found"]
    assert scan["config_path"] is None
    assert scan["config_b64"] is not None
    assert "zzqx-forbidden-codename" in base64.b64decode(scan["config_b64"]).decode("utf-8")
    assert not {"GH_TOKEN", "BOOLEY_LEAK_GUARD_KEY_B64", "BOOLEY_LEAK_GUARD_KEY_DIR"} & set(
        scan["env"]
    )
    (call,) = [call for call in demo.gh.calls() if call.args[0] == "pr"]
    # Acceptance contract of #6134: the public pull request body names the Fly demo image.
    assert "Fly demo image" in (call.input or "")
    created = call.args
    assert created[:2] == ["pr", "create"]
    assert created[created.index("--repo") + 1] == "boldaxolotl/booley-prj-picorv32"
    assert created[created.index("--head") + 1] == _BRANCH
    lines = result.stdout.splitlines()
    assert {f"old_image={image}", f"pull_request={_PR_URL}", "pull_request_number=7"} <= set(lines)


@pytest.mark.parametrize(
    ("mode", "config_env"),
    [
        ("key-b64-only", {}),
        ("explicit-config-path", {"BOOLEY_LEAK_GUARD_CONFIG": "/custom/vocab.toml"}),
        ("explicit-config-b64", {"BOOLEY_LEAK_GUARD_CONFIG_B64": "Y3VzdG9t"}),
    ],
    ids=["key-b64-only", "explicit-config-path", "explicit-config-b64"],
)
def test_repin_demo_unseals_via_key_b64_and_preserves_explicit_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, config_env: dict[str, str]
) -> None:
    demo = _demo(tmp_path, monkeypatch)
    (key_file,) = list((tmp_path / "keys").iterdir())
    monkeypatch.setenv("BOOLEY_LEAK_GUARD_KEY_B64", key_file.read_text(encoding="ascii").strip())
    empty_keys = tmp_path / "empty-keys"
    empty_keys.mkdir()
    monkeypatch.setenv("BOOLEY_LEAK_GUARD_KEY_DIR", str(empty_keys))
    for k, v in config_env.items():
        monkeypatch.setenv(k, v)

    result = _repin(demo)

    assert result.returncode == 0, result.stderr
    scan = json.loads(demo.guard_log.read_text(encoding="utf-8"))
    assert not {"GH_TOKEN", "BOOLEY_LEAK_GUARD_KEY_B64", "BOOLEY_LEAK_GUARD_KEY_DIR"} & set(
        scan["env"]
    )
    if mode == "key-b64-only":
        assert scan["config_path"] is None
        assert "zzqx-forbidden-codename" in base64.b64decode(scan["config_b64"]).decode("utf-8")
    elif mode == "explicit-config-path":
        assert scan["config_path"] == "/custom/vocab.toml"
        assert scan["config_b64"] is None
    else:
        assert scan["config_b64"] == "Y3VzdG9t"


def test_repin_demo_without_push_writes_nothing_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    demo = _demo(tmp_path, monkeypatch)
    before = _refs(demo)

    result = _repin(demo)

    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert {f"old_image={_TAG_PIN}", f"new_image={_PINNED}", "push=skipped"} <= set(lines)
    assert _refs(demo) == before
    assert [call.args for call in demo.gh.calls()] == [_RELEASE_CALL]
    assert all(call[:3] == ["buildx", "imagetools", "inspect"] for call in demo.docker.calls)


def _unchanged(remote: Path) -> None:
    pass


def _existing_branch(remote: Path) -> None:
    # At the base commit, where a plain push would fast-forward it.
    git(remote, "branch", _BRANCH)


def _symlink_dockerfile(remote: Path) -> None:
    (remote / _DOCKERFILE).rename(remote / "fly/elsewhere")
    (remote / _DOCKERFILE).symlink_to("elsewhere")
    commit_files(remote, {})


def _second_from(line: str) -> Callable[[Path], None]:
    def change(remote: Path) -> None:
        commit_files(remote, {_DOCKERFILE: _dockerfile(_TAG_PIN) + line})

    return change


def _missing_dockerfile(remote: Path) -> None:
    commit_files(remote, {_DOCKERFILE: None})


def _rewrite_line_endings(remote: Path) -> None:
    # The demo's own attribute makes ``git add`` rewrite every CRLF line. It is added
    # alone, so the committed Dockerfile keeps CRLF.
    (remote / ".gitattributes").write_bytes(b"fly/Dockerfile text eol=lf\n")
    git(remote, "add", "--", ".gitattributes")
    git(remote, "commit", "-q", "-m", "attributes")


@pytest.mark.parametrize(
    ("setup", "change", "step"),
    [
        pytest.param(
            {"release": False}, _unchanged, "check the GitHub Release", id="missing-release"
        ),
        pytest.param(
            {"image_tag": False}, _unchanged, "resolve the Sandbox Image", id="missing-image-tag"
        ),
        pytest.param(
            {"image": _PINNED},
            _unchanged,
            "rewrite the image: the demo is already pinned to",
            id="already-pinned",
        ),
        pytest.param(
            {"image": "ghcr.io/other/image:1"},
            _unchanged,
            f"rewrite the image: no FROM in fly/Dockerfile names {_IMAGE}",
            id="foreign-image",
        ),
        pytest.param(
            {"image": _IMAGE},
            _unchanged,
            f"rewrite the image: image '{_IMAGE}' is not a pin",
            id="not-a-pin",
        ),
        pytest.param(
            {},
            _second_from(f"FROM {_TAG_PIN} AS second\r\n"),
            "rewrite the image: 2 FROM lines in fly/Dockerfile",
            id="two-sandbox-froms",
        ),
        pytest.param(
            {},
            _second_from(f"FROM \\\r\n  {_TAG_PIN} AS second\r\n"),
            "rewrite the image: fly/Dockerfile continues a FROM",
            id="continued-from",
        ),
        pytest.param(
            {},
            _missing_dockerfile,
            "rewrite the image: the demo holds no fly/Dockerfile",
            id="missing-dockerfile",
        ),
        pytest.param({}, _rewrite_line_endings, "commit", id="rewritten-line-endings"),
        pytest.param({"guard_code": 1}, _unchanged, "scan the commit", id="demo-guard"),
        pytest.param(
            {"term": "booley-sandbox-riscv"},
            _unchanged,
            "scan the pull request text",
            id="booley-guard",
        ),
        pytest.param({}, _existing_branch, "clone the demo", id="existing-branch"),
        pytest.param(
            {},
            _symlink_dockerfile,
            "rewrite the image: fly/Dockerfile is a symbolic link",
            id="symlinked-dockerfile",
        ),
    ],
)
def test_repin_demo_failure_writes_nothing_remote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    setup: dict[str, Any],
    change: Callable[[Path], None],
    step: str,
) -> None:
    demo = _demo(tmp_path, monkeypatch, **setup)
    change(demo.remote)
    before = _refs(demo)

    result = _repin(demo, "--push")

    assert f"repin demo failed at {step}" in result.stderr, result.stderr
    assert result.returncode == 2
    assert _refs(demo) == before
    assert not [call for call in demo.gh.calls() if call.args[0] == "pr"]


def test_repin_demo_names_the_pushed_branch_when_the_pull_request_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    demo = _demo(tmp_path, monkeypatch, pr_code=1)
    main = git(demo.remote, "rev-parse", "main")

    result = _repin(demo, "--push")

    assert "repin demo failed at open the pull request: " in result.stderr, result.stderr
    assert f"opened for {_BRANCH}, delete that branch" in result.stderr, result.stderr
    assert result.returncode == 2
    assert _blob(demo.remote, _BRANCH) == _dockerfile(_PINNED).encode()
    assert git(demo.remote, "rev-parse", "main") == main


def test_repin_demo_help_names_the_fly_demo_image() -> None:
    """Public CLI contract (#6134): ``repin-demo --help`` names the target it rewrites."""
    result = _release("repin-demo", "--help")

    assert result.returncode == 0, result.stderr
    assert "Fly demo image" in result.stdout
    assert "fly/Dockerfile" in result.stdout
    assert ".devcontainer" not in result.stdout


def test_repin_demo_refuses_a_malformed_version_first(tmp_path: Path) -> None:
    identity = ("--git-name", "Release Bot", "--git-email", "bot@example.invalid")

    result = _release("--repo", str(tmp_path), "repin-demo", "--target", "1.2", *identity)

    assert "repin demo failed at check the version: " in result.stderr, result.stderr
    assert result.returncode == 2


_CONTRACT = ".github/contracts/picorv32-demo.toml"
_MISSION = "qa/missions/picorv32/MISSION.md"
_NEW_COMMIT = "d" * 40


def _pins(commit: str) -> dict[str, str]:
    """Both files that pin the demo commit, beside upstream commits that must stay."""
    return {
        _CONTRACT: f'upstream_ref = "{"a" * 40}"\nproject_ref = "{commit}"\nschema = 3\n',
        _MISSION: (
            f"- Upstream RTL: https://github.com/YosysHQ/picorv32 @\n  `{'b' * 40}`.\n"
            "- Booley Directory: https://github.com/boldaxolotl/booley-prj-picorv32 @\n"
            f"  `{commit}`, cloned as `.booley`.\n"
        ),
    }


def _update_pins(repo: Path, commit: str) -> subprocess.CompletedProcess[str]:
    return _release("--repo", str(repo), "update-demo-pins", "--commit", commit)


def test_update_demo_pins_rewrites_both_pins_and_nothing_else(tmp_path: Path) -> None:
    repo = _commit(tmp_path, _pins("c" * 40))

    result = _update_pins(repo, _NEW_COMMIT)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [f"set {_CONTRACT}", f"set {_MISSION}"]
    assert _contents(repo, _pins(_NEW_COMMIT)) == _encoded(_pins(_NEW_COMMIT))


@pytest.mark.parametrize(
    ("missing", "commit", "refusal"),
    [
        pytest.param(
            _CONTRACT, _NEW_COMMIT, f"demo CI contract project_ref ({_CONTRACT})", id="contract"
        ),
        pytest.param(_MISSION, _NEW_COMMIT, f"QA mission Project pin ({_MISSION})", id="mission"),
        pytest.param(None, "D" * 40, f"demo commit '{'D' * 40}'", id="malformed-commit"),
    ],
)
def test_update_demo_pins_names_a_pin_it_cannot_find(
    tmp_path: Path, missing: str | None, commit: str, refusal: str
) -> None:
    files = _pins("c" * 40)
    if missing is not None:
        files[missing] = files[missing].replace("c" * 40, "main")
    repo = _commit(tmp_path, files)

    result = _update_pins(repo, commit)

    assert refusal in result.stderr, result.stderr
    assert result.returncode == 2
    assert _contents(repo, files) == _encoded(files)


def test_update_demo_pins_finds_the_repository_pins(tmp_path: Path) -> None:
    for name in (_CONTRACT, _MISSION):
        copy = tmp_path / name
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes((_REPOSITORY / name).read_bytes())
    before = load_contract(tmp_path / _CONTRACT)

    result = _update_pins(tmp_path, _NEW_COMMIT)

    assert result.returncode == 0, result.stderr
    assert load_contract(tmp_path / _CONTRACT) == replace(before, project_ref=_NEW_COMMIT)
    assert (tmp_path / _MISSION).read_text(encoding="utf-8").count(_NEW_COMMIT) == 1


def test_qa_upstream_pins_match_the_demo_contract() -> None:
    expected = load_contract(_REPOSITORY / _CONTRACT).upstream_ref

    assert release.disagreements(_REPOSITORY, expected, list(release.UPSTREAM_PINS)) == []


_NEEDS_REFUSED_WRITES = pytest.mark.skipif(
    running_as_root(), reason="needs a directory that refuses writes"
)
_FRAGMENT = "changelog.d/10.fix.md"
_PREPARED_NOTES = "\n### Bug fixes\n\n- Prepared.\n\n"


def _unprepared() -> dict[str, str]:
    """A release tree at 1.2.3 with one fragment waiting for the cut."""
    return {**_tree("1.2.3"), _FRAGMENT: "- Prepared.\n"}


def _snapshot(repo: Path) -> dict[str, bytes]:
    """Every file under *repo*, ``.git`` included."""
    return {
        path.relative_to(repo).as_posix(): path.read_bytes()
        for path in repo.rglob("*")
        if path.is_file()
    }


def test_prepare_sets_every_surface_cuts_the_entry_and_writes_the_notes(tmp_path: Path) -> None:
    repo = _commit(tmp_path, _unprepared())
    notes = tmp_path / "out/notes.md"

    result = _run(repo, "prepare", "1.2.4", "--notes-file", str(notes))

    assert result.returncode == 0, result.stderr
    surfaces = _tree("1.2.4")
    del surfaces["CHANGELOG.md"]
    assert _contents(repo, surfaces) == _encoded(surfaces)
    assert not (repo / _FRAGMENT).exists()
    assert notes.read_bytes() == _PREPARED_NOTES.encode()
    checked = _run(repo, "check-sync", "1.2.4", "--notes-file", str(notes))
    assert checked.returncode == 0, checked.stderr


def test_prepare_dry_run_prints_the_result_and_writes_nothing(tmp_path: Path) -> None:
    repo = _commit(tmp_path, _unprepared())
    before = _snapshot(repo)
    # Every bytecode file the child writes, its checkout's included, lands under here.
    cache = tmp_path / "pycache"
    env = {**os.environ, "PYTHONPYCACHEPREFIX": str(cache)}
    env.pop("PYTHONDONTWRITEBYTECODE", None)

    argv = [sys.executable, str(_SCRIPT), "--repo", str(repo), "prepare"]
    result = run_bounded_child([*argv, "--target", "1.2.4", "--dry-run"], env=env)

    assert result.returncode == 0, result.stderr
    assert _snapshot(repo) == before
    checkout = cache / _REPOSITORY.relative_to(_REPOSITORY.anchor)  # the prefix mirrors paths
    assert not list(checkout.rglob("*.pyc"))
    assert result.stdout.splitlines()[0] == "version 1.2.4"
    assert "-1.2.3\n+1.2.4\n" in result.stdout, result.stdout
    assert "+## 1.2.4 - " in result.stdout, result.stdout
    assert "--- a/changelog.d/10.fix.md\n+++ /dev/null\n" in result.stdout, result.stdout
    assert result.stdout.endswith(f"notes:\n{_PREPARED_NOTES}"), result.stdout


def test_prepare_dry_run_marks_a_missing_final_newline(tmp_path: Path) -> None:
    repo = _commit(tmp_path, {**_tree("1.2.3"), _FRAGMENT: "- Prepared."})

    result = _run(repo, "prepare", "1.2.4", "--dry-run")

    assert result.returncode == 0, result.stderr
    assert "-- Prepared.\n\\ No newline at end of file\n" in result.stdout, result.stdout


@pytest.mark.parametrize(
    ("changes", "notes", "expected"),
    [
        pytest.param(
            {_FRAGMENT: None},
            "notes.md",
            ["prepare step 'cut' failed: no changelog fragments selected for 1.2.4"],
            id="no-fragment",
        ),
        pytest.param(
            {"changelog.d/10.md": "- Unnamed kind.\n"},
            "notes.md",
            ["prepare step 'cut' failed", "missing kind"],
            id="malformed-fragment",
        ),
        pytest.param(
            {"THIRD_PARTY_NOTICES.md": "The current lockfile.\n"},
            "notes.md",
            ["prepare step 'set-version' failed", "holds no version"],
            id="surface-without-version",
        ),
        pytest.param(
            {}, "repo/changelog.d", ["prepare step 'extract' failed"], id="notes-is-a-directory"
        ),
        pytest.param(
            {}, "repo/VERSION/notes.md", ["prepare step 'extract' failed"], id="notes-under-a-file"
        ),
        pytest.param(
            {},
            "repo/changelog.d/notes.md",
            ["prepare step 'extract' failed"],
            id="notes-among-fragments",
        ),
        pytest.param(
            {},
            "repo/CHANGELOG.md",
            ["prepare step 'extract' failed", "reads or writes"],
            id="notes-over-a-release-file",
        ),
        pytest.param(
            {"THIRD_PARTY_NOTICES.md": None},
            None,  # a dry run
            ["prepare step 'copy' failed"],
            id="dry-run-copy",
        ),
    ],
)
def test_prepare_failure_names_its_step_and_writes_nothing(
    tmp_path: Path, changes: dict[str, str | None], notes: str | None, expected: list[str]
) -> None:
    merged: dict[str, str | None] = {**_unprepared(), **changes}
    repo = _commit(tmp_path, {name: text for name, text in merged.items() if text is not None})
    before = _snapshot(repo)
    output = ["--dry-run"] if notes is None else ["--notes-file", str(tmp_path / notes)]

    result = _run(repo, "prepare", "1.2.4", *output)

    for text in expected:
        assert text in result.stderr, result.stderr
    assert result.returncode == 2
    assert _snapshot(repo) == before
    assert not (tmp_path / "notes.md").exists()


@_NEEDS_REFUSED_WRITES
def test_prepare_failure_after_cut_says_the_tree_is_partly_prepared(tmp_path: Path) -> None:
    repo = _commit(tmp_path, _unprepared())
    locked = repo / "crates/bwave/schema"
    locked.chmod(0o500)
    try:
        result = _run(repo, "prepare", "1.2.4", "--notes-file", str(tmp_path / "notes.md"))
    finally:
        locked.chmod(0o700)

    assert "prepare step 'set-version' failed" in result.stderr, result.stderr
    assert "is partly prepared" in result.stderr, result.stderr
    assert result.returncode == 2


@_NEEDS_REFUSED_WRITES
def test_prepare_refuses_an_unwritable_notes_directory_before_writing(tmp_path: Path) -> None:
    repo = _commit(tmp_path, _unprepared())
    before = _snapshot(repo)
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)

    result = _run(repo, "prepare", "1.2.4", "--notes-file", str(locked / "notes.md"))

    assert "prepare step 'extract' failed" in result.stderr, result.stderr
    assert "is not writable" in result.stderr, result.stderr
    assert result.returncode == 2
    assert _snapshot(repo) == before


@_NEEDS_REFUSED_WRITES
def test_prepare_dry_run_failure_says_the_working_tree_was_not_changed(tmp_path: Path) -> None:
    repo = _commit(tmp_path, _unprepared())
    before = _snapshot(repo)
    fragments = repo / "changelog.d"
    fragments.chmod(0o500)  # the copy keeps the mode, so the cut cannot delete its fragment
    try:
        result = _run(repo, "prepare", "1.2.4", "--dry-run")
    finally:
        fragments.chmod(0o700)

    assert "prepare step 'cut' failed" in result.stderr, result.stderr
    assert f"{repo} was not changed, restore nothing there" in result.stderr, result.stderr
    assert result.returncode == 2
    assert _snapshot(repo) == before


_TERM = "zzqx-forbidden-codename"
_RELEASE_REF = "refs/heads/release/1.2.3"
_RUN_URL = "https://github.com/boldaxolotl/booley/actions/runs/1"
_NEW_URL = "https://github.com/boldaxolotl/booley/issues/9"


class _Publisher(NamedTuple):
    repo: Path  # holds the sealed vocabulary and, one commit past ``origin``, the release
    origin: Path
    gh: PathToolFake


def _graphql_script(docs_postreview_prs: list[dict[str, Any]] | None = None) -> str:
    data = json.dumps(docs_postreview_prs or [])
    return (
        "import json\n"
        f"prs = json.loads({data!r})\n"
        "q = json.loads(text)['query']\n"
        "page = {'hasNextPage': False, 'endCursor': None}\n"
        "if 'docs-postreview-digest' in q:\n"
        "    rep = {'issues': {'nodes': [], 'pageInfo': page}}\n"
        "elif '\"release\"' in q:\n"
        "    rep = {'pullRequests': {'nodes': [], 'pageInfo': page}}\n"
        "else:\n"
        "    rep = {'pullRequests': {'nodes': prs, 'pageInfo': page}}\n"
        "stdout = json.dumps({'data': {'repository': rep}})\n"
    )


def _publisher(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    notes: str = _NOTES,
    issues: str = "[]",
    pr_code: int = 0,
    term: str = _TERM,
) -> _Publisher:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("BOOLEY_LEAK_GUARD_CONFIG", raising=False)
    monkeypatch.delenv("BOOLEY_LEAK_GUARD_CONFIG_B64", raising=False)
    monkeypatch.setenv("BOOLEY_LEAK_GUARD_KEY_DIR", str(tmp_path / "keys"))
    monkeypatch.setenv("BOOLEY_LEAK_GUARD_KEY_B64", "key")
    repo = _sealed_booley(tmp_path, term)
    files = _tree("1.2.3")
    files["CHANGELOG.md"] = files["CHANGELOG.md"].replace(_NOTES, notes)
    commit_files(repo, files)
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    git(repo, "push", "-q", "origin", "main")
    commit_files(repo, {"released.txt": "release\n"})
    gh = PathToolFake.install(tmp_path / "gh", "gh", monkeypatch)
    gh.answer("api", "graphql", reads_input=True, script=_graphql_script())
    gh.answer("pr", "create", stdout=f"{_PR_URL}\n", returncode=pr_code, reads_input=True)
    gh.answer("pr", "comment", reads_input=True)
    gh.answer("issue", "list", stdout=issues)
    gh.answer("issue", "create", stdout=f"{_NEW_URL}\n", reads_input=True)
    gh.answer("issue", "comment", reads_input=True)
    return _Publisher(repo, origin, gh)


def _open_release_pr(
    publisher: _Publisher, *, cutoff: str | None = None
) -> subprocess.CompletedProcess[str]:
    extra = ("--cutoff", cutoff) if cutoff is not None else ()
    return _release("--repo", str(publisher.repo), "open-release-pr", "--target", "1.2.3", *extra)


def _notify(
    publisher: _Publisher,
    stage: str,
    job_result: str,
    outcome: str,
    version: str,
    reason: str,
    *,
    assignee: str = "maintainer",
) -> subprocess.CompletedProcess[str]:
    return _release(
        *("--repo", str(publisher.repo), "notify", "--stage", stage),
        *("--job-result", job_result, "--outcome", outcome, "--version", version),
        *("--reason", reason, "--run-url", _RUN_URL, "--assignee", assignee),
    )


def _option(args: list[str], name: str) -> str:
    return args[args.index(name) + 1]


def test_open_release_pr_pushes_the_commit_and_describes_it_with_the_changelog_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publisher = _publisher(tmp_path, monkeypatch)
    commit_files(publisher.repo, {"docs/user/USAGE.md": "# Usage\n\n## Commands\n"})
    git(publisher.repo, "checkout", "-b", "doc-pr", "HEAD")
    commit_files(
        publisher.repo,
        {
            "docs/internals/ARCHITECTURE.md": "# Architecture\n\nUpdated.\n",
            "docs/user/USAGE.md": "# Usage\n\n## Commands\n\nUpdated.\n",
        },
    )
    git(publisher.repo, "checkout", "main")
    git(publisher.repo, "merge", "--no-ff", "doc-pr", "-m", "Merge pull request #42")
    merge_sha = git(publisher.repo, "rev-parse", "HEAD")
    pr_record = {
        "number": 42,
        "title": "Document architecture update",
        "url": "https://github.com/boldaxolotl/booley/pull/42",
        "mergedAt": "2026-11-12T08:00:00Z",
        "mergeCommit": {"oid": merge_sha},
    }
    publisher.gh.rules[0]["script"] = _graphql_script(docs_postreview_prs=[pr_record])
    publisher.gh.save()

    real_git = shutil.which("git")
    assert real_git is not None
    git_spy = PathToolFake.install(tmp_path / "git-spy", "git", monkeypatch)
    git_spy.answer(
        script=(
            "import subprocess\n"
            f"res = subprocess.run([{real_git!r}, *args], capture_output=True)\n"
            "stdout = res.stdout.decode('utf-8', errors='replace')\n"
            "stderr = res.stderr.decode('utf-8', errors='replace')\n"
            "returncode = res.returncode\n"
        )
    )

    result = _open_release_pr(publisher, cutoff="2026-11-16T06:00:00Z")
    git_calls = git_spy.calls()

    assert result.returncode == 0, result.stderr
    head = git(publisher.repo, "rev-parse", "HEAD")
    assert git(publisher.origin, "rev-parse", _RELEASE_REF) == head
    calls = publisher.gh.calls()
    # Exclude `git -C <repo> ...` invoked inside the confidential-content scanner itself.
    tool_git_calls = [c for c in git_calls if c.args and c.args[0] != "-C"]
    assert {"merge-base", "diff", "show", "rev-parse"} <= {c.args[0] for c in tool_git_calls}
    assert any("push" in c.args for c in tool_git_calls)
    for tool_call in [*calls, *tool_git_calls]:
        assert "BOOLEY_LEAK_GUARD_KEY_B64" not in tool_call.env
        assert "BOOLEY_LEAK_GUARD_KEY_DIR" not in tool_call.env
    (call,) = [c for c in calls if c.args[:2] == ["pr", "create"]]
    assert _option(call.args, "--head") == "release/1.2.3"
    assert _option(call.args, "--base") == "main"
    assert _option(call.args, "--label") == "release"
    assert _option(call.args, "--title") == "chore: release 1.2.3"
    assert call.input is not None
    assert call.input.startswith(f"{_NOTES}\n## Docs post-review\n")
    assert "<!-- docs-postreview cutoff=2026-11-16T06:00:00Z -->" in call.input
    assert "#### #42 Document architecture update" in call.input
    assert "- `docs/internals/ARCHITECTURE.md`: `default`" in call.input
    assert "- `docs/user/USAGE.md`: `default`" in call.input
    assert "- [ ] reviewed" in call.input
    assert "- [ ] needed edits" in call.input
    assert "### Edit rate" in call.input
    assert result.stdout.splitlines() == [
        "branch=release/1.2.3",
        f"candidate={head}",
        f"pull_request={_PR_URL}",
    ]


def _branch_exists(publisher: _Publisher) -> None:
    # At the base commit, where a plain push would fast-forward it.
    git(publisher.origin, "branch", "release/1.2.3", "main")


@pytest.mark.parametrize(
    ("pr_code", "step", "advice", "taken"),
    [
        pytest.param(0, "push the branch", "already exists on origin; delete it", True, id="push"),
        pytest.param(1, "open the pull request", "delete that branch", False, id="pull-request"),
    ],
)
def test_open_release_pr_failure_after_the_scan_names_its_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pr_code: int,
    step: str,
    advice: str,
    taken: bool,
) -> None:
    publisher = _publisher(tmp_path, monkeypatch, pr_code=pr_code)
    if taken:
        _branch_exists(publisher)

    result = _open_release_pr(publisher)

    assert f"open-release-pr failed at {step}: " in result.stderr, result.stderr
    assert advice in result.stderr, result.stderr
    assert result.returncode == 2
    pushed = git(publisher.origin, "rev-parse", _RELEASE_REF)
    assert pushed == git(publisher.repo, "rev-parse", "HEAD~1" if taken else "HEAD")
    writes = [c for c in publisher.gh.calls() if c.args[:2] == ["pr", "create"]]
    assert len(writes) == (0 if taken else 1)


@pytest.mark.parametrize(
    ("stage", "job_result", "outcome", "version", "issues", "title", "comment_on"),
    [
        pytest.param("readiness", "success", "hold", "1.2.3", "[]", None, None, id="hold"),
        pytest.param(
            "readiness",
            "success",
            "skip-for-cause",
            "1.2.3",
            "[]",
            "Release 1.2.3: readiness skipped for cause",
            None,
            id="skip",
        ),
        pytest.param(
            "prepare",
            "failure",
            "",
            "1.2.3",
            '[{"number": 8, "title": "Release 1.2.3: prepare failed"},'
            ' {"number": 7, "title": "Release 1.2.3: prepare failed"}]',
            "Release 1.2.3: prepare failed",
            "7",
            id="open-issue",
        ),
        pytest.param(
            "prepare",
            "cancelled",
            "",
            "1.2.3",
            '[{"number": 7, "title": "Release 1.2.2: prepare failed"}]',
            "Release 1.2.3: prepare failed",
            None,
            id="timeout",
        ),
        pytest.param(
            "readiness",
            "success",
            "fail",
            "1.2.3",
            "[]",
            "Release 1.2.3: readiness failed",
            None,
            id="fail",
        ),
        pytest.param(
            "readiness",
            "failure",
            "",
            "",
            "[]",
            "Release: readiness failed",
            None,
            id="no-version",
        ),
        pytest.param(
            "validation",
            "success",
            "fail",
            "1.2.3",
            "[]",
            "Release 1.2.3: validation failed",
            None,
            id="validation-fail",
        ),
        pytest.param(
            "foreign-commits",
            "success",
            "foreign",
            "1.2.3",
            "[]",
            "Release 1.2.3: foreign-commits failed",
            None,
            id="foreign-commits",
        ),
        pytest.param(
            "foreign-commits",
            "success",
            "clean",
            "1.2.3",
            "[]",
            None,
            None,
            id="foreign-commits-clean",
        ),
        pytest.param(
            "tag",
            "success",
            "refuse",
            "1.2.3",
            "[]",
            "Release 1.2.3: tag refused",
            None,
            id="tag-refuse",
        ),
        pytest.param(
            "repin",
            "failure",
            "",
            "1.2.3",
            "[]",
            "Release 1.2.3: repin failed",
            None,
            id="repin-fail",
        ),
    ],
)
def test_notify_reports_a_failure_or_skip_once_per_title(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    job_result: str,
    outcome: str,
    version: str,
    issues: str,
    title: str | None,
    comment_on: str | None,
) -> None:
    publisher = _publisher(tmp_path, monkeypatch, issues=issues)

    result = _notify(publisher, stage, job_result, outcome, version, "main is red")

    assert result.returncode == 0, result.stderr
    calls = publisher.gh.calls()
    assert not any("BOOLEY_LEAK_GUARD_KEY_B64" in call.env for call in calls)
    if title is None:
        assert not calls
        assert "notification=none" in result.stdout.splitlines()
        return
    listing, write = calls
    assert listing.args[:2] == ["issue", "list"]
    assert _option(listing.args, "--state") == "open"
    assert _option(listing.args, "--label") == "release"
    assert write.input is not None and _RUN_URL in write.input
    assert ("main is red" in write.input) == (job_result == "success")
    if comment_on is not None:
        assert write.args[:3] == ["issue", "comment", comment_on]
        return
    assert write.args[:2] == ["issue", "create"]
    assert _option(write.args, "--title") == title
    assert _option(write.args, "--label") == "release"
    assert _option(write.args, "--assignee") == "maintainer"


def test_notify_without_a_maintainer_opens_an_unassigned_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publisher = _publisher(tmp_path, monkeypatch)

    result = _notify(publisher, "prepare", "failure", "", "1.2.3", "", assignee="")

    assert result.returncode == 0, result.stderr
    _, create = publisher.gh.calls()
    assert create.args[:2] == ["issue", "create"]
    assert "--assignee" not in create.args


@pytest.mark.parametrize("command", ["open-release-pr", "open-release-pr-postreview", "notify"])
def test_release_text_with_a_confidential_term_is_never_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    if command == "open-release-pr-postreview":
        publisher = _publisher(tmp_path, monkeypatch)
        git(publisher.repo, "checkout", "-b", "doc-leak", "HEAD~1")
        commit_files(
            publisher.repo, {"docs/internals/ARCHITECTURE.md": "# Architecture\n\nNew.\n"}
        )
        git(publisher.repo, "checkout", "main")
        git(publisher.repo, "merge", "--no-ff", "doc-leak", "-m", "Merge pull request #77")
        merge_sha = git(publisher.repo, "rev-parse", "HEAD")
        pr_record = {
            "number": 77,
            "title": f"Document {_TERM} flow",
            "url": "https://github.com/boldaxolotl/booley/pull/77",
            "mergedAt": "2026-11-12T08:00:00Z",
            "mergeCommit": {"oid": merge_sha},
        }
        publisher.gh.rules[0]["script"] = _graphql_script(docs_postreview_prs=[pr_record])
        publisher.gh.save()
    else:
        publisher = _publisher(tmp_path, monkeypatch, notes=f"\n- Fixed the {_TERM} flow.\n")
    refs = git(publisher.origin, "for-each-ref")

    if command == "notify":
        result = _notify(publisher, "readiness", "success", "fail", "1.2.3", f"{_TERM} is red")
    else:
        result = _open_release_pr(publisher, cutoff="2026-11-16T06:00:00Z")

    assert "leak guard blocked this operation" in result.stderr, result.stderr
    assert _TERM not in result.stderr
    assert result.returncode == 2
    writes = [
        c
        for c in publisher.gh.calls()
        if c.args[:2]
        in (["pr", "create"], ["pr", "comment"], ["issue", "create"], ["issue", "comment"])
    ]
    assert not writes
    assert git(publisher.origin, "for-each-ref") == refs


def test_open_release_pr_spills_oversized_postreview_into_scanned_comments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = "\n" + "- Release summary item.\n" * 2600
    publisher = _publisher(tmp_path, monkeypatch, notes=notes)
    commit_files(publisher.repo, {"docs/internals/ARCHITECTURE.md": "# Architecture\n"})
    git(publisher.repo, "checkout", "-b", "doc-pr", "HEAD")
    commit_files(publisher.repo, {"docs/internals/ARCHITECTURE.md": "# Architecture\n\nMore.\n"})
    git(publisher.repo, "checkout", "main")
    git(publisher.repo, "merge", "--no-ff", "doc-pr", "-m", "Merge pull request #42")
    merge_sha = git(publisher.repo, "rev-parse", "HEAD")
    prs = [
        {
            "number": n,
            "title": f"Document update {n} " + ("x" * 200),
            "url": f"https://github.com/boldaxolotl/booley/pull/{n}",
            "mergedAt": "2026-11-12T08:00:00Z",
            "mergeCommit": {"oid": merge_sha},
        }
        for n in range(1, 21)
    ]
    publisher.gh.rules[0]["script"] = _graphql_script(docs_postreview_prs=prs)
    publisher.gh.save()

    result = _open_release_pr(publisher, cutoff="2026-11-16T06:00:00Z")

    assert result.returncode == 0, result.stderr
    calls = publisher.gh.calls()
    (create,) = [c for c in calls if c.args[:2] == ["pr", "create"]]
    comments = [c for c in calls if c.args[:2] == ["pr", "comment"]]
    assert create.input is not None and len(create.input) <= 65536
    assert create.input.startswith(f"{notes}\n## Docs post-review\n")
    assert comments and all(c.input is not None and len(c.input) <= 65536 for c in comments)
    assert comments[0].args[2] == _PR_URL

    prs[-1]["title"] = f"Document {_TERM} overflow"
    publisher.gh.rules[0]["script"] = _graphql_script(docs_postreview_prs=prs)
    publisher.gh.save()
    blocked = _open_release_pr(publisher, cutoff="2026-11-16T06:00:00Z")
    assert blocked.returncode == 2
    assert "leak guard blocked this operation" in blocked.stderr


def test_dispatch_candidate_validation_verifies_branch_and_dispatches_all_workflows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = "a" * 40
    gh = PathToolFake.install(tmp_path / "gh", "gh", monkeypatch)
    gh.answer(
        "api",
        "repos/boldaxolotl/booley/git/ref/heads/release/1.2.3",
        stdout=json.dumps({"object": {"type": "commit", "sha": candidate}}),
    )
    for workflow, run_id in (
        ("test.yml", 101),
        ("confidential-content.yml", 102),
        ("docker-publish.yml", 103),
    ):
        gh.answer(
            "api",
            f"repos/boldaxolotl/booley/actions/workflows/{workflow}/dispatches",
            stdout=json.dumps({"workflow_run_id": run_id}),
            reads_input=True,
        )

    result = _release(
        "--repo",
        str(tmp_path),
        "dispatch-candidate-validation",
        "--target",
        "1.2.3",
        "--candidate",
        candidate,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "tests_run_id=101",
        "confidential_content_run_id=102",
        "docker_publish_run_id=103",
    ]
    calls = gh.calls()
    assert len(calls) == 4
    tests_payload = json.loads(calls[1].input or "")
    assert tests_payload["ref"] == "release/1.2.3"
    assert tests_payload["return_run_details"] is True
    assert tests_payload["inputs"]["windows_shard_benchmark"] == "false"
    assert tests_payload["inputs"]["linux_shard_benchmark"] == "false"
    assert tests_payload["inputs"]["riscv_measurement"] == "automatic"
    for call in calls[2:]:
        payload = json.loads(call.input or "")
        assert payload == {"ref": "release/1.2.3", "return_run_details": True}


def test_dispatch_candidate_validation_refuses_wrong_commit_or_invalid_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate, other = "a" * 40, "b" * 40
    gh = PathToolFake.install(tmp_path / "gh", "gh", monkeypatch)
    gh.answer(
        "api",
        "repos/boldaxolotl/booley/git/ref/heads/release/1.2.3",
        stdout=json.dumps({"object": {"type": "commit", "sha": other}}),
    )

    mismatch = _release(
        "--repo",
        str(tmp_path),
        "dispatch-candidate-validation",
        "--target",
        "1.2.3",
        "--candidate",
        candidate,
    )
    assert mismatch.returncode == 2
    assert "dispatch-candidate-validation failed at verify the release branch: " in mismatch.stderr
    assert len(gh.calls()) == 1

    bad_sha = _release(
        "--repo",
        str(tmp_path),
        "dispatch-candidate-validation",
        "--target",
        "1.2.3",
        "--candidate",
        "not-a-sha",
    )
    assert bad_sha.returncode == 2
    assert "dispatch-candidate-validation failed at validate arguments: " in bad_sha.stderr
    assert len(gh.calls()) == 1


def test_set_candidate_status_posts_context_and_truncates_long_description(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = "a" * 40
    gh = PathToolFake.install(tmp_path / "gh", "gh", monkeypatch)
    gh.answer(
        "api", f"repos/boldaxolotl/booley/statuses/{candidate}", stdout="{}", reads_input=True
    )

    def post(
        state: str, description: str, url: str = _RUN_URL
    ) -> subprocess.CompletedProcess[str]:
        return _release(
            "--repo",
            str(tmp_path),
            "set-candidate-status",
            "--candidate",
            candidate,
            "--state",
            state,
            "--description",
            description,
            "--target-url",
            url,
        )

    ok = post("success", "all three validation runs succeeded")
    assert ok.returncode == 0, ok.stderr
    assert ok.stdout.splitlines() == ["context=booley-release/candidate", "state=success"]

    failed = post("failure", "failed:\n  " + ("x" * 180))
    assert failed.returncode == 0, failed.stderr
    assert failed.stdout.splitlines() == ["context=booley-release/candidate", "state=failure"]
    first_body = json.loads(gh.calls()[0].input or "")
    second_body = json.loads(gh.calls()[1].input or "")
    assert first_body == {
        "context": "booley-release/candidate",
        "state": "success",
        "description": "all three validation runs succeeded",
        "target_url": _RUN_URL,
    }
    assert len(second_body["description"]) == 140
    assert second_body["description"].endswith("...")
    assert "\n" not in second_body["description"]

    bad_url = post("failure", "bad", "http://example.com/run/1")
    assert bad_url.returncode == 2
    assert "set-candidate-status failed at validate arguments: " in bad_url.stderr
    assert len(gh.calls()) == 2


def test_invalidate_release_posts_branch_guard_and_approval_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cand, head = "c" * 40, "d" * 40
    gh = PathToolFake.install(tmp_path / "gh", "gh", monkeypatch)
    for sha in (cand, head):
        gh.answer("api", f"repos/boldaxolotl/booley/statuses/{sha}", stdout="{}", reads_input=True)

    result = _release(
        "--repo",
        str(tmp_path),
        "invalidate-release",
        "--commit",
        "",
        "--commit",
        "0" * 40,
        "--commit",
        cand,
        "--commit",
        head,
        "--commit",
        cand,
        "--description",
        "foreign commit detected",
        "--target-url",
        _RUN_URL,
    )
    assert result.returncode == 0, result.stderr
    calls = gh.calls()
    assert len(calls) == 4
    posted = [(c.args[3].rsplit("/", 1)[-1], json.loads(c.input or "")) for c in calls]
    assert [(sha, body["context"], body["state"]) for sha, body in posted] == [
        (cand, "booley-release/branch-guard", "failure"),
        (cand, "booley-release/approval", "failure"),
        (head, "booley-release/branch-guard", "failure"),
        (head, "booley-release/approval", "failure"),
    ]


def _approval_guard_answers(
    cand: str,
    *,
    state: str = "open",
    draft: bool = False,
    review_commit: str | None = None,
    cand_status: str | None = "success",
    timeline: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    from tests.ci.https_opener_fake import Answer

    base = "https://api.github.com/repos/boldaxolotl/booley"
    pull = {
        "number": 77,
        "state": state,
        "merged": False,
        "draft": draft,
        "labels": [{"name": "release"}],
        "commits": 1,
        "user": {"login": "booley-release[bot]"},
        "head": {
            "ref": "release/1.2.10",
            "sha": cand,
            "repo": {"full_name": "boldaxolotl/booley"},
        },
    }
    statuses: list[dict[str, Any]] = [
        {
            "id": 2,
            "context": "confidential-content",
            "state": "success",
            "creator": {"login": "github-actions[bot]"},
        }
    ]
    if cand_status:
        statuses.append(
            {
                "id": 1,
                "context": "booley-release/candidate",
                "state": cand_status,
                "creator": {"login": "booley-release[bot]"},
            }
        )
    return {
        f"{base}/pulls/77": Answer(pull),
        f"{base}/pulls/77/reviews?per_page=100&page=1": Answer(
            [
                {
                    "id": 1,
                    "user": {"login": "boldaxolotl"},
                    "author_association": "OWNER",
                    "state": "APPROVED",
                    "commit_id": review_commit or cand,
                }
            ]
        ),
        f"{base}/pulls/77/commits?per_page=100&page=1": Answer(
            [
                {
                    "sha": cand,
                    "author": {"login": "booley-release[bot]"},
                    "committer": {"login": "booley-release[bot]"},
                    "commit": {
                        "message": "chore: release 1.2.10",
                        "verification": {"verified": True, "reason": "valid"},
                    },
                }
            ]
        ),
        f"{base}/commits/{cand}/statuses?per_page=100&page=1": Answer(statuses),
        f"{base}/commits/{cand}/check-runs?per_page=100&page=1": Answer(
            {
                "total_count": 1,
                "check_runs": [
                    {
                        "id": 1,
                        "name": "ci-required",
                        "app": {"slug": "github-actions"},
                        "status": "completed",
                        "conclusion": "success",
                    }
                ],
            }
        ),
        f"{base}/issues/77/timeline?per_page=100&page=1": Answer(timeline or []),
    }


def test_publish_approval_revalidates_before_posting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.ci.https_opener_fake import HttpsOpenerFake

    cand, other = "c" * 40, "a" * 40
    monkeypatch.setenv("GH_TOKEN", "ghs_write")
    monkeypatch.setenv("READ_TOKEN", "ghs_read")
    gh = PathToolFake.install(tmp_path / "gh", "gh", monkeypatch)
    gh.answer("api", f"repos/boldaxolotl/booley/statuses/{cand}", stdout="{}", reads_input=True)

    def run_publish(initial_fake: HttpsOpenerFake, fresh_fake: HttpsOpenerFake) -> str:
        assert (
            release.main(
                ["gather-guard-evidence", "--pull-request", "77", "--version", "1.2.10"],
                opener=initial_fake,
            )
            == 0
        )
        evidence = tmp_path / "initial.json"
        evidence.write_bytes(capsys.readouterr().out.encode("utf-8"))
        assert (
            release.main(
                [
                    "--repo",
                    str(tmp_path),
                    "publish-approval",
                    "--evidence",
                    str(evidence),
                    "--maintainer",
                    "boldaxolotl",
                    "--target-url",
                    _RUN_URL,
                ],
                opener=fresh_fake,
            )
            == 0
        )
        capsys.readouterr()
        return str(json.loads(gh.calls()[-1].input or "")["state"])

    clean = HttpsOpenerFake(_approval_guard_answers(cand))
    tampered = HttpsOpenerFake(
        _approval_guard_answers(
            cand,
            timeline=[
                {
                    "event": "head_ref_force_pushed",
                    "actor": {"login": "someone"},
                    "commit_id": other,
                }
            ],
        )
    )
    assert run_publish(clean, tampered) == "failure"

    pending = HttpsOpenerFake(_approval_guard_answers(cand, cand_status=None))
    assert run_publish(pending, clean) == "success"

    draft_wrong_sha = HttpsOpenerFake(
        _approval_guard_answers(cand, draft=True, review_commit=other)
    )
    assert run_publish(clean, draft_wrong_sha) == "failure"
    ready_wrong_sha = HttpsOpenerFake(
        _approval_guard_answers(cand, draft=False, review_commit=other)
    )
    assert run_publish(ready_wrong_sha, ready_wrong_sha) == "failure"

    # Candidate changing between initial gather and revalidation posts failure on initial SHA.
    changed_cand = HttpsOpenerFake(_approval_guard_answers(other))
    assert run_publish(clean, changed_cand) == "failure"
    assert "candidate changed" in json.loads(gh.calls()[-1].input or "")["description"]

    # Closed PR during revalidation skips posting any status.
    calls_before = len(gh.calls())
    closed = HttpsOpenerFake(_approval_guard_answers(cand, state="closed"))
    assert (
        release.main(
            [
                "--repo",
                str(tmp_path),
                "publish-approval",
                "--evidence",
                str(tmp_path / "initial.json"),
                "--maintainer",
                "boldaxolotl",
                "--target-url",
                _RUN_URL,
            ],
            opener=closed,
        )
        == 0
    )
    assert "status=skipped" in capsys.readouterr().out
    assert len(gh.calls()) == calls_before


def _publication_evidence(*, partial: bool) -> dict[str, Any]:
    commit = "a" * 40
    run = {"conclusion": "failure", "started_at": "2026-11-30T10:00:00Z", "commit": commit}
    return {
        "version": "1.2.3",
        "tag_commit": commit,
        "publish_run": run if partial else None,
        "docker_publish_run": None,
        "demo_smoke_job": None,
        "pypi_release": partial,
        "github_release": {"body": _NOTES, "assets": ["SHA256SUMS"]} if partial else None,
        "changelog_entry": _NOTES,
        "checksum_file": None,
        "bwave_archive": None,
        "sandbox_image": False,
        "sandbox_riscv_image": False,
    }


def _kv(stdout: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in stdout.splitlines() if "=" in line)


def test_notify_blocker_records_published_surfaces_from_verdict_and_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publisher = _publisher(tmp_path, monkeypatch)
    ev_partial = tmp_path / "partial.json"
    ev_partial.write_bytes(json.dumps(_publication_evidence(partial=True)).encode("utf-8"))
    verdict = _kv(
        _release("verify-publication", "--target", "1.2.3", "--evidence", str(ev_partial)).stdout
    )
    assert verdict["verdict"] == "fail"

    def call_notify(
        stage: str, outcome: str, reason: str, *, published: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        extra = ["--blocker"] + ([] if published is None else ["--published", published])
        return _release(
            *("--repo", str(publisher.repo), "notify", "--stage", stage),
            *("--job-result", "success", "--outcome", outcome, "--reason", reason),
            *("--version", "1.2.3", "--run-url", _RUN_URL, "--assignee", "maintainer", *extra),
        )

    res = call_notify("publication", "fail", verdict["reason"], published=verdict["published"])
    assert res.returncode == 0, res.stderr
    listing, create = publisher.gh.calls()[:2]
    assert _option(listing.args, "--label") == "release-blocker"
    assert _option(create.args, "--label") == "release-blocker"
    assert "PyPI release booley-rtl 1.2.3, GitHub Release v1.2.3" in (create.input or "")
    assert "GitHub Release asset SHA256SUMS" in (create.input or "")

    # Deduplicates by commenting on an existing open release-blocker issue with the same title.
    publisher.gh.answer(
        "issue",
        "list",
        stdout=json.dumps([{"number": 11, "title": "Release 1.2.3: publication failed"}]),
    )
    dedupe = call_notify("publication", "fail", verdict["reason"], published=verdict["published"])
    assert dedupe.returncode == 0 and "commented=#11" in dedupe.stdout.splitlines()
    publisher.gh.answer("issue", "list", stdout="[]")

    ev_empty = tmp_path / "empty.json"
    ev_empty.write_bytes(json.dumps(_publication_evidence(partial=False)).encode("utf-8"))
    empty_verdict = _kv(
        _release("verify-publication", "--target", "1.2.3", "--evidence", str(ev_empty)).stdout
    )
    assert empty_verdict["verdict"] == "fail" and empty_verdict["published"] == ""
    assert (
        call_notify(
            "publication", "timed_out", "wait timed out", published=empty_verdict["published"]
        ).returncode
        == 0
    )
    assert "Published surfaces: none (verified)" in (publisher.gh.calls()[-1].input or "")
    assert call_notify("tag", "uncertain", "remote tag state unknown").returncode == 0
    assert "Published surfaces: unknown (publication evidence could not be gathered)" in (
        publisher.gh.calls()[-1].input or ""
    )
    assert (
        call_notify(
            "publication",
            "fail",
            "tag job failure after tag landed",
            published=verdict["published"],
        ).returncode
        == 0
    )
    assert "tag job failure after tag landed" in (publisher.gh.calls()[-1].input or "")

    before = len(publisher.gh.calls())
    blocked = call_notify("publication", "fail", f"{_TERM} leaked", published=verdict["published"])
    assert blocked.returncode == 2 and len(publisher.gh.calls()) == before


def _install_git_fake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[PathToolFake, Path]:
    import shutil

    real_git = shutil.which("git")
    assert real_git is not None
    mode_file = tmp_path / "git-mode"
    script = (
        "from pathlib import Path\nimport subprocess\n"
        f"real_git, mode_f = {real_git!r}, Path({str(mode_file)!r})\n"
        "mode = mode_f.read_text(encoding='utf-8').strip() if mode_f.exists() else ''\n"
        "if 'push' in args and mode == 'reject-push':\n"
        "    stderr, returncode = 'remote rejected\\n', 1\n"
        "elif 'ls-remote' in args and mode == 'fail-ls-remote':\n"
        "    stderr, returncode = 'network unreachable\\n', 128\n"
        "else:\n"
        f"    res = subprocess.run([real_git, *args], capture_output=True, text=True, timeout={SUBPROCESS_TIMEOUT_S!r})\n"
        "    stdout, stderr, returncode = res.stdout, res.stderr, res.returncode\n"
        "    if 'push' in args and mode == 'fail-after-push':\n"
        "        stderr, returncode = stderr + 'connection reset after push\\n', 1\n"
    )
    git_fake = PathToolFake.install(tmp_path / "gitbin", "git", monkeypatch)
    git_fake.answer(script=script)
    return git_fake, mode_file


def _git_pushes(git_fake: PathToolFake) -> list[list[str]]:
    return [call.args for call in git_fake.calls() if "push" in call.args]


def _shallow_clone(tmp_path: Path, repo: Path, origin: Path) -> Path:
    git(repo, "push", "origin", "main")
    git(origin, "config", "uploadpack.allowReachableSHA1InWant", "true")
    shallow = tmp_path / "shallow"
    git(
        tmp_path, "clone", "--depth=1", "--branch", "main", origin.resolve().as_uri(), str(shallow)
    )
    return shallow


def test_push_tag_creates_annotated_tag_and_reconciles_without_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publisher = _publisher(tmp_path, monkeypatch)
    cand = git(publisher.repo, "rev-parse", "HEAD~1")
    head = git(publisher.repo, "rev-parse", "HEAD")
    shallow = _shallow_clone(tmp_path, publisher.repo, publisher.origin)
    git_fake, mode_file = _install_git_fake(tmp_path, monkeypatch)

    # Shallow clone lacks ancestor candidate commit; prepare-tag fetches it from origin.
    prep = _release("--repo", str(shallow), "prepare-tag", "--target", "1.2.3", "--commit", cand)
    assert prep.returncode == 0, prep.stderr
    assert any("fetch" in call.args for call in git_fake.calls())
    assert _git_pushes(git_fake) == []
    assert git(shallow, "cat-file", "-t", "refs/tags/v1.2.3") == "tag"
    assert git(shallow, "rev-parse", "refs/tags/v1.2.3^{commit}") == cand
    assert "booley-release[bot]" in git(
        shallow, "for-each-ref", "--format=%(taggername)", "refs/tags/v1.2.3"
    )

    pushed = _release("--repo", str(shallow), "push-tag", "--target", "1.2.3", "--commit", cand)
    assert pushed.returncode == 0, pushed.stderr
    assert _kv(pushed.stdout)["tagged"] == "true" and _kv(pushed.stdout)["reconciled"] == "false"
    assert git(publisher.origin, "rev-parse", "refs/tags/v1.2.3^{commit}") == cand

    # Failed push where tag landed on origin reconciles as tagged=true without retrying push.
    mode_file.write_bytes(b"fail-after-push")
    before_pushes = len(_git_pushes(git_fake))
    rec = _release(
        "--repo", str(publisher.repo), "push-tag", "--target", "1.2.4", "--commit", cand
    )
    assert rec.returncode == 0, rec.stderr
    assert _kv(rec.stdout)["tagged"] == "true" and _kv(rec.stdout)["reconciled"] == "true"
    assert len(_git_pushes(git_fake)) == before_pushes + 1
    assert "--force" not in _git_pushes(git_fake)[-1] and "-f" not in _git_pushes(git_fake)[-1]

    # --reconcile-only confirms landed tag with zero push calls and returns uncertain on mismatch/unreadable.
    before_pushes = len(_git_pushes(git_fake))
    mode_file.write_bytes(b"")
    ro = _release(
        "--repo",
        str(publisher.repo),
        "push-tag",
        "--target",
        "1.2.4",
        "--commit",
        cand,
        "--reconcile-only",
    )
    assert (
        ro.returncode == 0
        and _kv(ro.stdout)["tagged"] == "true"
        and len(_git_pushes(git_fake)) == before_pushes
    )
    wrong = _release(
        "--repo",
        str(publisher.repo),
        "push-tag",
        "--target",
        "1.2.4",
        "--commit",
        head,
        "--reconcile-only",
    )
    assert wrong.returncode == 0 and _kv(wrong.stdout)["tagged"] == "uncertain"

    mode_file.write_bytes(b"reject-push")
    absent = _release(
        "--repo", str(publisher.repo), "push-tag", "--target", "1.2.5", "--commit", cand
    )
    assert absent.returncode == 0 and _kv(absent.stdout)["tagged"] == "uncertain"
    mode_file.write_bytes(b"fail-ls-remote")
    unreach = _release(
        "--repo",
        str(publisher.repo),
        "push-tag",
        "--target",
        "1.2.4",
        "--commit",
        cand,
        "--reconcile-only",
    )
    assert unreach.returncode == 0 and _kv(unreach.stdout)["tagged"] == "uncertain"

    before_pushes = len(_git_pushes(git_fake))
    mode_file.write_bytes(b"")
    for bad_commit in ("not-a-sha", "0" * 40):
        bad = _release(
            "--repo", str(shallow), "prepare-tag", "--target", "1.2.6", "--commit", bad_commit
        )
        assert bad.returncode == 2
    assert len(_git_pushes(git_fake)) == before_pushes


def test_push_tag_refuses_lightweight_or_wrong_commit_local_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """push-tag refuses to push a pre-existing lightweight or wrong-commit local tag."""
    publisher = _publisher(tmp_path, monkeypatch)
    cand = git(publisher.repo, "rev-parse", "HEAD~1")
    head = git(publisher.repo, "rev-parse", "HEAD")
    git(publisher.repo, "tag", "v1.2.6", cand)
    git(publisher.repo, "tag", "-a", "v1.2.7", head, "-m", "wrong commit")
    git_fake, _ = _install_git_fake(tmp_path, monkeypatch)

    for version in ("1.2.6", "1.2.7"):
        bad = _release(
            "--repo", str(publisher.repo), "push-tag", "--target", version, "--commit", cand
        )
        assert bad.returncode == 2
    assert _git_pushes(git_fake) == []


def _pr_payload(
    *,
    state: str = "closed",
    author: str = "booley-release[bot]",
    base: str = "main",
    head_ref: str = "release/1.2.3",
    head_sha: str,
    head_repo: str = "boldaxolotl/booley",
) -> str:
    return json.dumps(
        {
            "state": state,
            "user": {"login": author},
            "base": {"ref": base},
            "head": {"ref": head_ref, "sha": head_sha, "repo": {"full_name": head_repo}},
        }
    )


def test_delete_branch_deletes_closed_release_branch_and_refuses_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publisher = _publisher(tmp_path, monkeypatch)
    head = git(publisher.repo, "rev-parse", "HEAD")
    other = git(publisher.repo, "rev-parse", "HEAD~1")
    git(publisher.repo, "push", "-q", "origin", f"{head}:refs/heads/release/1.2.3")
    git(publisher.repo, "tag", "-a", "v1.2.3", head, "-m", "Booley v1.2.3")
    git(publisher.repo, "push", "-q", "origin", "refs/tags/v1.2.3")

    def run_del(branch: str, sha: str = head, pr: str = "42") -> subprocess.CompletedProcess[str]:
        return _release(
            *("--repo", str(publisher.repo), "delete-branch", "--pull-request", pr),
            *("--branch", branch, "--head-sha", sha),
        )

    # Non-workflow branches and tags refused before any gh/git call.
    for bad in (
        "main",
        "feature/x",
        "release/v1.2.3",
        "release/1.2.3/../main",
        "v1.2.3",
        "refs/tags/v1.2.3",
    ):
        assert run_del(bad).returncode == 2
    assert publisher.gh.calls() == []

    # Open PR, non-App author, fork, wrong base, mismatched SHA refused.
    for kwargs in (
        {"state": "open"},
        {"author": "someone"},
        {"head_repo": "fork/booley"},
        {"base": "develop"},
        {"head_ref": "release/9.9.9"},
        {"head_sha": other},
    ):
        publisher.gh.rules.clear()
        payload_args: dict[str, Any] = {"head_sha": head, **kwargs}
        publisher.gh.answer(
            "api", "repos/boldaxolotl/booley/pulls/42", stdout=_pr_payload(**payload_args)
        )
        assert run_del("release/1.2.3").returncode == 2
        assert git(publisher.origin, "rev-parse", _RELEASE_REF) == head

    # Valid closed PR deletes refs/heads/release/1.2.3 and second call is idempotent (deleted=false).
    publisher.gh.rules.clear()
    publisher.gh.answer(
        "api", "repos/boldaxolotl/booley/pulls/42", stdout=_pr_payload(head_sha=head)
    )
    ok = run_del("release/1.2.3")
    assert ok.returncode == 0, ok.stderr
    assert _kv(ok.stdout) == {"branch": "release/1.2.3", "deleted": "true"}
    assert "refs/heads/release/1.2.3" not in git(publisher.origin, "for-each-ref")
    assert git(publisher.origin, "rev-parse", "refs/tags/v1.2.3^{commit}") == head

    idem = run_del("release/1.2.3")
    assert idem.returncode == 0 and _kv(idem.stdout) == {
        "branch": "release/1.2.3",
        "deleted": "false",
    }

    # Recreated branch pointing at a different commit is refused and left untouched.
    git(publisher.repo, "push", "-q", "origin", f"{other}:refs/heads/release/1.2.3")
    assert run_del("release/1.2.3").returncode == 2
    assert git(publisher.origin, "rev-parse", _RELEASE_REF) == other


_DEMO_API = "https://api.github.com/repos/boldaxolotl/booley-prj-picorv32"
_DEMO_COMMIT = "c" * 40
_DEMO_MERGE_COMMIT = "d" * 40


def _st(
    sid: int, state: str, context: str = "confidential-content", login: str = "github-actions[bot]"
) -> dict[str, Any]:
    return {"id": sid, "context": context, "state": state, "creator": {"login": login}}


def _wrun(
    rid: int,
    status: str = "completed",
    conclusion: str | None = "success",
    sha: str = _DEMO_COMMIT,
) -> dict[str, Any]:
    return {"id": rid, "head_sha": sha, "status": status, "conclusion": conclusion}


def _demo_wait_answers(
    *,
    commit: str = _DEMO_COMMIT,
    pr: dict[str, Any] | None = None,
    statuses: list[dict[str, Any]] | None = None,
    runs: list[dict[str, Any]] | None = None,
) -> dict[str, Answer | OSError]:
    pr_body: dict[str, Any] = {
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "user": {"login": "booley-release[bot]"},
        "head": {
            "ref": "repin/booley-1.2.3",
            "sha": commit,
            "repo": {"full_name": "boldaxolotl/booley-prj-picorv32"},
        },
        **(pr or {}),
    }
    return {
        f"{_DEMO_API}/pulls/7": Answer(pr_body),
        f"{_DEMO_API}/commits/{commit}/statuses?per_page=100&page=1": Answer(
            [_st(10, "success")] if statuses is None else statuses
        ),
        f"{_DEMO_API}/actions/runs?head_sha={commit}&per_page=100&page=1": Answer(
            {"workflow_runs": [_wrun(1), _wrun(2, conclusion="skipped")] if runs is None else runs}
        ),
    }


def test_wait_and_merge_demo_pr_merges_pinned_commit_when_checks_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GH_TOKEN", "ghs_test")
    gh = PathToolFake.install(tmp_path / "gh", "gh", monkeypatch)
    gh.answer(
        "api",
        "--method",
        "PUT",
        "repos/boldaxolotl/booley-prj-picorv32/pulls/7/merge",
        stdout=json.dumps({"merged": True, "sha": _DEMO_MERGE_COMMIT}),
        reads_input=True,
    )
    st_url = f"{_DEMO_API}/commits/{_DEMO_COMMIT}/statuses?per_page=100&page=1"
    runs_url = f"{_DEMO_API}/actions/runs?head_sha={_DEMO_COMMIT}&per_page=100&page=1"
    null_creator_st = {"id": 9, "context": "other-ci", "state": "success", "creator": None}
    fake = HttpsOpenerFake(_demo_wait_answers(statuses=[_st(1, "pending")], runs=[]))
    steps: list[dict[str, Answer | OSError]] = [
        {runs_url: Answer({}, 502)},
        {
            st_url: Answer([_st(2, "success"), null_creator_st]),
            runs_url: Answer({"workflow_runs": [_wrun(1, "in_progress", None)]}),
        },
        {runs_url: _demo_wait_answers()[runs_url]},
    ]
    now = [0.0]

    def advance(dt: float) -> None:
        now[0] += dt
        if steps:
            fake.answers.update(steps.pop(0))

    lines = release_github.wait_and_merge_demo_pr(
        tmp_path,
        7,
        _DEMO_COMMIT,
        poll_interval=5.0,
        timeout_seconds=60.0,
        opener=fake,
        clock=lambda: now[0],
        sleep=advance,
    )
    assert lines == ["merged=true", f"merge_commit={_DEMO_MERGE_COMMIT}"]
    assert now[0] == 15.0
    assert sum(req.url == runs_url for req in fake.requests) == 4
    assert not any("/check-runs" in req.url for req in fake.requests)
    (merge_call,) = gh.calls()
    assert json.loads(merge_call.input or "{}") == {"sha": _DEMO_COMMIT}
    cli = ["--repo", str(tmp_path), "wait-and-merge-demo-pr", "--pull-request", "7"]
    cli += ["--commit", _DEMO_COMMIT, "--timeout-seconds", "0"]
    assert release.main(cli, opener=HttpsOpenerFake(_demo_wait_answers())) == 0
    assert capsys.readouterr().out.splitlines() == lines


_DEMO_FAIL_CASES: list[tuple[str, dict[str, Any], int, str, int]] = [
    ("cc-failure", {"statuses": [_st(2, "failure")]}, 0, "confidential-content status", 0),
    (
        "cc-shadowed",
        {"statuses": [_st(1, "failure"), _st(2, "success", login="attacker")]},
        0,
        "confidential-content status",
        0,
    ),
    (
        "other-error",
        {"statuses": [_st(1, "success"), _st(2, "error", "other", "bot")]},
        0,
        "demo commit status 'other' is error",
        0,
    ),
    (
        "unexpected-status-state",
        {"statuses": [_st(1, "success"), _st(2, "bogus", "other", "bot")]},
        0,
        "unexpected answer:",
        0,
    ),
    ("run-failure", {"runs": [_wrun(1, conclusion="failure")]}, 0, "conclusion 'failure'", 0),
    (
        "run-fail-while-cc-pending",
        {"statuses": [_st(1, "pending")], "runs": [_wrun(1, conclusion="failure")]},
        0,
        "conclusion 'failure'",
        0,
    ),
    ("all-skipped", {"runs": [_wrun(1, conclusion="skipped")]}, 0, "timed out", 2),
    ("timeout-pending", {"runs": [_wrun(1, "in_progress", None)]}, 0, "timed out", 2),
    ("spoofed-cc-timeout", {"statuses": [_st(1, "success", login="attacker")]}, 0, "timed out", 2),
    (
        "null-creator-cc",
        {
            "statuses": [
                {"id": 1, "context": "confidential-content", "state": "success", "creator": None}
            ]
        },
        0,
        "timed out",
        2,
    ),
    ("wrong-base", {"pr": {"base": {"ref": "develop"}}}, 0, "does not match open repin", 0),
    ("draft-pr", {"pr": {"draft": True}}, 0, "does not match open repin", 0),
    (
        "moved-sha",
        {
            "pr": {
                "head": {
                    "ref": "repin/booley-1.2.3",
                    "sha": "e" * 40,
                    "repo": {"full_name": "boldaxolotl/booley-prj-picorv32"},
                }
            }
        },
        0,
        "does not match open repin",
        0,
    ),
    ("closed-pr", {"pr": {"state": "closed"}}, 0, "does not match open repin", 0),
    ("http-403", {"http_403": True}, 0, "HTTP 403", 0),
    ("5xx-exhausted", {"http_502": True}, 0, "HTTP 502", 4),
    ("invalid-pagination", {"bad_pagination": True}, 0, "invalid pagination", 0),
    ("merge-api-failure", {}, 1, "merge the pull request", 0),
]


def _fail_case_answers(override: dict[str, Any]) -> dict[str, Answer | OSError]:
    runs_url = f"{_DEMO_API}/actions/runs?head_sha={_DEMO_COMMIT}&per_page=100&page=1"
    if override.get("http_403"):
        return {f"{_DEMO_API}/pulls/7": Answer({}, 403)}
    if override.get("http_502"):
        return {**_demo_wait_answers(), runs_url: Answer({}, 502)}
    if override.get("bad_pagination"):
        bad = Answer({"workflow_runs": [_wrun(1)]}, headers={"Link": '<https://x>; rel="next"'})
        return {**_demo_wait_answers(), runs_url: bad}
    return _demo_wait_answers(**override)


@pytest.mark.parametrize(
    ("case_id", "override", "merge_rc", "match", "expected_sleeps"),
    _DEMO_FAIL_CASES,
    ids=[case[0] for case in _DEMO_FAIL_CASES],
)
def test_wait_and_merge_demo_pr_fails_without_merging_on_failed_or_timed_out_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_id: str,
    override: dict[str, Any],
    merge_rc: int,
    match: str,
    expected_sleeps: int,
) -> None:
    monkeypatch.setenv("GH_TOKEN", "ghs_test")
    gh = PathToolFake.install(tmp_path / "gh", "gh", monkeypatch)
    gh.answer(
        "api",
        "--method",
        "PUT",
        "repos/boldaxolotl/booley-prj-picorv32/pulls/7/merge",
        stdout=json.dumps({"merged": True, "sha": _DEMO_MERGE_COMMIT}) if merge_rc == 0 else "",
        stderr="" if merge_rc == 0 else "merge conflict\n",
        returncode=merge_rc,
        reads_input=True,
    )
    fake = HttpsOpenerFake(_fail_case_answers(override))
    now, sleeps = [0.0], []

    def advance(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt

    timeout = 60.0 if case_id == "5xx-exhausted" else 10.0
    with pytest.raises(release_github.GitHubWriteError, match=match):
        release_github.wait_and_merge_demo_pr(
            tmp_path,
            7,
            _DEMO_COMMIT,
            poll_interval=5.0,
            timeout_seconds=timeout,
            opener=fake,
            clock=lambda: now[0],
            sleep=advance,
        )
    assert len(sleeps) == expected_sleeps
    assert not any("/check-runs" in req.url for req in fake.requests)
    assert len(gh.calls()) == (1 if merge_rc else 0)


def _run_open_demo_pins(repo: Path, target: str = "1.2.3") -> subprocess.CompletedProcess[str]:
    return _release(
        "--repo",
        str(repo),
        "open-demo-pins-pr",
        "--target",
        target,
        "--demo-commit",
        _DEMO_MERGE_COMMIT,
    )


def _fail_pr_create(publisher: _Publisher, api_kwargs: dict[str, Any]) -> None:
    publisher.gh.rules.clear()
    publisher.gh.answer("pr", "create", stderr="boom\n", returncode=1, reads_input=True)
    publisher.gh.answer("api", **api_kwargs)
    assert _run_open_demo_pins(publisher.repo).returncode == 2


def test_open_demo_pins_pr_pushes_scans_and_reconciles_failed_pr_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    publisher = _publisher(ok_dir, monkeypatch)
    head, other = (
        git(publisher.repo, "rev-parse", "HEAD"),
        git(publisher.repo, "rev-parse", "HEAD~1"),
    )
    ref = "refs/heads/demo-pins/booley-1.2.3"

    ok = _run_open_demo_pins(publisher.repo)
    assert ok.returncode == 0, ok.stderr
    assert git(publisher.origin, "rev-parse", ref) == head
    (call,) = publisher.gh.calls()
    assert call.args[:2] == ["pr", "create"] and "--label" not in call.args
    assert _kv(ok.stdout) == {
        "branch": "demo-pins/booley-1.2.3",
        "commit": head,
        "pull_request": _PR_URL,
    }

    # Pre-existing branch refused without deleting.
    git(publisher.origin, "update-ref", ref, other)
    assert _run_open_demo_pins(publisher.repo).returncode == 2
    assert git(publisher.origin, "rev-parse", ref) == other
    git(publisher.origin, "branch", "-D", "demo-pins/booley-1.2.3")

    # Failed PR creation: no open PR deletes; open PR, lookup error, or moved tip preserves.
    _fail_pr_create(publisher, {"stdout": "[]"})
    assert ref not in git(publisher.origin, "for-each-ref")

    open_pr = [
        {
            "state": "open",
            "head": {"ref": "demo-pins/booley-1.2.3", "repo": {"full_name": "boldaxolotl/booley"}},
        }
    ]
    _fail_pr_create(publisher, {"stdout": json.dumps(open_pr)})
    assert git(publisher.origin, "rev-parse", ref) == head
    git(publisher.origin, "branch", "-D", "demo-pins/booley-1.2.3")

    _fail_pr_create(publisher, {"stderr": "502\n", "returncode": 1})
    assert git(publisher.origin, "rev-parse", ref) == head

    git(publisher.origin, "update-ref", ref, other)
    publisher.gh.rules.clear()
    publisher.gh.answer("api", stdout="[]")
    note = release_github._reconcile_failed_demo_pins_pr(
        publisher.repo, "demo-pins/booley-1.2.3", head
    )
    assert "moved" in note and git(publisher.origin, "rev-parse", ref) == other

    # Confidential term is blocked before pushing.
    blocked_dir = tmp_path / "blocked"
    blocked_dir.mkdir()
    blocked_pub = _publisher(blocked_dir, monkeypatch, term="picorv32")
    blocked_refs = git(blocked_pub.origin, "for-each-ref")
    blocked = _run_open_demo_pins(blocked_pub.repo)
    assert blocked.returncode == 2 and "leak guard blocked" in blocked.stderr
    assert git(blocked_pub.origin, "for-each-ref") == blocked_refs


def test_delete_branch_handles_demo_pins_and_demo_repin_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publisher = _publisher(tmp_path, monkeypatch)
    head, other = (
        git(publisher.repo, "rev-parse", "HEAD"),
        git(publisher.repo, "rev-parse", "HEAD~1"),
    )
    demo_remote = repository(tmp_path / "demo-remote")
    commit_files(demo_remote, {"README.md": "demo\n"})
    demo_other = git(demo_remote, "rev-parse", "HEAD")
    commit_files(demo_remote, {"README.md": "demo2\n"})
    demo_head = git(demo_remote, "rev-parse", "HEAD")
    git(demo_remote, "branch", "repin/booley-1.2.3", demo_head)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    add_git_command_config(monkeypatch, f"url.{demo_remote.as_posix()}.insteadOf", _DEMO_URL)
    git(publisher.repo, "push", "-q", "origin", f"{head}:refs/heads/demo-pins/booley-1.2.3")

    def run_del(branch: str, sha: str, *extra: str) -> subprocess.CompletedProcess[str]:
        return _release(
            *("--repo", str(publisher.repo), "delete-branch", "--pull-request", "42"),
            *("--branch", branch, "--head-sha", sha, *extra),
        )

    demo_repo = "boldaxolotl/booley-prj-picorv32"
    assert run_del("repin/booley-1.2.3", head).returncode == 2
    assert run_del("demo-pins/booley-1.2.3", demo_head, "--repository", demo_repo).returncode == 2
    assert run_del("demo-pins/booley-v1.2.3", head).returncode == 2
    assert publisher.gh.calls() == []

    booley_open = _pr_payload(state="open", head_ref="demo-pins/booley-1.2.3", head_sha=head)
    publisher.gh.answer("api", "repos/boldaxolotl/booley/pulls/42", stdout=booley_open)
    assert run_del("demo-pins/booley-1.2.3", head, "--allow-open").returncode == 2
    publisher.gh.rules.clear()
    booley_closed = _pr_payload(state="closed", head_ref="demo-pins/booley-1.2.3", head_sha=head)
    publisher.gh.answer("api", "repos/boldaxolotl/booley/pulls/42", stdout=booley_closed)
    assert _kv(run_del("demo-pins/booley-1.2.3", head).stdout) == {
        "branch": "demo-pins/booley-1.2.3",
        "deleted": "true",
    }
    assert _kv(run_del("demo-pins/booley-1.2.3", head).stdout) == {
        "branch": "demo-pins/booley-1.2.3",
        "deleted": "false",
    }
    git(publisher.repo, "push", "-q", "origin", f"{other}:refs/heads/demo-pins/booley-1.2.3")
    assert run_del("demo-pins/booley-1.2.3", head).returncode == 2

    demo_open = _pr_payload(
        state="open", head_ref="repin/booley-1.2.3", head_sha=demo_head, head_repo=demo_repo
    )
    publisher.gh.rules.clear()
    publisher.gh.answer("api", f"repos/{demo_repo}/pulls/42", stdout=demo_open)
    assert run_del("repin/booley-1.2.3", demo_head, "--repository", demo_repo).returncode == 2
    assert _kv(
        run_del("repin/booley-1.2.3", demo_head, "--repository", demo_repo, "--allow-open").stdout
    ) == {"branch": "repin/booley-1.2.3", "deleted": "true"}
    assert _kv(
        run_del("repin/booley-1.2.3", demo_head, "--repository", demo_repo, "--allow-open").stdout
    ) == {"branch": "repin/booley-1.2.3", "deleted": "false"}
    git(demo_remote, "branch", "repin/booley-1.2.3", demo_other)
    assert (
        run_del(
            "repin/booley-1.2.3", demo_head, "--repository", demo_repo, "--allow-open"
        ).returncode
        == 2
    )
    assert git(demo_remote, "rev-parse", "refs/heads/repin/booley-1.2.3") == demo_other
