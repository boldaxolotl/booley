"""Contracts for the release tool: set the release version and check its surfaces."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from tests.git_support import commit_files, repository
from tests.subprocess_budget import run_bounded_child

_REPOSITORY = Path(__file__).resolve().parents[2]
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


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="needs a directory that refuses writes"
)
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


@pytest.mark.parametrize("name", ["crates/bwave/Cargo.toml", "crates/bwave/Cargo.lock"])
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


_NEEDS_REFUSED_WRITES = pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="needs a directory that refuses writes"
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
            ".booley/project/notes.md",
            ["prepare step 'extract' failed"],
            id="notes-in-a-retired-layout",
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
