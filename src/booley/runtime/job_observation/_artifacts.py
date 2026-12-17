"""Bounded read-only indexes of exact Job artifacts, reused by Dashboard refreshes."""

import json
import os
import stat
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from booley.core.boundary import require_dict
from booley.core.progress_shape import validate_progress_shape
from booley.core.sharing_retry import is_transient_read_error, read_file_bytes
from booley.runtime import job_records

MAX_ARTIFACTS = 4096
MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
Artifact = tuple[dict[str, Any] | None, Path]
FileEntry = tuple[int, int, dict[str, Any] | None]


def _absolute(path: Path) -> Path:
    return Path(os.path.abspath(path))  # noqa: PTH100 — preserve symlinks


class JobArtifactCache:
    """Reuse parsed artifacts present in successful refreshes."""

    def __init__(self, project: Path) -> None:
        self._project = _absolute(project)
        self._committed: dict[Path, FileEntry] = {}
        self.begin()

    def begin(self, extra_roots: Sequence[Path] = ()) -> None:
        """Start a refresh; reports may also live under *extra_roots* (besides the Project)."""
        self._allowed = (self._project, *(_absolute(root) for root in extra_roots))
        self._next: dict[Path, FileEntry] = {}
        self._indexes: dict[tuple[Path, str], dict[tuple[str, str], Artifact]] = {}
        self._overflow: dict[tuple[Path, str], Iterator[tuple[int, int, Path]]] = {}
        self._directories: set[Path] = set()
        self._job_reports: dict[Path, dict[str, Artifact]] = {}
        self._job_results: dict[Path, dict[str, Artifact]] = {}
        self.diagnostics: list[str] = []

    def complete(self) -> None:
        self._committed = self._next

    def find(
        self,
        root: Path,
        endpoint: str,
        run_id: str,
        kind: str,
        *,
        reports_parent: Path | None = None,
    ) -> Artifact | None:
        """Report or progress of one run; reports live under *reports_parent* (default: ``root.parent``)."""
        root = _absolute(root)
        parent = root.parent if reports_parent is None else _absolute(reports_parent)
        # An explicit parent is its own scan root; the default keeps the records root.
        scan_root = root if reports_parent is None else parent
        key = (scan_root, endpoint)
        if key not in self._indexes:
            self._indexes[key] = self._index(scan_root, endpoint, parent)
        index = self._indexes[key]
        if (kind, run_id) not in index and kind == "progress":
            for entry in self._overflow.get(key, ()):
                if entry[2].name == "progress.json":
                    self._load(entry, endpoint, index)
                    if (kind, run_id) in index:
                        break
        return index.get((kind, run_id))

    def find_job_report(self, root: Path, run_id: str) -> Artifact | None:
        """The report a Job keeps in its own directory under the records *root*.

        Keyed by that directory, not by what the document says, under the same file checks
        and scan bounds as an indexed report.
        """
        root = _absolute(root)
        if root not in self._job_reports:
            self._job_reports[root] = self._index_job_files(root, "report.json")
        return self._job_reports[root].get(run_id)

    def find_job_result(self, root: Path, run_id: str) -> Artifact | None:
        """The result a Job keeps in its own directory under the records *root*."""
        root = _absolute(root)
        if root not in self._job_results:
            self._job_results[root] = self._index_job_files(root, "result.json")
        return self._job_results[root].get(run_id)

    def _base_of(self, path: Path) -> Path | None:
        """The Project or allowed extra root holding *path*, if any."""
        return next((base for base in self._allowed if path.is_relative_to(base)), None)

    def _inspect(self, path: Path, *, directory: bool = False) -> os.stat_result | None:
        path = _absolute(path)
        base = self._base_of(path)
        if base is None:
            raise OSError(f"Job artifact path outside Project: {path}")
        for parent in reversed((path, *path.parents)):
            if not parent.is_relative_to(base) or parent in self._directories:
                continue
            info = parent.lstat()
            if stat.S_ISDIR(info.st_mode):
                self._directories.add(parent)
            elif parent != path or directory or path == base:
                raise OSError(f"Job artifact directory unavailable: {parent}")
            elif stat.S_ISLNK(info.st_mode):
                raise OSError(f"Job artifact symlink unavailable: {path}")
            if parent == path:
                return info
        return None

    def _candidates(self, parent: Path, endpoint: str) -> list[tuple[int, int, Path]]:
        candidates = []
        roots = (parent / "flow-reports", parent / "mcp-tool-reports")
        for reports in roots:
            endpoint_directory = reports / endpoint
            try:
                self._inspect(reports, directory=True)
                if reports == roots[0]:
                    self._candidate(reports / (endpoint + ".json"), candidates)
                self._inspect(endpoint_directory, directory=True)
                invocations = tuple(endpoint_directory.iterdir())
            except OSError:
                continue
            for invocation in invocations:
                self._candidate(invocation / "report.json", candidates)
                if invocation.name.isdigit():
                    self._candidate(invocation / "progress.json", candidates)
        return sorted(candidates, key=lambda item: item[0], reverse=True)

    def _candidate(self, path: Path, candidates: list[tuple[int, int, Path]]) -> None:
        try:
            info = self._inspect(path)
            if info is not None and stat.S_ISREG(info.st_mode) and info.st_size <= 2 * 1024 * 1024:
                entry = info.st_mtime_ns, info.st_size, path
                candidates.append(entry)
                cached = self._committed.get(path)
                if path.name == "progress.json" and cached and cached[:2] == entry[:2]:
                    self._next[path] = cached
        except OSError:
            pass

    def _index(self, root: Path, endpoint: str, parent: Path) -> dict[tuple[str, str], Artifact]:
        result: dict[tuple[str, str], Artifact] = {}
        if self._base_of(root) is None:
            self.diagnostics.append(f"Job artifact root unavailable: {root}")
            return result
        candidates = self._candidates(parent, endpoint)
        bounded = self._bounded(candidates, f"{root}/{endpoint}")
        if bounded < len(candidates):
            self._overflow[root, endpoint] = iter(candidates[bounded:])
        for entry in candidates[:bounded]:
            self._load(entry, endpoint, result)
        return result

    def _index_job_files(self, root: Path, filename: str) -> dict[str, Artifact]:
        candidates: list[tuple[int, int, Path]] = []
        try:
            for directory in root.iterdir():
                path = (
                    job_records.job_report_path(directory.name, root)
                    if filename == "report.json"
                    else root / directory.name / filename
                )
                self._candidate(path, candidates)
        except OSError:
            return {}
        candidates.sort(key=lambda item: item[0], reverse=True)
        result: dict[str, Artifact] = {}
        for entry in candidates[: self._bounded(candidates, str(root))]:
            ok, data = self._parsed(entry)
            if ok:
                result[entry[2].parent.name] = data, entry[2]
        return result

    def _bounded(self, candidates: list[tuple[int, int, Path]], scope: str) -> int:
        """How many of the newest-first *candidates* fit the scan bounds; says when not all."""
        total = 0
        for index, entry in enumerate(candidates):
            total += entry[1]
            if index >= MAX_ARTIFACTS or total > MAX_ARTIFACT_BYTES:
                self.diagnostics.append(f"Job artifact history exceeds scan bound: {scope}")
                return index
        return len(candidates)

    def _parsed(self, entry: tuple[int, int, Path]) -> tuple[bool, dict[str, Any] | None]:
        """Whether *entry* was readable and its parsed object, reused while stamp and size hold."""
        stamp, size, path = entry
        cached = self._next.get(path, self._committed.get(path))
        try:
            if cached is None or cached[:2] != (stamp, size):
                cached = stamp, size, self._read(path)
        except OSError as exc:
            if is_transient_read_error(exc):
                # Surface a lasting sharing error per item instead of as absent.
                self.diagnostics.append(f"Job artifact unavailable: {path}: {exc}")
            return False, None
        self._next[path] = cached
        return True, cached[2]

    def _load(
        self, entry: tuple[int, int, Path], endpoint: str, result: dict[tuple[str, str], Artifact]
    ) -> None:
        path = entry[2]
        ok, data = self._parsed(entry)
        if not ok:
            return
        kind = "progress" if path.name == "progress.json" else "report"
        if data is None:
            if kind == "report" and path.name == "report.json" and not path.parent.name.isdigit():
                result.setdefault(("report", path.parent.name), (None, path))
            return
        run_id = data.get("run_id")
        if not isinstance(run_id, str):
            return
        if kind == "progress" and data.get("flow") != endpoint:
            return
        key = kind, run_id
        # The unnumbered <flow>.json copies the newest invocation report; a valid run report wins.
        existing = result.get(key)
        if existing is None or existing[0] is None or existing[1].parent.name == "flow-reports":
            result[key] = data, path

    def _read(self, path: Path) -> dict[str, Any] | None:
        try:
            text = read_file_bytes(path).decode("utf-8")
            data = require_dict(json.loads(text), field="Job artifact")
            if path.name == "progress.json":
                validate_progress_shape(data)
            return data
        except (ValueError, UnicodeError, RecursionError):
            return None
