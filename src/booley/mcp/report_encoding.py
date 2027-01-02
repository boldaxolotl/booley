"""SDK-independent report encoding and the MCP output budget policy.

``booley_report`` carries no payload: ``fetched_report`` renders its text under the 64 KB cap.

The encoder preserves the historical character-based text tails and JSON byte
budget. Oversized structured reports fall back to scalar verdict metadata and
bounded recovery pointers under the 64 KB UTF-8 cap. ``mirror_text`` puts the
result's text blocks first in the payload and trims the report, never the text,
to make room. Input reports are never modified.
"""

from __future__ import annotations

import copy
import json
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
_DEFAULT_MAX_STDOUT_BYTES = 12_000
_DEFAULT_MAX_STDERR_BYTES = 4_000
# Over this, `_structured_from_report` returns `reports: []` and `truncated: true`, keeping the
# verdict and artifact pointers so the agent can still open the durable report. The
# ``booley_report`` text has the same cap.
_MAX_STRUCTURED_REPORT_BYTES = 64 * 1024
_FETCHED_HEADER = (
    "flow",
    "mcp_tool",
    "target",
    "passed",
    "exit_code",
    "timestamp",
    "elapsed_s",
    "run_id",
)
_LEFT_OUT_DETAIL = (
    "detail left out to stay within 64 KB; the full report is in the report file above"
)
_CUT_REPORT_TEXT = (
    "... (only the end of report_text is shown; all of it is in the report file below)\n"
)
# The report part keeps at least this much when the mirrored text takes the budget, so the
# verdict scalars and ``run_id`` always survive; artifact pointers are trimmed last, with a tally.
# The ``booley_report`` text reserves it for the end of ``report_text``.
_MIN_RECOVERY_BYTES = 4 * 1024


def _env_positive_int(name: str, default: int) -> int:
    """Read a positive-integer env var; invalid or non-positive falls back.

    Same tolerant style as ``_env_timeout_seconds`` (warn + default on garbage),
    except non-positive values also fall back: a zero/negative byte cap would
    render every MCP tool result empty, which is never what an operator wants.
    """
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("Ignoring invalid %s=%r", name, raw)
        return default
    if value <= 0:
        logger.warning("Ignoring non-positive %s=%r", name, raw)
        return default
    return value


def max_stdout_bytes() -> int:
    """Byte cap for the stdout section of an MCP tool result."""
    return _env_positive_int("BOOLEY_MCP_MAX_STDOUT_BYTES", _DEFAULT_MAX_STDOUT_BYTES)


def max_stderr_bytes() -> int:
    """Byte cap for the stderr section of an MCP tool result."""
    return _env_positive_int("BOOLEY_MCP_MAX_STDERR_BYTES", _DEFAULT_MAX_STDERR_BYTES)


def _implementation_from_report(report: dict[str, Any]) -> dict[str, Any] | None:
    """Return the canonical implementation envelope from a target or aggregate."""
    direct = report.get("implementation")
    if isinstance(direct, dict):
        return direct
    detail = report.get("detail")
    if isinstance(detail, dict) and isinstance(detail.get("implementation"), dict):
        return detail["implementation"]
    return None


def _implementation_artifacts(implementation: dict[str, Any]) -> dict[str, Any]:
    """Collect canonical target artifacts from a target or aggregate envelope."""
    artifacts = implementation.get("artifacts")
    if isinstance(artifacts, dict) and artifacts:
        return artifacts
    found: dict[str, Any] = {}
    results = implementation.get("results")
    if not isinstance(results, dict):
        return found
    for target, result in results.items():
        nested = result.get("artifacts") if isinstance(result, dict) else None
        if isinstance(nested, dict) and nested:
            found[str(target)] = nested
    return found


def _merge_artifacts(found: dict[str, Any], incoming: dict[str, Any]) -> None:
    """Merge artifact pointers without mutating inputs or clobbering sibling keys."""
    for key, value in incoming.items():
        existing = found.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            found[key] = {**existing, **value}
        elif isinstance(value, dict):
            found[key] = dict(value)
        else:
            found[key] = value


def _report_artifacts(report: dict[str, Any]) -> dict[str, Any]:
    """Pull the artifact pointers out of a run report, wherever an endpoint put them.

    Sources are merged in ascending specificity order: legacy per-target and flat
    ``detail`` blocks first, canonical ``implementation`` pointers next (so
    durable ``report`` pointers survive overlapping legacy blocks), and
    top-level ``artifacts`` last. Overlapping per-target dicts are merged into
    fresh dicts so higher-precedence keys win without erasing sibling keys.

    Values are paths, or (for a multi-target Flow such as ``simulate``) a
    per-target mapping of them — either way a few hundred bytes, which is the
    only property the truncation fallback depends on. Returns ``{}`` rather
    than raising on a malformed report: this runs on an already-oversized
    payload, where an exception would cost the agent the text card too.
    """
    found: dict[str, Any] = {}
    detail = report.get("detail")
    if isinstance(detail, dict):
        for key, value in detail.items():
            # One level down: a per-target entry carrying its own block.
            if key not in ("artifacts", "implementation") and isinstance(value, dict):
                nested = value.get("artifacts")
                if isinstance(nested, dict) and nested:
                    _merge_artifacts(found, {key: nested})
        if isinstance(detail.get("artifacts"), dict):
            _merge_artifacts(found, detail["artifacts"])
    implementation = _implementation_from_report(report)
    if implementation is not None:
        _merge_artifacts(found, _implementation_artifacts(implementation))
    if isinstance(report.get("artifacts"), dict):
        _merge_artifacts(found, report["artifacts"])
    return found


def _payload_size(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload).encode("utf-8"))


def _enforce_structured_budget(
    payload: dict[str, Any], budget: int = _MAX_STRUCTURED_REPORT_BYTES
) -> None:
    """Apply a deterministic final guard after all fallback fields are attached."""
    if _payload_size(payload) <= budget:
        return
    artifacts = payload.get("artifacts")
    omission = payload.get("omitted_artifact_entries")
    # A second pass (after the text is mirrored) adds to the first pass's tally.
    omitted_count = omission["count"] if isinstance(omission, dict) else 0
    omitted_sample: list[str] = list(omission["sample"]) if isinstance(omission, dict) else []
    while isinstance(artifacts, dict) and artifacts and _payload_size(payload) > budget:
        key = next(reversed(artifacts))
        artifacts.pop(key)
        omitted_count += 1
        if len(omitted_sample) < 10:
            omitted_sample.insert(0, key)
        payload["omitted_artifact_entries"] = {"count": omitted_count, "sample": omitted_sample}
    if _payload_size(payload) > budget:
        payload.pop("artifacts", None)
    if _payload_size(payload) > budget:
        omission = payload.get("omitted_artifact_entries")
        if isinstance(omission, dict):
            omission["sample"] = []
    if _payload_size(payload) > budget:
        kept = {key: payload[key] for key in ("run_id", "passed") if key in payload}
        payload.clear()
        payload.update({"reports": [], "truncated": True, **kept})


# A passing Target's record shrinks to these keys; the full record stays in ``report.json``.
_PASSING_RECORD_KEYS = (
    "grade",
    "complete",
    "simulation_record_id",
    "observation_counts",
    "artifacts",
    "run_logs",
    "warnings",
)


def _transport_record(record: object) -> object:
    """A passing record's stub, or any other mapping without its per-Test-Run metrics."""
    if not isinstance(record, dict):
        return record
    if record.get("grade") == "pass":
        return {key: record[key] for key in _PASSING_RECORD_KEYS if key in record}
    return {k: v for k, v in record.items() if k not in ("metrics", "sim_metrics")}


def _simulation_transport_report(report: dict[str, Any]) -> dict[str, Any]:
    """Trim a ``sim`` report for the structured payload and the ``booley_report`` text.

    Drops the per-Test-Run maps (``cycle_counts``, ``records.*.metrics`` and
    ``records.*.sim_metrics``), the Pre-Sim preview (``pre_sim_runs`` and
    ``pre_sim_lines``) and all but ``_PASSING_RECORD_KEYS`` of a passing
    record. The full values stay in ``report.json``.
    """
    if report.get("flow") != "sim":
        return report
    report = dict(report)
    report.pop("cycle_counts", None)
    detail = report.get("detail")
    if not isinstance(detail, dict):
        return report
    detail = {k: v for k, v in detail.items() if k not in ("pre_sim_runs", "pre_sim_lines")}
    records = detail.get("records")
    if isinstance(records, dict):
        detail["records"] = {
            selector: _transport_record(record) for selector, record in records.items()
        }
    report["detail"] = detail
    return report


def _utf8_size(text: str) -> int:
    return len(text.encode("utf-8"))


def _fetched_artifact_lines(report: dict[str, Any], budget: int) -> list[str]:
    """The artifact paths of *report*, dropped from the last one on until they fit *budget*."""
    found: dict[str, Any] = {}
    detail = report.get("detail")
    if report.get("flow") == "sim" and isinstance(detail, dict):
        # Collected apart from the other sources, so a Target may have any name.
        found = _implementation_artifacts({"results": detail.get("records")})
        # The shared scan would read a Target named ``artifacts`` as the pointers of ``records``.
        report = {**report, "detail": {k: v for k, v in detail.items() if k != "records"}}
    _merge_artifacts(found, _report_artifacts(report))
    payload: dict[str, Any] = {"artifacts": found} if found else {}
    _enforce_structured_budget(payload, budget)
    return [
        f"{key}: {json.dumps(payload[key])}"
        for key in ("artifacts", "omitted_artifact_entries")
        if key in payload
    ]


def _fetched_report(report: dict[str, Any], path: Path) -> str:
    """The ``booley_report`` text of the *report* read from *path*, within the 64 KB cap.

    Over the cap, artifact paths replace ``detail``; still over, only the end of
    ``report_text`` stays.
    """
    report = _simulation_transport_report(report)
    fields = [f"{k}: {report[k]}" for k in _FETCHED_HEADER if report.get(k) not in (None, "")]
    header = "```text\n" + "\n".join(fields) + "\n```"
    body = str(report.get("report_text") or "")
    file_line = f"report file: {path}"
    detail = report.get("detail")
    has_detail = isinstance(detail, dict) and bool(detail)

    def render(text: str, after: list[str]) -> str:
        section = [header, "--- report ---", text] if text else [header]
        return "\n".join([*section, file_line, *after])

    full = render(body, [f"detail: {json.dumps(detail)}"] if has_detail else [])
    if _utf8_size(full) <= _MAX_STRUCTURED_REPORT_BYTES:
        return full
    notes = [_LEFT_OUT_DETAIL] if has_detail else []
    fixed = _utf8_size(render(_CUT_REPORT_TEXT, notes))
    budget = _MAX_STRUCTURED_REPORT_BYTES - fixed - _MIN_RECOVERY_BYTES
    after = [*notes, *_fetched_artifact_lines(report, budget)]
    short = render(body, after)
    if _utf8_size(short) <= _MAX_STRUCTURED_REPORT_BYTES:
        return short
    data = body.encode("utf-8")
    room = max(_MAX_STRUCTURED_REPORT_BYTES - _utf8_size(render(_CUT_REPORT_TEXT, after)), 0)
    # ``ignore`` drops a character split by the cut.
    tail = data[max(len(data) - room, 0) :].decode("utf-8", errors="ignore")
    return render(_CUT_REPORT_TEXT + tail, after)


def _drop_run_logs(report: dict[str, Any], payload: dict[str, Any], budget: int) -> int:
    """Drop run-log paths, last Target first, until *payload* fits; return how many are left out."""
    detail = report.get("detail")
    records = detail.get("records") if isinstance(detail, dict) else None
    if report.get("flow") != "sim" or not isinstance(records, dict):
        return 0
    stubs = [item for item in records.values() if isinstance(item, dict) and "run_logs" in item]
    for stub in reversed(stubs):
        if _payload_size(payload) <= budget:
            break
        logs = stub["run_logs"]
        stub["run_logs"] = {"listed": [], "omitted": logs["omitted"] + len(logs["listed"])}
    return sum(stub["run_logs"]["omitted"] for stub in stubs)


def _live_checkpoint_summary(
    report: dict[str, Any], budget: int = _MAX_STRUCTURED_REPORT_BYTES
) -> dict[str, Any] | None:
    """Keep current owned log pointers when completed Target detail exceeds the cap."""
    active = report.get("active")
    if report.get("complete") is not False or not isinstance(active, list):
        return None
    summary = {
        key: report[key]
        for key in ("flow", "run_id", "timestamp", "phase", "complete", "partial")
        if key in report
    }
    summary["active"] = [
        {key: item[key] for key in ("target", "stage", "role", "operation", "log") if key in item}
        for item in active
        if isinstance(item, dict)
    ]
    omitted = 0
    while summary["active"] and _payload_size(summary) > budget // 2:
        summary["active"].pop()
        omitted += 1
    if omitted:
        summary["omitted_active_entries"] = omitted
    return summary


def _shrink_active(payload: dict[str, Any], budget: int) -> None:
    """Drop live-checkpoint entries from an already-truncated *payload* until it fits.

    Runs before ``_enforce_structured_budget`` so a second trim keeps the artifact pointers
    and the checkpoint's other fields instead of clearing everything but the verdict.
    """
    active = payload.get("active")
    if not isinstance(active, list):
        return
    omitted = payload.get("omitted_active_entries", 0)
    while active and _payload_size(payload) > budget:
        active.pop()
        omitted += 1
        payload["omitted_active_entries"] = omitted


def _structured_from_report(
    report: dict[str, Any] | None, budget: int = _MAX_STRUCTURED_REPORT_BYTES
) -> dict[str, Any] | None:
    """Bounded ``structuredContent`` payload for a run report, or None.

    Never raises: structured attachment is a best-effort enrichment of the
    text card, so any surprise (unserializable value, odd report shape)
    degrades to text-only rather than failing the MCP tool call.
    """
    try:
        if not isinstance(report, dict) or not report:
            return None
        # The text card names its fields and never shows ``report_blocks``: the
        # blocks are for the Dashboard and the Job notice, so they stay out of the payload.
        report = {
            k: v for k, v in _simulation_transport_report(report).items() if k != "report_blocks"
        }
        payload: dict[str, Any] = {"reports": [report]}
        if isinstance(report.get("passed"), bool):
            payload["passed"] = report["passed"]
        omitted_run_logs = _drop_run_logs(report, payload, budget)
        if _payload_size(payload) > budget:
            # Oversized: keep the cheap scalar verdict, drop the heavy body.
            payload = {"reports": [], "truncated": True}
            if omitted_run_logs:
                payload["omitted_run_logs"] = omitted_run_logs
            live = _live_checkpoint_summary(report, budget)
            if live is not None:
                payload.update(live)
            for key in ("flow", "mcp_tool", "target", "exit_code", "run_id"):
                if report.get(key) is not None:
                    payload[key] = report[key]
            # ...but never drop the artifact pointers. They are a few hundred
            # bytes and they are the whole recovery path: truncation happens on
            # exactly the big, noisy runs where the agent most needs to open
            # the log, and stripping the paths while keeping the verdict left
            # it with a bare "FAIL" and nowhere to go.
            artifacts = _report_artifacts(report)
            if artifacts:
                payload["artifacts"] = artifacts
        if isinstance(report.get("passed"), bool):
            payload["passed"] = report["passed"]
        _enforce_structured_budget(payload, budget)
        return payload
    except Exception:  # best-effort enrichment degrades to text-only
        logger.debug("structuredContent attach failed; returning text-only", exc_info=True)
        return None


def _append_stream_section(
    parts: list[str], *, label: str, stream: str, limit: int, mark_truncation: bool
) -> tuple[str, bool]:
    """Append one displayed stream tail and return its dedupe inputs."""
    if not stream:
        return "", False
    truncated = len(stream) > limit
    shown = stream[-limit:] if truncated else stream
    rendered = shown
    if truncated and mark_truncation:
        rendered = (
            f"... (truncated: at least {len(stream) - limit} earlier bytes dropped, "
            f"showing last {limit} bytes; the cap is fixed — narrow the request "
            f"rather than rerun it)\n{shown}"
        )
    parts.append(f"\n--- {label} ---\n{rendered}")
    return shown, truncated


def _stream_shows_report(blob: str, text: str, *, leading_truncated: bool = False) -> bool:
    """Return whether *text* appears in *blob* as a contiguous slice of whole lines."""
    needle = text.lstrip("\r\n").rstrip().splitlines()
    if not needle:
        return False
    haystack = blob.splitlines()
    start = 1 if leading_truncated else 0
    limit = len(haystack) - len(needle) + 1
    return any(haystack[i : i + len(needle)] == needle for i in range(start, limit))


def _append_report_section(
    parts: list[str],
    report: dict[str, Any] | None,
    *,
    shown_stdout: str,
    stdout_truncated: bool,
    shown_stderr: str,
    stderr_truncated: bool,
) -> None:
    """Append durable report fields not already visible in displayed streams."""
    if not report:
        return
    detail = report.get("detail")
    report_lines = []
    for field in ("status", "summary", "errors", "report_text"):
        if field not in report:
            continue
        if field == "report_text" and (
            _stream_shows_report(
                shown_stdout, str(report[field]), leading_truncated=stdout_truncated
            )
            or _stream_shows_report(
                shown_stderr, str(report[field]), leading_truncated=stderr_truncated
            )
        ):
            continue
        report_lines.append(f"{field}: {report[field]}")
    if isinstance(detail, dict):
        for field in ("reason", "error"):
            if detail.get(field):
                report_lines.append(f"detail.{field}: {detail[field]}")
    if report_lines:
        parts.append("\n--- report ---\n" + "\n".join(report_lines))


def _format_mcp_tool_result(
    exit_code: int, stdout: str, stderr: str, report: dict[str, Any] | None = None
) -> str:
    """Format hybrid MCP tool result (stdout + report fields)."""
    parts = [f"EXIT_CODE: {exit_code}"]

    shown_stdout, stdout_truncated = _append_stream_section(
        parts, label="stdout", stream=stdout, limit=max_stdout_bytes(), mark_truncation=True
    )
    shown_stderr, stderr_truncated = _append_stream_section(
        parts, label="stderr", stream=stderr, limit=max_stderr_bytes(), mark_truncation=False
    )
    _append_report_section(
        parts,
        report,
        shown_stdout=shown_stdout,
        stdout_truncated=stdout_truncated,
        shown_stderr=shown_stderr,
        stderr_truncated=stderr_truncated,
    )

    return "\n".join(parts)


class ReportEncoder:
    """Encode result text and optional structured reports without SDK objects."""

    @staticmethod
    def text_result(
        exit_code: int, stdout: str, stderr: str, report: dict[str, Any] | None = None
    ) -> str:
        """Render bounded stream tails and deduplicated durable report fields."""
        return _format_mcp_tool_result(exit_code, stdout, stderr, report)

    @staticmethod
    def structured_report(report: dict[str, Any] | None) -> dict[str, Any] | None:
        """Return a budgeted JSON payload, or None for text-only fallback."""
        return _structured_from_report(report)

    @staticmethod
    def fetched_report(report: dict[str, Any], path: Path) -> str:
        """Return the bounded text of a stored report, naming the file it was read from."""
        return _fetched_report(report, path)

    @staticmethod
    def mirror_text(texts: list[str], payload: dict[str, Any]) -> dict[str, Any]:
        """Return *payload* led by a ``text`` field holding every text block of the result.

        Some clients show the model only ``structuredContent``, so the text must ride in
        it. Over the 64 KB cap the report part is rebuilt smaller (never below
        ``_MIN_RECOVERY_BYTES``); the text is never trimmed, so the payload exceeds the cap
        by at most the text's excess plus that floor. *payload* is not modified.
        """
        mirrored = {"text": texts, **payload}
        if _payload_size(mirrored) <= _MAX_STRUCTURED_REPORT_BYTES:
            return mirrored
        budget = max(
            _MAX_STRUCTURED_REPORT_BYTES - _payload_size({"text": texts}), _MIN_RECOVERY_BYTES
        )
        reports = payload.get("reports")
        rebuilt = _structured_from_report(reports[0], budget) if reports else None
        if rebuilt is None:
            rebuilt = copy.deepcopy(payload)
            _shrink_active(rebuilt, budget)
            _enforce_structured_budget(rebuilt, budget)
        return {"text": texts, **rebuilt}
