"""Clean checkout export of a Git commit: tracked files only, pinned, streamed, refusing LFS."""

from __future__ import annotations

import contextlib
import os
import re
import tracemalloc
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

import pytest
from tests.conftest import require_symlinks
from tests.subprocess_budget import run_bounded_child

from booley.runtime.commit_export import (
    CommitExport,
    CommitExportError,
    SubmoduleDrift,
    export_commit,
    export_scratch,
)
from booley.runtime.pinned_history import raw_git
from booley.targets.catalog import TargetCatalog

FAKE_OID = "a" * 40

CORE_TEMPLATE = (
    "CAPI=2:\n"
    "name: acme:ip:{name}:1.0\n"
    "filesets:\n"
    "  rtl:\n"
    "    files: [rtl.sv]\n"
    "targets:\n"
    "  sim:\n"
    "    flow: sim\n"
    "    flow_options: {{tool: icarus}}\n"
    "    filesets: [rtl]\n"
    "    toplevel: top\n"
)


def git(cwd: Path, *args: str) -> str:
    """Run Git with a fixed identity and no automatic maintenance; return stripped stdout."""
    command = [
        "git",
        "-c",
        "user.name=Export Test",
        "-c",
        "user.email=export@test.invalid",
        "-c",
        "core.autocrlf=false",
        "-c",
        "maintenance.auto=false",
        "-c",
        "gc.auto=0",
        "-c",
        "protocol.file.allow=always",
        *args,
    ]
    return run_bounded_child(command, cwd=cwd, check=True).stdout.strip()


def new_repository(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    return path


def commit_all(repository: Path, message: str = "c", *, staged_only: bool = False) -> str:
    """Commit the working tree, or only what is already staged (gitlinks need that)."""
    if not staged_only:
        git(repository, "add", "-A", "-f")
    git(repository, "commit", "-q", "-m", message, "--allow-empty")
    return git(repository, "rev-parse", "HEAD")


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return path


def add_index_entry(repository: Path, mode: str, path: str, content: str) -> None:
    """Index entry without touching the working tree (works on case-insensitive disks)."""
    source = write(repository.parent / "blob.tmp", content)
    blob = git(repository, "hash-object", "-w", str(source))
    source.unlink()
    git(repository, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}")


def add_gitlink(repository: Path, path: str, oid: str = FAKE_OID) -> None:
    git(repository, "update-index", "--add", "--cacheinfo", f"160000,{oid},{path}")


def listing(root: Path) -> set[str]:
    """Every file or symlink below *root* as a POSIX path."""
    return {
        p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_symlink() or p.is_file()
    }


def assert_refused(repo: Path, head: str, destination: Path, match: str) -> None:
    """The export raises *match* and leaves no destination behind."""
    with pytest.raises(CommitExportError, match=match):
        export_commit(repo, head, destination)
    assert not destination.exists()
    assert not [p for p in destination.parent.iterdir() if ".export-" in p.name]


@pytest.fixture(autouse=True)
def no_ambient_booley_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BOOLEY_DIR", raising=False)


def test_export_holds_exactly_the_commits_tracked_files(tmp_path: Path) -> None:

    require_symlinks(tmp_path)
    repo = new_repository(tmp_path / "repo")
    write(repo / ".gitignore", "ignored.txt\n")
    write(repo / "rtl" / "a.v", "module a; endmodule\n")
    write(repo / "run.sh", "#!/bin/sh\n")
    (repo / "run.sh").chmod(0o755)
    (repo / "link").symlink_to("rtl/a.v")
    head = commit_all(repo)
    write(repo / "rtl" / "a.v", "live edit\n")
    write(repo / "untracked.v", "x")
    write(repo / "ignored.txt", "x")

    result = export_commit(repo, head, tmp_path / "out")

    assert result == CommitExport(tmp_path / "out", ())
    assert listing(result.root) == {".gitignore", "rtl/a.v", "run.sh", "link"}
    assert not (result.root / ".git").exists()
    assert (result.root / "rtl" / "a.v").read_text() == "module a; endmodule\n"
    assert (result.root / "link").readlink().as_posix() == "rtl/a.v"
    if os.name != "nt":
        assert os.access(result.root / "run.sh", os.X_OK)
        assert not os.access(result.root / "rtl" / "a.v", os.X_OK)
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".out.")] == []


@pytest.mark.parametrize(
    ("attributes", "expected"),
    [
        ("", {"crlf.txt": b"one\r\ntwo\r\n", "data.bin": b"one\ntwo\n", "lf.txt": b"one\ntwo\n"}),
        (
            "*.txt text eol=crlf\n",
            {
                ".gitattributes": b"*.txt text eol=crlf\n",
                "crlf.txt": b"one\r\ntwo\r\n",
                "data.bin": b"one\ntwo\n",
                "lf.txt": b"one\r\ntwo\r\n",
            },
        ),
    ],
    ids=["without-attributes", "with-attributes"],
)
def test_export_applies_only_committed_attributes(
    tmp_path: Path, attributes: str, expected: dict[str, bytes]
) -> None:

    repo = new_repository(tmp_path / "repo")
    if attributes:
        (repo / ".gitattributes").write_bytes(attributes.encode())
    (repo / "lf.txt").write_bytes(b"one\ntwo\n")
    (repo / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
    (repo / "data.bin").write_bytes(b"one\ntwo\n")
    head = commit_all(repo)
    # A conflicting live policy must not reach the export.
    git(repo, "config", "core.autocrlf", "true")
    git(repo, "config", "core.eol", "crlf")
    (repo / ".git/info/attributes").write_bytes(b"* text eol=crlf\n")

    root = export_commit(repo, head, tmp_path / "out").root

    exported = {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }
    assert exported == expected


@pytest.mark.parametrize("body_fails", [False, True], ids=["returns", "raises"])
def test_export_scratch_goes_on_exit_and_a_failed_cleanup_only_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, body_fails: bool
) -> None:
    with contextlib.suppress(KeyboardInterrupt), export_scratch("booley-t-") as scratch:
        write(scratch / "checkout/rtl/a.v", "x")
        if body_fails:
            raise KeyboardInterrupt
    assert not scratch.exists() and caplog.text == ""

    with export_scratch("booley-t-") as scratch:
        scratch.rmdir()
        write(scratch, "not a directory")
    scratch.unlink()
    assert "commit export cleanup failed" in caplog.text


@pytest.mark.parametrize("place", ["working-tree", "booley-directory", "exists"])
def test_destination_inside_working_tree_or_booley_directory_is_refused(
    tmp_path: Path, place: str
) -> None:

    repo = new_repository(tmp_path / "repo")
    write(repo / "a.v", "x")
    head = commit_all(repo)
    destination = {
        "working-tree": repo / "sub" / "out",
        "booley-directory": repo / ".booley" / "out",
        "exists": tmp_path,
    }[place]

    with pytest.raises(CommitExportError, match="destination"):
        export_commit(repo, head, destination)

    assert not (repo / "sub").exists()
    assert not (repo / ".booley").exists()


def make_submodule(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """Parent with submodule ``sub`` (holding nested ``inner``), each at its first commit."""
    inner = new_repository(tmp_path / "inner-origin")
    write(inner / "deep.v", "deep v1\n")
    deep_pin = commit_all(inner)
    sub_origin = new_repository(tmp_path / "sub-origin")
    write(sub_origin / "lib.v", "lib v1\n")
    git(sub_origin, "submodule", "add", "-q", str(inner), "inner")
    sub_pin = commit_all(sub_origin)
    parent = new_repository(tmp_path / "parent")
    write(parent / "top.v", "top\n")
    git(parent, "submodule", "add", "-q", str(sub_origin), "sub")
    git(parent / "sub", "submodule", "update", "--init", "-q")
    return parent, tmp_path, sub_pin, deep_pin


def test_submodule_exported_at_gitlink_and_drift_reported(tmp_path: Path) -> None:

    parent, _, sub_pin, deep_pin = make_submodule(tmp_path)
    head = commit_all(parent)
    sub, deep = parent / "sub", parent / "sub" / "inner"
    write(sub / "lib.v", "lib v2\n")
    sub_head = commit_all(sub, "move sub")
    write(sub / "lib.v", "lib uncommitted\n")
    write(deep / "deep.v", "deep v2\n")
    deep_head = commit_all(deep, "move inner")

    result = export_commit(parent, head, tmp_path / "out")

    assert (result.root / "sub" / "lib.v").read_text() == "lib v1\n"
    assert (result.root / "sub" / "inner" / "deep.v").read_text() == "deep v1\n"
    assert not (result.root / "sub" / ".git").exists()
    assert result.drift == (
        SubmoduleDrift(PurePosixPath("sub"), sub_pin, sub_head, dirty=True),
        SubmoduleDrift(PurePosixPath("sub/inner"), deep_pin, deep_head, dirty=False),
    )


@pytest.mark.parametrize("state", ["uninitialized", "object-absent"])
def test_missing_submodule_objects_name_the_path(tmp_path: Path, state: str) -> None:

    repo = new_repository(tmp_path / "repo")
    write(repo / "top.v", "x")
    git(repo, "add", "top.v")
    if state == "object-absent":
        new_repository(repo / "libs" / "core")
    add_gitlink(repo, "libs/core")
    head = commit_all(repo, staged_only=True)

    assert_refused(repo, head, tmp_path / "out", r"submodule objects missing for libs/core")


@pytest.mark.parametrize("config_dir", [".booley", ".booley/config"])
def test_export_reads_the_submodule_selection_of_either_layout(
    tmp_path: Path, config_dir: str
) -> None:
    repo = new_repository(tmp_path / "repo")
    write(repo / "rtl.v", "rtl\n")
    write(repo / config_dir / "booley.toml", "[submodules]\npaths = []\n")
    git(repo, "add", "rtl.v", config_dir)
    add_gitlink(repo, "unselected")
    head = commit_all(repo, staged_only=True)

    result = export_commit(repo, head, tmp_path / "out")

    assert listing(result.root) == {"rtl.v", ".booley/config/booley.toml"}


def make_versioned_booley_directory(tmp_path: Path) -> tuple[Path, Path]:
    """RTL checkout plus a Booley Directory repository holding committed and live edits."""
    main = new_repository(tmp_path / "main")
    write(main / ".gitignore", ".booley/\n")
    write(main / "rtl.v", "rtl\n")
    git(main, "add", ".gitignore", "rtl.v")
    add_gitlink(main, "unselected")
    commit_all(main, staged_only=True)
    booley = new_repository(main / ".booley")
    write(booley / "config" / "booley.toml", "[submodules]\npaths = []\n")
    write(booley / "config" / "cores" / "x.core", "committed\n")
    commit_all(booley)
    write(booley / "config" / "cores" / "x.core", "uncommitted edit\n")
    # An uncommitted selection that, if read, would fail on the fake ``unselected`` gitlink.
    write(booley / "config" / "booley.toml", '[submodules]\npaths = ["unselected"]\n')
    write(booley / "new.core", "untracked\n")
    return main, booley


def assert_booley_repository_refused(repo: Path, head: str, destination: Path) -> None:
    """The export names the Booley Directory's repository and leaves it untouched."""
    metadata = repo / ".booley" / ".git"
    refs = git(repo / ".booley", "for-each-ref")
    index = (metadata / "index").read_bytes()
    assert_refused(repo, head, destination, r"\.git.*its own Git repository.*booley doctor")
    assert git(repo / ".booley", "for-each-ref") == refs
    assert (metadata / "index").read_bytes() == index


@pytest.mark.parametrize("layout", ["ignored", "gitlink"])
def test_a_booley_directory_repository_is_refused_by_the_export(
    tmp_path: Path, layout: str
) -> None:

    repo = new_repository(tmp_path / "repo")
    write(repo / "rtl.v", "x")
    if layout == "ignored":
        write(repo / ".gitignore", ".booley/\n")
        head = commit_all(repo)
    else:
        git(repo, "add", "rtl.v")
        add_gitlink(repo, ".booley")
        head = commit_all(repo, staged_only=True)
    booley = new_repository(repo / ".booley")
    write(booley / "config" / "cores" / "x.core", "bd\n")
    commit_all(booley)

    assert_booley_repository_refused(repo, head, tmp_path / "out")


def test_filesystem_failure_is_a_commit_export_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    repo = new_repository(tmp_path / "repo")
    write(repo / "a.v", "x")
    head = commit_all(repo)

    def fail(*_args: object) -> None:
        raise PermissionError("read-only destination")

    monkeypatch.setattr("booley.runtime.commit_export.materialize_tree", fail)

    assert_refused(repo, head, tmp_path / "out", "read-only destination")


def test_export_ignores_ambient_booley_directory_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    foreign = new_repository(tmp_path / "foreign")
    write(foreign / "foreign.txt", "foreign\n")
    commit_all(foreign)
    monkeypatch.setenv("BOOLEY_DIR", str(foreign))
    repo = new_repository(tmp_path / "repo")
    write(repo / "rtl.v", "x")
    head = commit_all(repo)

    result = export_commit(repo, head, tmp_path / "out")

    assert listing(result.root) == {"rtl.v"}
    booley = new_repository(repo / ".booley")
    commit_all(booley)
    with monkeypatch.context() as ambient:
        ambient.setenv("GIT_DIR", str(foreign / ".git"))
        with pytest.raises(CommitExportError, match="its own Git repository"):
            export_commit(repo, head, tmp_path / "refused")


@pytest.mark.parametrize(
    ("attributes", "path"),
    [
        ("*.bin filter=lfs diff=lfs merge=lfs", "big.bin"),
        ("*.txt working-tree-encoding=UTF-16", "a.txt"),
    ],
    ids=["filter", "working-tree-encoding"],
)
def test_filter_and_encoding_attributes_refused(
    tmp_path: Path, attributes: str, path: str
) -> None:

    repo = new_repository(tmp_path / "repo")
    # Index entries directly: `git add` itself would run the (absent) filter or re-encode.
    add_index_entry(repo, "100644", ".gitattributes", attributes + "\n")
    add_index_entry(repo, "100644", path, "payload\n")
    head = commit_all(repo, staged_only=True)

    assert_refused(repo, head, tmp_path / "out", rf"{re.escape(path)}.*Git LFS")


@pytest.mark.parametrize(
    "paths",
    [("A.v", "a.v"), ("a", "A/x"), ("dir/f", "DIR/g"), ("caf\u00e9.v", "cafe\u0301.v")],
    ids=["same-name", "file-vs-directory", "parent-directories", "unicode-normalization"],
)
def test_case_colliding_paths_refused(tmp_path: Path, paths: tuple[str, str]) -> None:

    repo = new_repository(tmp_path / "repo")
    for path in paths:
        add_index_entry(repo, "100644", path, f"{path}\n")
    head = commit_all(repo, staged_only=True)

    assert_refused(repo, head, tmp_path / "out", "case-colliding")


@pytest.mark.timeout(120)
def test_export_streams_each_file_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:

    repo = new_repository(tmp_path / "repo")
    blobs = {f"big{i}.bin": os.urandom(2 * 1024 * 1024) for i in range(8)}
    for name, data in blobs.items():
        (repo / name).write_bytes(data)
    head = commit_all(repo)
    launches: list[Sequence[str]] = []
    real_raw_git = raw_git

    def recording(repository: Path, *args: str, **kwargs: object) -> bytes:
        if "checkout-index" in args:
            launches.append(args)
        return real_raw_git(repository, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr("booley.runtime.commit_export.raw_git", recording)
    tracemalloc.start()
    try:
        result = export_commit(repo, head, tmp_path / "out")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 4 * 1024 * 1024  # 16 MiB of content never sits in Python memory
    assert len(launches) == 1
    work_tree = next(a for a in launches[0] if a.startswith("--work-tree="))
    assert Path(work_tree.removeprefix("--work-tree=")).parent == tmp_path
    assert {name: (result.root / name).read_bytes() for name in blobs} == blobs


def test_untracked_live_core_is_not_an_exported_target(tmp_path: Path) -> None:

    repo = new_repository(tmp_path / "repo")
    write(repo / ".gitignore", ".booley/\n")
    write(repo / "rtl.sv", "module top; endmodule\n")
    write(repo / "alpha.core", CORE_TEMPLATE.format(name="alpha"))
    head = commit_all(repo)
    booley = repo / ".booley"
    write(booley / "config" / "cores" / "beta.core", CORE_TEMPLATE.format(name="beta"))
    write(repo / "live_rtl.core", CORE_TEMPLATE.format(name="live_rtl"))
    write(
        booley / "config" / "cores" / "live_booley.core", CORE_TEMPLATE.format(name="live_booley")
    )

    result = export_commit(repo, head, tmp_path / "out")

    live = {h.vlnv for h in TargetCatalog.build(repo).list()}
    exported = {h.vlnv for h in TargetCatalog.build(result.root).list()}
    # `.booley/config/cores/` is retired: its files declare no Target, live or exported.
    assert live == {"acme:ip:alpha:1.0", "acme:ip:live_rtl:1.0"}
    assert exported == {"acme:ip:alpha:1.0"}


def test_export_normalizes_old_layout_and_retargets_symlinks(tmp_path: Path) -> None:
    from booley.core.booley_dir import BooleyPaths
    from booley.core.booley_layout import old_layout_error

    require_symlinks(tmp_path)
    repo = new_repository(tmp_path / "repo")
    write(
        repo / ".booley/booley.toml",
        '[coverage.waivers]\nanchor = "project_data_repository"\ndirectory = "waivers"\n',
    )
    write(repo / ".booley/tests.toml", "[tests]\n")
    write(repo / ".booley/metrics.toml", "[defaults.sim]\n")
    write(repo / ".booley/waivers/sim.toml", "# waiver\n")
    write(repo / ".booley/runtime/doctor/core-resolve/item.txt", "cr\n")
    write(repo / ".booley/runtime/doctor/state.json", "{}\n")
    write(repo / ".booley/FUSESOC_IGNORE", "")
    write(repo / "scripts/setup.sh", "#!/bin/sh\n")
    (repo / ".booley/hooks").mkdir(parents=True)
    (repo / ".booley/hooks/post-setup.sh").symlink_to("../../scripts/setup.sh")
    (repo / ".booley/hooks/link_cfg").symlink_to("../booley.toml")
    (repo / ".booley/hooks/link_nested").symlink_to("../runtime/doctor/core-resolve/item.txt")
    head = commit_all(repo)

    result = export_commit(repo, head, tmp_path / "out")
    booley = result.root / ".booley"

    assert old_layout_error(booley) is None
    assert BooleyPaths.for_checkout(result.root).checkout_dir == booley.resolve()
    assert listing(result.root) == {
        ".booley/FUSESOC_IGNORE",
        ".booley/build/core-resolve/item.txt",
        ".booley/common/runtime/doctor/state.json",
        ".booley/config/booley.toml",
        ".booley/config/hooks/link_cfg",
        ".booley/config/hooks/link_nested",
        ".booley/config/hooks/post-setup.sh",
        ".booley/config/metrics.toml",
        ".booley/config/tests.toml",
        ".booley/config/waivers/sim.toml",
        "scripts/setup.sh",
    }
    assert (booley / "config/hooks/post-setup.sh").resolve() == (
        result.root / "scripts/setup.sh"
    ).resolve()
    assert (booley / "config/hooks/link_cfg").resolve() == (
        booley / "config/booley.toml"
    ).resolve()
    assert (booley / "config/hooks/link_nested").resolve() == (
        booley / "build/core-resolve/item.txt"
    ).resolve()


def _commit_refusal_case(repo: Path, case: str) -> str:
    staged_only = False
    if case == "old-cores-dir":
        write(repo / ".booley/cores/top.core", "CAPI=2:\nname: x:ip:top:1\n")
    elif case == "old-cores-symlink":
        (repo / ".booley").mkdir()
        (repo / ".booley/cores").symlink_to("../rtl.v")
    elif case in {"old-booley-gitlink", "old-hooks-nested-gitlink"}:
        git(repo, "add", "rtl.v")
        add_gitlink(repo, ".booley" if case == "old-booley-gitlink" else ".booley/hooks/vendor")
        staged_only = True
    elif case == "old-waiver-gitlink":
        write(
            repo / ".booley/config/booley.toml",
            '[coverage.waivers]\nanchor = "project_data_repository"\ndirectory = "waivers"\n',
        )
        git(repo, "add", "rtl.v", ".booley/config/booley.toml")
        add_gitlink(repo, ".booley/waivers")
        staged_only = True
    elif case == "colliding-booley-toml":
        write(repo / ".booley/booley.toml", "[project]\n")
        write(repo / ".booley/config/booley.toml", "[project]\n")
    elif case == "symlink-config-dir":
        write(repo / ".booley/booley.toml", "[project]\n")
        (repo / ".booley/config").symlink_to("../outside")
    else:
        write(
            repo / ".booley/booley.toml",
            '[coverage.waivers]\nanchor = "project_data_repository"\ndirectory = "config/waivers"\n',
        )
        write(repo / ".booley/config/waivers/w.toml", "# w\n")
    return commit_all(repo, staged_only=staged_only)


@pytest.mark.parametrize(
    "case",
    [
        "old-cores-dir",
        "old-cores-symlink",
        "old-booley-gitlink",
        "old-hooks-nested-gitlink",
        "old-waiver-gitlink",
        "colliding-booley-toml",
        "symlink-config-dir",
        "ambiguous-waiver-dir",
    ],
)
def test_export_refuses_old_cores_and_normalization_conflicts(tmp_path: Path, case: str) -> None:
    repo = new_repository(tmp_path / "repo")
    write(repo / "rtl.v", "module m; endmodule\n")
    if case in {"old-cores-symlink", "symlink-config-dir"}:
        require_symlinks(tmp_path)
    head = _commit_refusal_case(repo, case)
    pattern = {
        "old-booley-gitlink": rf"{head[:12]}.*submodule",
        "colliding-booley-toml": rf"{head[:12]}.*booley\.toml",
        "symlink-config-dir": rf"{head[:12]}.*symlink",
    }.get(case, rf"{head[:12]}.*after the move")
    assert_refused(repo, head, tmp_path / "out", pattern)
    if case == "old-cores-dir":
        git(repo, "rm", "-q", "-r", ".booley/cores")
        write(repo / ".booley/config/cores/top.core", "CAPI=2:\nname: x:ip:top:1\n")
        migrated = commit_all(repo, "migrated")
        assert ".booley/config/cores/top.core" in listing(
            export_commit(repo, migrated, tmp_path / "ok").root
        )


@pytest.mark.parametrize(
    ("case", "pattern"),
    [
        ("waiver-symlink", "after the move"),
        ("waiver-ancestor-gitlink", "after the move"),
        ("new-config-symlink", "symlink"),
        ("escaping-toml", "outside the export"),
        ("escaping-legacy-pipeline-toml", "outside the export"),
        ("hooks-dir-collision", "colliding"),
    ],
)
def test_export_refuses_escaping_config_and_waiver_layout_hazards(
    tmp_path: Path, case: str, pattern: str
) -> None:
    if case in {
        "waiver-symlink",
        "new-config-symlink",
        "escaping-toml",
        "escaping-legacy-pipeline-toml",
    }:
        require_symlinks(tmp_path)
    repo = new_repository(tmp_path / "repo")
    staged_only = False
    if case == "waiver-symlink":
        write(
            repo / ".booley/booley.toml",
            '[coverage.waivers]\nanchor = "project_data_repository"\ndirectory = "waivers"\n',
        )
        (repo / ".booley/waivers").symlink_to("../outside")
    elif case == "waiver-ancestor-gitlink":
        write(
            repo / ".booley/config/booley.toml",
            '[coverage.waivers]\nanchor = "project_data_repository"\ndirectory = "waivers/sub"\n',
        )
        git(repo, "add", ".booley/config/booley.toml")
        add_gitlink(repo, ".booley/waivers")
        staged_only = True
    elif case == "new-config-symlink":
        (repo / ".booley").mkdir()
        (repo / ".booley/config").symlink_to("../outside")
    elif case == "escaping-toml":
        (repo / ".booley/config").mkdir(parents=True)
        write(tmp_path / "outside.toml", "[project]\n")
        (repo / ".booley/config/booley.toml").symlink_to("../../../outside.toml")
    elif case == "escaping-legacy-pipeline-toml":
        write(repo / ".booley/config/booley.toml", "[project]\n")
        write(tmp_path / "outside.toml", "[project]\n")
        (repo / ".booley/pipeline.toml").symlink_to("../../outside.toml")
    else:
        write(repo / ".booley/hooks/a.sh", "# a\n")
        write(repo / ".booley/config/hooks/b.sh", "# b\n")
    head = commit_all(repo, staged_only=staged_only)
    assert_refused(repo, head, tmp_path / "out", rf"{head[:12]}.*{pattern}")


def test_export_normalizes_pruned_nested_container_and_untracked_link_target(
    tmp_path: Path,
) -> None:
    require_symlinks(tmp_path)
    repo = new_repository(tmp_path / "repo")
    write(repo / ".booley/booley.toml", "[project]\n")
    write(repo / ".booley/runtime/doctor/core-resolve/item.txt", "cr\n")
    (repo / ".booley/hooks").mkdir(parents=True)
    (repo / ".booley/hooks/link_cfg").symlink_to("../booley.toml")
    (repo / ".booley/hooks/link_untracked").symlink_to("../.runtime/syn")
    head = commit_all(repo)
    (tmp_path / "sub").mkdir()
    result = export_commit(repo, head, tmp_path / "sub" / ".." / "out")
    booley = result.root / ".booley"
    assert (booley / "build/core-resolve/item.txt").is_file()
    assert (booley / "config/hooks/link_cfg").resolve() == (
        booley / "config/booley.toml"
    ).resolve()
    assert (booley / "config/hooks/link_untracked").readlink().as_posix() == "../../build/syn"
