"""Legacy projected-core leftover listing and sweeping tests."""

from __future__ import annotations

import ast
import json
import sys
from importlib import import_module
from pathlib import Path

import pytest

from booley.fusesoc import stealth_cores
from tests.conftest import symlink_or_skip
from tests.subprocess_budget import run_bounded_child

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CORE = "CAPI=2:\nname: booley::demo:0\nfilesets: {}\ntargets: {}\n"
_OWNED = (
    b"CAPI=2:\n# Booley stealth core projection: .booley/cores/demo.core\nname: booley::demo:0\n"
)
_TEMPORARY = ".booley-projected-demo.core.0123456789abcdef"


def _cleanup():
    from booley.fusesoc import projected_core_cleanup

    return projected_core_cleanup


def _project(tmp_path: Path, *, stealth: str = "true") -> Path:
    root = tmp_path / "repo"
    cores = root / ".booley" / "cores"
    cores.mkdir(parents=True)
    (root / ".booley" / "booley.toml").write_bytes(f"[stealth]\nenabled = {stealth}\n".encode())
    (cores / "demo.core").write_bytes(_CORE.encode())
    return root


def _direct_stealth_cores_imports(source_path: Path) -> list[str]:
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if "stealth_cores" in alias.name:
                    hits.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names = [alias.name for alias in node.names]
            if "stealth_cores" in module or "stealth_cores" in names:
                hits.append(f"{module}:{','.join(names)}")
    return hits


def test_cleanup_module_init_and_flow_do_not_import_stealth_cores() -> None:
    targets = (
        _REPO_ROOT / "src/booley/fusesoc/projected_core_cleanup.py",
        _REPO_ROOT / "src/booley/harness/init_cmd.py",
        _REPO_ROOT / "src/booley/flows/base.py",
    )
    for path in targets:
        assert _direct_stealth_cores_imports(path) == [], (
            f"{path.relative_to(_REPO_ROOT)} must not import booley.fusesoc.stealth_cores"
        )

    run_bounded_child(
        [
            sys.executable,
            "-c",
            (
                "import sys, booley.fusesoc.projected_core_cleanup; "
                "assert 'booley.fusesoc.stealth_cores' not in sys.modules"
            ),
        ],
        check=True,
    )
    for moved in (
        "leftover_paths",
        "sweep_leftovers",
        "PROJECTED_CORE_PREFIX",
        "PROJECTED_CORE_GLOB",
    ):
        assert not hasattr(stealth_cores, moved)


@pytest.mark.parametrize("stealth", ["true", "false"], ids=["enabled", "disabled"])
def test_sweep_deletes_only_what_older_versions_left(tmp_path: Path, stealth: str) -> None:
    root = _project(tmp_path, stealth=stealth)
    bd = root / ".booley"
    owned = root / ".booley-projected-demo.core"
    owned.write_bytes(_OWNED)
    foreign = root / ".booley-projected-foreign.core"
    foreign.write_bytes(b"user data\n")
    outside_owned = tmp_path / "outside-owned.core"
    outside_owned.write_bytes(_OWNED)
    linked_core = root / ".booley-projected-linked.core"
    symlink_or_skip(linked_core, outside_owned)
    gone = [
        bd / "tmp" / "fusesoc-isolated-cores",
        bd / "tmp" / "core-projection-publication",
        bd / ".runtime/edalize/lint/demo/core-mirror",
        bd / ".runtime/edalize/sim/demo/g/0a/core-mirror",
        bd / ".runtime/edalize/lint/.plan-1/demo/core-mirror",
        bd / ".runtime/mutation/campaign/builds/baseline/core-mirror",
        bd / "job_logs/s1/.runtime/mutation/campaign/builds/baseline/core-mirror",
    ]
    deeper = bd / ".runtime/edalize/lint/demo/src/x/core-mirror"
    outside = tmp_path / "outside"
    linked = bd / ".runtime/edalize/synth/linked"
    for directory in (*gone, deeper, outside / "core-mirror"):
        directory.mkdir(parents=True)
        (directory / "keep.sv").write_bytes(b"x\n")
    (gone[2] / "pending.json").write_bytes(
        b"x\n"
    )  # a mirrored user file, not a publication record
    linked.parent.mkdir(parents=True)
    symlink_or_skip(linked, outside, target_is_directory=True)

    assert set(_cleanup().leftover_paths(root)) == {owned, *gone}
    assert set(_cleanup().sweep_leftovers(root)) == {owned, *gone}

    assert sorted(path.name for path in root.iterdir()) == [
        ".booley",
        foreign.name,
        linked_core.name,
    ]
    assert foreign.read_bytes() == b"user data\n"
    assert linked_core.is_symlink()
    assert outside_owned.read_bytes() == _OWNED
    assert deeper.is_dir()
    assert (outside / "core-mirror" / "keep.sv").is_file()
    assert _cleanup().leftover_paths(root) == ()


def test_launcher_names_match_the_sweep() -> None:
    launcher = import_module("booley.fusesoc.launcher")
    assert launcher._PROJECTED_CORE_PREFIX == _cleanup().PROJECTED_CORE_PREFIX
    assert _cleanup()._MARKER_PREFIX.encode() == launcher._PROJECTION_MARKER


def test_unreadable_candidate_is_not_an_owned_copy(tmp_path: Path) -> None:
    launcher = import_module("booley.fusesoc.launcher")
    missing = tmp_path / ".booley-projected-gone.core"
    assert not launcher._is_owned_projection(missing)

    root = _project(tmp_path)
    as_dir = root / ".booley-projected-dir.core"
    as_dir.mkdir()
    assert not launcher._is_owned_projection(as_dir)
    assert _cleanup().leftover_paths(root) == ()


def test_unrecorded_file_named_like_a_temporary_is_kept(tmp_path: Path) -> None:
    root = _project(tmp_path)
    user = root / f".{_TEMPORARY}"
    user.write_bytes(_OWNED)

    _cleanup().sweep_leftovers(root)

    assert user.read_bytes() == _OWNED


def _write_pending_record(root: Path, record: object) -> Path:
    state = root / ".booley" / "tmp" / "core-projection-publication"
    state.mkdir(parents=True, exist_ok=True)
    (state / "pending.json").write_bytes(json.dumps(record).encode())
    return state


@pytest.mark.parametrize(
    "case", ["partial-write", "exact-created", "mismatched-record", "already-gone"]
)
def test_sweep_removes_the_temporary_of_a_killed_older_publication(
    tmp_path: Path, case: str
) -> None:
    root = _project(tmp_path)
    leftover = root / f".{_TEMPORARY}"

    if case == "partial-write":
        leftover.write_bytes(b"partial")
        record: dict[str, object] = {
            "temporary": str(leftover),
            "content": "partial content",
            "created": None,
        }
        expect_kept = False
    elif case == "exact-created":
        leftover.write_bytes(b"full content")
        st = leftover.lstat()
        record = {
            "temporary": str(leftover),
            "content": "full content",
            "created": [st.st_dev, st.st_ino],
        }
        expect_kept = False
    elif case == "mismatched-record":
        leftover.write_bytes(b"user replaced")
        st = leftover.lstat()
        record = {
            "temporary": str(leftover),
            "content": "full content",
            "created": [st.st_dev, st.st_ino],
        }
        expect_kept = True
    else:
        record = {"temporary": str(leftover), "content": "partial content", "created": None}
        expect_kept = False

    state = _write_pending_record(root, record)
    _cleanup().sweep_leftovers(root)

    assert leftover.exists() is expect_kept
    assert not state.exists()


def test_sweep_does_not_traverse_symlinked_publication_state(tmp_path: Path) -> None:
    root = _project(tmp_path)
    target = root / f".{_TEMPORARY}"
    target.write_bytes(b"partial")
    outside = tmp_path / "outside-publication"
    outside.mkdir()
    pending = outside / "pending.json"
    record = {"temporary": str(target), "content": "partial content", "created": None}
    pending.write_bytes(json.dumps(record).encode())
    state_link = root / ".booley" / "tmp" / "core-projection-publication"
    state_link.parent.mkdir(parents=True)
    symlink_or_skip(state_link, outside, target_is_directory=True)

    assert _cleanup().leftover_paths(root) == ()
    assert _cleanup().sweep_leftovers(root) == ()
    assert target.read_bytes() == b"partial"
    assert pending.is_file()


def test_sweep_guards_symlinked_booley_dir_pending_link_and_cross_dir_record(
    tmp_path: Path,
) -> None:
    # 1. Symlinked .booley itself is never traversed or deleted.
    outside_booley = tmp_path / "outside-booley"
    isolated = outside_booley / "tmp" / "fusesoc-isolated-cores"
    isolated.mkdir(parents=True)
    linked_root = tmp_path / "linked-repo"
    linked_root.mkdir()
    symlink_or_skip(linked_root / ".booley", outside_booley, target_is_directory=True)
    assert _cleanup().leftover_paths(linked_root) == ()
    assert _cleanup().sweep_leftovers(linked_root) == ()
    assert isolated.is_dir()

    # 2. Symlinked pending.json (valid or dangling) is neither followed nor deleted.
    root = _project(tmp_path)
    victim = root / f".{_TEMPORARY}"
    victim.write_bytes(b"partial")
    outside_record = tmp_path / "outside-pending.json"
    outside_record.write_bytes(
        json.dumps({"temporary": str(victim), "content": "partial", "created": None}).encode()
    )
    state = root / ".booley" / "tmp" / "core-projection-publication"
    state.mkdir(parents=True)
    pending_link = state / "pending.json"
    symlink_or_skip(pending_link, outside_record)
    assert _cleanup().leftover_paths(root) == ()
    assert _cleanup().sweep_leftovers(root) == ()
    assert victim.read_bytes() == b"partial"
    assert pending_link.is_symlink()

    outside_record.unlink()  # dangling pending.json symlink still shields state
    assert _cleanup().leftover_paths(root) == ()
    assert _cleanup().sweep_leftovers(root) == ()
    assert pending_link.is_symlink()

    # 3. A pending record pointing outside project_root is dropped without deleting the target.
    pending_link.unlink()
    other_dir = tmp_path / "other-project"
    other_dir.mkdir()
    other_victim = other_dir / f".{_TEMPORARY}"
    other_victim.write_bytes(b"partial")
    _write_pending_record(
        root, {"temporary": str(other_victim), "content": "partial", "created": None}
    )
    _cleanup().sweep_leftovers(root)
    assert other_victim.read_bytes() == b"partial"
    assert not state.exists()


def test_unremovable_temporary_keeps_its_claim_until_it_can_be_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path)
    leftover = root / f".{_TEMPORARY}"
    leftover.write_bytes(b"partial")
    state = _write_pending_record(
        root, {"temporary": str(leftover), "content": "partial content", "created": None}
    )
    real_unlink = Path.unlink

    def busy(self: Path, missing_ok: bool = False) -> None:
        if self == leftover:
            raise PermissionError("sharing violation")
        real_unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", busy)
        _cleanup().sweep_leftovers(root)
        assert leftover.exists()
        assert (state / "pending.json").exists()
        assert _cleanup().leftover_paths(root) == ()

    _cleanup().sweep_leftovers(root)

    assert not leftover.exists()
    assert not state.exists()


@pytest.mark.parametrize(
    "payload",
    [
        b"not json",
        b"[]",
        json.dumps({"temporary": "/x", "content": None, "created": None}).encode(),
    ],
    ids=["invalid-json", "non-object", "null-content"],
)
def test_unreadable_record_is_dropped_without_deleting_anything(
    tmp_path: Path, payload: bytes
) -> None:
    root = _project(tmp_path)
    state = root / ".booley" / "tmp" / "core-projection-publication"
    state.mkdir(parents=True)
    (state / "pending.json").write_bytes(payload)

    _cleanup().sweep_leftovers(root)

    assert not state.exists()
