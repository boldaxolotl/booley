"""Process-bound adapter for one stateful Coverage evidence session."""

import json
import os
from collections.abc import Mapping
from pathlib import Path

from booley.core.boundary import require_dict, require_str
from booley.core.sharing_retry import replace_file
from booley.flows.sim.coverage_analysis_input import (
    CoverageSourceClosure,
    coverage_sources,
    open_coverage_point_query,
    verified_source_snapshot,
)
from booley.flows.sim.coverage_evidence import CoverageEvidenceError, CoverageEvidenceSession
from booley.flows.sim.coverage_json import freeze_coverage_mapping

_SessionKey = tuple[str, str, str, str]

_ACTIVE_SESSION: tuple[_SessionKey, CoverageEvidenceSession] | None = None
_TERMINAL_ERROR: tuple[_SessionKey, str] | None = None


def query_active_coverage_evidence(value: Mapping[str, object]) -> dict[str, object]:
    """Query the Coverage Record bound to this isolated nested MCP server."""
    global _ACTIVE_SESSION, _TERMINAL_ERROR

    coverage_record_path = os.environ.get("BOOLEY_COVERAGE_RECORD", "")
    project_root = os.environ.get("BOOLEY_COVERAGE_PROJECT", "")
    source_snapshot = os.environ.get("BOOLEY_COVERAGE_SOURCE_SNAPSHOT", "")
    if not coverage_record_path or not project_root:
        raise CoverageEvidenceError("No active Coverage Record is bound to this tool")
    audit_path = os.environ.get("BOOLEY_COVERAGE_AUDIT", "")
    key = (coverage_record_path, project_root, source_snapshot, audit_path)
    if _TERMINAL_ERROR is not None and _TERMINAL_ERROR[0] == key:
        _write_terminal_audit(key, audit_path, _TERMINAL_ERROR[1])
        raise CoverageEvidenceError(f"Evidence session already failed: {_TERMINAL_ERROR[1]}")
    try:
        if _ACTIVE_SESSION is None or _ACTIVE_SESSION[0] != key:
            if _ACTIVE_SESSION is not None:
                replaced = _ACTIVE_SESSION[1]
                _ACTIVE_SESSION = None
                replaced.close()
            _ACTIVE_SESSION = (
                key,
                _load_session(coverage_record_path, project_root, source_snapshot),
            )
            _TERMINAL_ERROR = None
        result = _ACTIVE_SESSION[1].query(value)
    except (OSError, ValueError) as exc:
        if _ACTIVE_SESSION is not None and _ACTIVE_SESSION[0] == key:
            _ACTIVE_SESSION[1].close()
        _TERMINAL_ERROR = (key, str(exc))
        _write_terminal_audit(key, audit_path, str(exc))
        raise
    if audit_path:
        _write_audit(Path(audit_path), _ACTIVE_SESSION[1].analysis_scope())
    return result


def _write_terminal_audit(key: _SessionKey, audit_path: str, error: str) -> None:
    if not audit_path:
        return
    scope = (
        _ACTIVE_SESSION[1].analysis_scope()
        if _ACTIVE_SESSION is not None and _ACTIVE_SESSION[0] == key
        else {}
    )
    _write_audit(Path(audit_path), {**scope, "terminal_error": error})


def _load_session(
    coverage_record_path: str, project_root: str, source_snapshot: str
) -> CoverageEvidenceSession:
    query = open_coverage_point_query(Path(coverage_record_path))
    try:
        if not source_snapshot:
            sources = coverage_sources(query.metadata, Path(project_root))
            return CoverageEvidenceSession(query, sources)
        document = require_dict(
            json.loads(Path(source_snapshot).read_text(encoding="utf-8")),
            field="verified source snapshot",
        )
        sources = CoverageSourceClosure(
            require_str(document, "target_identity"),
            freeze_coverage_mapping(require_dict(document.get("files"), field="files")),
        )
        sources = verified_source_snapshot(query.metadata, sources)
        if sources is None:
            raise CoverageEvidenceError("Verified source snapshot disagrees with Coverage Record")
        return CoverageEvidenceSession(query, sources)
    except BaseException:
        query.close()
        raise


def _write_audit(path: Path, value: Mapping[str, object]) -> None:
    """Publish the disposable evidence audit atomically for the parent Analyst."""
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
    replace_file(temporary, path)
