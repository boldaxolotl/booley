"""Job artifact refresh retention and Project boundary regressions."""

import json
import os
from pathlib import Path

import pytest
from tests.conftest import symlink_or_skip
from tests.sharing_error_support import hold_opens

from booley.flows.progress_lifecycle import progress_document

# private: imported only for bound() to lower the scan bounds (see there).
from booley.runtime.job_observation import _artifacts as job_artifacts
from booley.runtime.job_observation._artifacts import JobArtifactCache


def report(root: Path, endpoint: str, number: int, namespace: str = "flow-reports") -> Path:
    path = root.parent / namespace / endpoint / str(number) / "report.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"run_id": str(number), "passed": True}))
    return path


def progress(path, run="1", **updates):
    data = progress_document(
        flow="sim", run_id=run, phase="complete", targets=[], completed_targets=[], detail={}
    )
    data.update(updates)
    path.write_text(json.dumps(data))
    return path


def spy(monkeypatch, owner, name):
    original, calls = getattr(owner, name), []

    def call(*args, **kwargs):
        calls.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, call)
    return calls


def artifact_reads(monkeypatch) -> list[Path]:
    """Record every binary open of a report or progress document, calling through."""
    original, reads = Path.open, []

    def opened(path, *args, **kwargs):
        mode = args[0] if args else kwargs.get("mode", "r")
        if mode == "rb" and path.name in ("report.json", "progress.json", "result.json"):
            reads.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", opened)
    return reads


def bound(monkeypatch, files, size=None):
    # private: the bounds are 4,096 files and 16 MiB; no small Project reaches them, and no
    # public input lowers them.
    monkeypatch.setattr(job_artifacts, "MAX_ARTIFACTS", files)
    if size is not None:
        monkeypatch.setattr(job_artifacts, "MAX_ARTIFACT_BYTES", size)


def test_multi_root_history_reuses_parses(tmp_path, monkeypatch):
    bound(monkeypatch, 5)
    roots = [tmp_path / str(index) / "jobs" for index in range(3)]
    paths = [
        report(root, "sim", n, "flow-reports" if n % 2 else "mcp-tool-reports")
        for root in roots
        for n in range(4)
    ]
    checkpoints = [progress(root.parent / "flow-reports/sim/1/progress.json") for root in roots]
    before = {p: p.read_bytes() for p in paths + checkpoints}
    reads = artifact_reads(monkeypatch)
    cache = JobArtifactCache(tmp_path)
    for refresh in range(3):
        cache.begin()
        for root in roots:
            assert cache.find(root, "sim", "1", "report") is not None
            assert cache.find(root, "sim", "absent", "progress") is None
        cache.complete()
        expected = paths + checkpoints if refresh == 0 else [paths[0]] if refresh == 2 else []
        assert sorted(reads) == sorted(expected)
        reads.clear()
        if refresh == 1:
            info = paths[0].stat()
            os.utime(paths[0], ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
            assert paths[0].stat().st_mtime_ns != info.st_mtime_ns
    assert {p: p.read_bytes() for p in before} == before


@pytest.mark.parametrize("invalid", [False, True])
def test_overflow_reuses_unchanged_documents(tmp_path, monkeypatch, invalid):
    root = tmp_path / "jobs"
    paths = [progress(report(root, "sim", n).with_name("progress.json"), str(n)) for n in range(3)]
    progress(paths[2], "0", flow="lint")
    if invalid:
        paths[1].write_text("invalid")
    for n, path in enumerate(paths):
        os.utime(path, (100 + n, 100 + n))
    bound(monkeypatch, 0)
    parses = spy(monkeypatch, json, "loads")
    cache = JobArtifactCache(tmp_path)
    for _refresh in range(2):
        cache.begin()
        assert cache.find(root, "sim", "0", "progress")[1] == paths[0]
        assert cache.find(root, "sim", "absent", "progress") is None
        assert cache.find(root, "sim", "another", "progress") is None
        cache.complete()
        assert len(parses) == 3, "unchanged overflow documents were re-parsed"
    progress(paths[1], "1")
    os.utime(paths[1], (200, 200))
    cache.begin()
    assert cache.find(root, "sim", "1", "progress")[1] == paths[1]
    assert len(parses) == 4
    cache.complete()
    cache.begin()
    assert cache.find(root, "sim", "0", "progress")[1] == paths[0]
    assert len(parses) == 4


@pytest.mark.parametrize("kind", ["report", "progress"])
def test_project_boundary_refuses_symlinked_root(tmp_path, monkeypatch, kind):
    real = tmp_path / "real"
    progress(report(real / "project/jobs", "sim", 1).with_name("progress.json"))
    if kind == "progress":
        bound(monkeypatch, 0)
    linked_project = tmp_path / "linked"
    symlink_or_skip(linked_project, real / "project", target_is_directory=True)
    cache = JobArtifactCache(linked_project)
    cache.begin()
    assert cache.find(linked_project / "jobs", "sim", "1", kind) is None


@pytest.mark.parametrize(
    "kind,overflow", [("report", False), ("progress", False), ("progress", True)]
)
def test_transient_report_and_progress_io_is_retried(tmp_path, monkeypatch, kind, overflow):
    root = tmp_path / "jobs"
    path = report(root, "sim", 1)
    progress(path.with_name("progress.json"))
    if overflow:
        bound(monkeypatch, 0)
    cache = JobArtifactCache(tmp_path)
    with monkeypatch.context() as fault:

        def read(*args, **kwargs):
            raise OSError("transient I/O")

        fault.setattr(json, "loads", read)
        cache.begin()
        assert cache.find(root, "sim", "1", kind) is None
        cache.complete()
    cache.begin()
    assert cache.find(root, "sim", "1", kind) is not None


@pytest.mark.parametrize("file_limit,byte_limit", [(2, 100000), (100, 80)])
def test_scan_bounds(tmp_path, monkeypatch, file_limit, byte_limit):
    bound(monkeypatch, file_limit, byte_limit)
    root = tmp_path / "jobs"
    paths = [report(root, "sim", n) for n in range(3)]
    for n, path in enumerate(paths):
        path.write_text(json.dumps({"run_id": "same", "passed": bool(n)}))
        os.utime(path, (100 + n, 100 + n))
    reads = artifact_reads(monkeypatch)
    cache = JobArtifactCache(tmp_path)
    cache.begin()
    assert cache.find(root, "sim", "same", "report")[1] == paths[-1]
    assert cache.find(root, "sim", "missing", "report") is None
    assert len(reads) == 2
    assert cache.diagnostics == [f"Job artifact history exceeds scan bound: {root}/sim"]


@pytest.mark.parametrize("file_limit,byte_limit", [(2, 100000), (100, 30)])
def test_job_directory_report_scan_bounds(tmp_path, monkeypatch, file_limit, byte_limit):
    bound(monkeypatch, file_limit, byte_limit)
    root = tmp_path / "jobs"
    paths = [root / f"job-{n}" / "report.json" for n in range(3)]
    for n, path in enumerate(paths):
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"number": n}))
        os.utime(path, (100 + n, 100 + n))
    reads = artifact_reads(monkeypatch)
    cache = JobArtifactCache(tmp_path)
    cache.begin()
    found = [cache.find_job_report(root, f"job-{n}") for n in range(3)]
    assert found == [None, ({"number": 1}, paths[1]), ({"number": 2}, paths[2])]
    assert sorted(reads) == paths[1:]
    assert cache.diagnostics == [f"Job artifact history exceeds scan bound: {root}"]


@pytest.mark.parametrize("bad", ["invalid", "[]", '{"run_id": 1}'])
def test_invalid_documents_reused_until_metadata_changes(tmp_path, monkeypatch, bad):
    root = tmp_path / "jobs"
    path = report(root, "sim", 1)
    path.write_text(bad)
    reads = artifact_reads(monkeypatch)
    cache = JobArtifactCache(tmp_path)
    for _ in range(2):
        cache.begin()
        assert cache.find(root, "sim", "1", "report") is None
        assert cache.diagnostics == []
        cache.complete()
    assert reads == [path]
    report(root, "sim", 1)
    cache.begin()
    assert cache.find(root, "sim", "1", "report") is not None
    assert reads == [path, path]


def test_directory_checks_shared_once_and_refreshed_after_link_change(tmp_path, monkeypatch):
    root = tmp_path / "logs/.runtime/jobs"
    paths = [report(root, endpoint, 1) for endpoint in ("sim", "lint")]
    original = Path.lstat
    counts = {}
    directories = {
        parent for path in paths for parent in path.parents if parent.is_relative_to(tmp_path)
    }

    def lstat(path, *args, **kwargs):
        if path in directories:
            counts[path] = counts.get(path, 0) + 1
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", lstat)
    cache = JobArtifactCache(tmp_path)
    cache.begin()
    for endpoint in ("sim", "lint"):
        assert cache.find(root, endpoint, "1", "report") is not None
    assert all(value == 1 for value in counts.values())
    namespace = root.parent / "flow-reports"
    moved = root.parent / "moved"
    namespace.rename(moved)
    namespace.symlink_to(moved, target_is_directory=True)
    cache.begin()
    assert cache.find(root, "sim", "1", "report") is None


@pytest.mark.parametrize(
    ("component", "refusal"),
    [
        (component, refusal)
        for component in range(7)
        for refusal in ("link", "dangling", "non-directory")
    ],
)
@pytest.mark.parametrize("overflow", [True, False])
def test_internal_components_refused(tmp_path, monkeypatch, component, refusal, overflow):
    project = tmp_path / "project"
    root = project / "logs/.runtime/jobs"
    path = progress(report(root, "sim", 1).with_name("progress.json"))
    kind = "progress" if overflow else "report"
    path = path.with_name(kind + ".json")
    source = (path, *path.parents)[component]
    moved = tmp_path / "moved"
    source.rename(moved)
    if refusal == "non-directory":
        source.write_text("not a directory or JSON document")
    else:
        source.symlink_to(
            moved if refusal == "link" else tmp_path / "missing", target_is_directory=component > 0
        )
    if overflow:
        bound(monkeypatch, 0)
    cache = JobArtifactCache(project)
    cache.begin()
    assert cache.find(root, "sim", "1", kind) is None


def test_relative_lexical_project_spelling(tmp_path, monkeypatch):
    report(tmp_path / "project/jobs", "sim", 1)
    monkeypatch.chdir(tmp_path)
    cache = JobArtifactCache(Path("unused/../project"))
    cache.begin()
    assert cache.find(Path("project/jobs"), "sim", "1", "report") is not None


def test_shared_refuse_symlinks_keeps_whole_ancestor_guard(tmp_path):
    from booley.runtime.safe_storage import refuse_symlinks

    real = tmp_path / "real"
    root = real / "project/jobs"
    path = report(root, "sim", 1)
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    with pytest.raises(OSError):
        refuse_symlinks(alias / path.relative_to(real))


@pytest.mark.parametrize("overflow", [True, False])
def test_progress_shape_identity_and_size_limit(tmp_path, monkeypatch, overflow):
    root = tmp_path / "jobs"
    path = report(root, "sim", 1).with_name("progress.json")
    if overflow:
        bound(monkeypatch, 0)
    cache = JobArtifactCache(tmp_path)
    for updates in ({"complete": False}, {"flow": "lint"}, {"run_id": "other"}, {"run_id": 1}):
        progress(path, **updates)
        cache.begin()
        assert cache.find(root, "sim", "1", "progress") is None
    progress(path)
    with path.open("a") as stream:
        stream.write(" " * (2 * 1024 * 1024))
    cache.begin()
    assert cache.find(root, "sim", "1", "progress") is None


@pytest.mark.parametrize("held,found", [(1, True), (100, False)], ids=["transient", "lasting"])
def test_artifact_read_sharing_error(tmp_path, monkeypatch, held, found):
    root = tmp_path / "jobs"
    path = report(root, "sim", 1)
    attempts = hold_opens(monkeypatch, {path: held})
    cache = JobArtifactCache(tmp_path)
    cache.begin()
    result = cache.find(root, "sim", "1", "report")
    if found:
        assert attempts[path] == 2
        assert result is not None and result[0]["run_id"] == "1"
        assert cache.diagnostics == []
    else:
        assert attempts[path] > 1
        assert result is None
        assert len(cache.diagnostics) == 1
        assert cache.diagnostics[0].startswith(f"Job artifact unavailable: {path}: ")


def test_malformed_job_owned_reports_retain_path_without_metadata(tmp_path, monkeypatch):
    root = tmp_path / "jobs"
    cases = {
        "bad-json": b"{not json",
        "bad-utf8": b"\xff\xfe\x80",
        "utf16-bom": json.dumps({"run_id": "utf16-bom", "passed": True}).encode("utf-16"),
        "non-object": b"[1, 2, 3]",
        "deep-json": b"[" * 2000 + b"]" * 2000,
    }
    job_paths = {k: root / k / "report.json" for k in cases}
    flow_paths = {
        k: tmp_path / "flow-reports" / "sim" / f"flow-{k}" / "report.json" for k in cases
    }
    for key, payload in cases.items():
        for path in (job_paths[key], flow_paths[key]):
            path.parent.mkdir(parents=True)
            path.write_bytes(payload)
    for path, payload in (
        (tmp_path / "flow-reports" / "sim" / "1" / "report.json", b"{not json"),
        (root / "too-big" / "report.json", b"{" + b" " * (2 * 1024 * 1024)),
    ):
        path.parent.mkdir(parents=True)
        path.write_bytes(payload)

    reads, cache = artifact_reads(monkeypatch), JobArtifactCache(tmp_path)
    for refresh in range(2):
        cache.begin()
        assert all(cache.find_job_report(root, k) == (None, p) for k, p in job_paths.items())
        assert all(
            cache.find(root, "sim", f"flow-{k}", "report") == (None, p)
            for k, p in flow_paths.items()
        )
        assert cache.find(root, "sim", "1", "report") is None
        assert cache.find_job_report(root, "too-big") is None
        cache.complete()
        if refresh == 1:
            assert reads == []
        reads.clear()

    bound(monkeypatch, 1)
    cache.begin()
    assert sum(cache.find_job_report(root, k) is not None for k in job_paths) == 1
    assert any("scan bound" in d for d in cache.diagnostics)


def test_malformed_symlinked_job_report_is_rejected(tmp_path):
    root = tmp_path / "jobs"
    real = root / "bad-json" / "report.json"
    real.parent.mkdir(parents=True)
    real.write_bytes(b"{not json")
    linked = root / "symlinked" / "report.json"
    linked.parent.mkdir(parents=True)
    symlink_or_skip(linked, real)

    cache = JobArtifactCache(tmp_path)
    cache.begin()
    assert cache.find_job_report(root, "bad-json") == (None, real)
    assert cache.find_job_report(root, "symlinked") is None
    cache.complete()


def test_job_result_fallback_reuses_cache_and_enforces_bounds(tmp_path, monkeypatch):
    root = tmp_path / "jobs"
    paths = [root / f"job-{n}" / "result.json" for n in range(3)]
    for n, path in enumerate(paths):
        path.parent.mkdir(parents=True)
        path.write_bytes(json.dumps({"run_id": f"job-{n}", "summary": f"ok {n}"}).encode())
        os.utime(path, (100 + n, 100 + n))
    linked = root / "linked" / "result.json"
    linked.parent.mkdir(parents=True)
    symlink_or_skip(linked, paths[0])

    reads, cache = artifact_reads(monkeypatch), JobArtifactCache(tmp_path)
    for refresh in range(2):
        cache.begin()
        assert [cache.find_job_result(root, f"job-{n}") for n in range(3)] == [
            ({"run_id": f"job-{n}", "summary": f"ok {n}"}, paths[n]) for n in range(3)
        ]
        assert cache.find_job_result(root, "linked") is None
        cache.complete()
        assert sorted(reads) == (paths if refresh == 0 else [])
        reads.clear()

    bound(monkeypatch, 2, 100000)
    cache.begin()
    assert [cache.find_job_result(root, f"job-{n}") for n in range(3)] == [
        None,
        ({"run_id": "job-1", "summary": "ok 1"}, paths[1]),
        ({"run_id": "job-2", "summary": "ok 2"}, paths[2]),
    ]
    assert cache.diagnostics == [f"Job artifact history exceeds scan bound: {root}"]
