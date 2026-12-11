"""Normalize EDA warnings and structural evidence for synthesis.

The public interface deliberately accepts stage-labelled text rather than
paths.  Freshness and filesystem ownership stay with the synthesis pipeline;
warning dialect, grouping, disposition, and representative bounds stay here.

Structural counts come from two Yosys ``check`` passes: the pre-mapping check
(after ``synth``, before mapping) is the main source of combinational loops
because mapped library cells are black boxes to ``check``; the reported loop
count is the larger of the two. The final check owns multi-driven nets after
mapping.

A loop or driver warning from an earlier pass that the completed checks no
longer find was removed by optimization, not reviewed: it stays actionable
unless it is a loop the Project declared with ``expected_comb_loops``.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Literal, cast

from booley.core.boundary import (
    BoundaryError,
    require_bool_value,
    require_dict,
    require_int,
    require_list,
    require_opt_str,
    require_str_value,
)

WarningDisposition = Literal["benign", "advisory", "structural", "informational"]
_VALID_DISPOSITIONS: frozenset[str] = frozenset(
    {"benign", "advisory", "structural", "informational"}
)
# Identity of one warning group: the `_WarningRecord` fields `_warning_summary` counts by
# (tool, code, category, disposition, message_sha256, message, original_bytes, truncated, rationale).
_GroupKey = tuple[str, str | None, str, WarningDisposition, str, str, int, bool, str | None]

# Earlier-pass structural category -> what shows that optimization removed it.
# Only the final check counts multi-driven nets, so its rationale names that check.
_REMOVED_EVIDENCE = {
    "combinational_loop": "the completed structural checks find no combinational loops",
    "multi_driver": "the completed final check finds no multi-driven nets",
}

_SOURCE_ORDER = ("sv2v", "yosys", "openroad", "final_check")
_REPRESENTATIVE_LIMIT = 8
_REPRESENTATIVE_MESSAGE_BYTES = 2 * 1024
_YOSYS_WARNING_RE = re.compile(r"^(?:Warning:|ABC:\s+Warning:)", re.IGNORECASE)
# A located diagnostic from a Yosys frontend: `path:line[:col]: Warning: body`
# (read_verilog, slang on Yosys 0.70) or `path:line:col: warning: body`
# (slang on Yosys 0.69).
_LOCATED_WARNING_RE = re.compile(
    r"^([^\s:][^:]*):(\d+)(?::\d+)?:\s+warning:\s*(.*)$", re.IGNORECASE
)
_SLANG_CODE_RE = re.compile(r"\[(-W[\w-]+)\]$")
_OPENROAD_WARNING_RE = re.compile(
    r"^\[WARNING(?:\s+([A-Z][A-Z0-9_]*-\d+))?\]\s*(.*)$", re.IGNORECASE
)
_PLAIN_WARNING_RE = re.compile(r"^WARNING:\s*", re.IGNORECASE)
_YOSYS_CHECK_COMPLETE_RE = re.compile(r"^Found and reported \d+ problems?\.$", re.MULTILINE)
_BENIGN_STA_0503_RE = re.compile(
    r"^\[WARNING STA-0503\]\s*find_timing_paths -group_count is deprecated\. "
    r"Use -group_path_count instead\.$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class StructuralConditions:
    """Structural counts and completeness of the pre-mapping and final checks."""

    complete: bool = False
    comb_loops: int = 0
    multi_driven: int = 0


@dataclass(frozen=True)
class WarningGroup:
    """One normalized diagnostic group with its raw occurrence count."""

    tool: str
    code: str | None
    category: str
    disposition: WarningDisposition
    message: str
    message_sha256: str
    original_bytes: int
    truncated: bool
    count: int
    rationale: str | None = None

    @property
    def removed(self) -> bool:
        """True for an earlier-pass loop or driver warning the completed checks no longer find."""
        return self.rationale is not None and self.category in _REMOVED_EVIDENCE

    def to_detail(self) -> dict[str, Any]:
        detail: dict[str, Any] = {
            "tool": self.tool,
            "code": self.code,
            "category": self.category,
            "disposition": self.disposition,
            "message": self.message,
            "message_sha256": self.message_sha256,
            "original_bytes": self.original_bytes,
            "truncated": self.truncated,
            "count": self.count,
        }
        if self.rationale:
            detail["rationale"] = self.rationale
        return detail

    @classmethod
    def from_detail(cls, raw: Mapping[str, Any]) -> WarningGroup:
        """Reconstruct one :class:`WarningGroup` from its serialized detail mapping."""
        d = require_dict(raw, field="warning_group")
        disp = require_str_value(d.get("disposition"), field="disposition")
        if disp not in _VALID_DISPOSITIONS:
            raise BoundaryError(f"unsupported warning disposition: {disp!r}")
        return cls(
            tool=require_str_value(d.get("tool"), field="tool"),
            code=require_opt_str(d, "code"),
            category=require_str_value(d.get("category"), field="category"),
            disposition=cast(WarningDisposition, disp),
            message=require_str_value(d.get("message"), field="message", allow_empty=True),
            message_sha256=require_str_value(d.get("message_sha256"), field="message_sha256"),
            original_bytes=_non_negative_warning_int(d.get("original_bytes"), "original_bytes"),
            truncated=require_bool_value(d.get("truncated"), field="truncated"),
            count=_non_negative_warning_int(d.get("count"), "count"),
            rationale=require_opt_str(d, "rationale"),
        )


@dataclass(frozen=True)
class WarningSummary:
    """Bounded structured warning evidence for one synthesis run."""

    total_warnings: int = 0
    unique_warnings: int = 0
    by_tool: Mapping[str, int] = field(default_factory=dict)
    by_category: Mapping[str, int] = field(default_factory=dict)
    by_disposition: Mapping[str, int] = field(default_factory=dict)
    representatives: tuple[WarningGroup, ...] = ()
    # In-memory only (not in to_detail): groups with an actionable disposition,
    # counted over every group rather than the capped representatives.
    actionable_unique_warnings: int = 0

    @property
    def advisory_warnings(self) -> int:
        return int(self.by_disposition.get("advisory", 0))

    @property
    def structural_warnings(self) -> int:
        return int(self.by_disposition.get("structural", 0))

    @property
    def actionable_warnings(self) -> int:
        """Advisory plus structural occurrences; benign and informational are excluded."""
        return self.advisory_warnings + self.structural_warnings

    def to_detail(self, *, include_representatives: bool = True) -> dict[str, Any]:
        detail: dict[str, Any] = {
            "total_warnings": self.total_warnings,
            "unique_warnings": self.unique_warnings,
            "by_tool": dict(self.by_tool),
            "by_category": dict(self.by_category),
            "by_disposition": dict(self.by_disposition),
        }
        if include_representatives:
            detail["representatives"] = [item.to_detail() for item in self.representatives]
        return detail

    @classmethod
    def from_detail(
        cls, raw: Mapping[str, Any], *, actionable_unique_warnings: int | None = None
    ) -> WarningSummary:
        """Reconstruct one :class:`WarningSummary` from its serialized detail mapping."""
        d = require_dict(raw, field="warning_summary")
        reps = tuple(
            WarningGroup.from_detail(item)
            for item in require_list(d.get("representatives", []), field="representatives")
        )
        actionable = (
            actionable_unique_warnings
            if actionable_unique_warnings is not None
            else sum(item.disposition in {"advisory", "structural"} for item in reps)
        )
        return cls(
            total_warnings=_non_negative_warning_int(d.get("total_warnings"), "total_warnings"),
            unique_warnings=_non_negative_warning_int(d.get("unique_warnings"), "unique_warnings"),
            by_tool=_non_negative_count_map(d.get("by_tool"), "by_tool"),
            by_category=_non_negative_count_map(d.get("by_category"), "by_category"),
            by_disposition=_non_negative_count_map(d.get("by_disposition"), "by_disposition"),
            representatives=reps,
            actionable_unique_warnings=actionable,
        )


def _non_negative_warning_int(value: Any, field: str) -> int:
    parsed = require_int(value, field=field)
    if parsed < 0:
        raise BoundaryError(f"{field} must be non-negative, got {value!r}")
    return parsed


def _non_negative_count_map(raw: Any, field: str) -> dict[str, int]:
    return {
        require_str_value(k, field=f"{field} key"): _non_negative_warning_int(v, f"{field}[{k!r}]")
        for k, v in require_dict(raw, field=field).items()
    }


@dataclass(frozen=True)
class SynthDiagnostics:
    """Warning inventory plus authoritative pre-mapping and final structural evidence."""

    warnings: WarningSummary
    structural: StructuralConditions


@dataclass(frozen=True)
class _WarningRecord:
    tool: str
    code: str | None
    category: str
    disposition: WarningDisposition
    message: str
    message_sha256: str
    original_bytes: int
    truncated: bool
    rationale: str | None = None


def _normalize_message(lines: list[str]) -> str:
    return " ".join(" ".join(lines).split())


def _message_excerpt(message: str) -> tuple[str, str, int, bool]:
    """Return bounded display text plus identity for the complete diagnostic."""
    raw = message.encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    if len(raw) <= _REPRESENTATIVE_MESSAGE_BYTES:
        return message, digest, len(raw), False
    suffix = "…"
    budget = _REPRESENTATIVE_MESSAGE_BYTES - len(suffix.encode("utf-8"))
    excerpt = raw[:budget].decode("utf-8", errors="ignore") + suffix
    return excerpt, digest, len(raw), True


def _warning_record(
    tool: str,
    code: str | None,
    category: str,
    disposition: WarningDisposition,
    message: str,
    rationale: str | None = None,
) -> _WarningRecord:
    excerpt, digest, original_bytes, truncated = _message_excerpt(message)
    return _WarningRecord(
        tool, code, category, disposition, excerpt, digest, original_bytes, truncated, rationale
    )


def _printed_and_shown(lines: list[str], project_text: Callable[[str], str]) -> tuple[str, str]:
    """The message as the tool printed it, and as shown with Project paths.

    Each line is renamed before whitespace is collapsed, so a file name with
    repeated spaces still matches the mapping.
    """
    return _normalize_message(lines), _normalize_message([project_text(line) for line in lines])


def _multiline_records(
    text: str, starts: re.Pattern[str], project_text: Callable[[str], str]
) -> list[tuple[str, str]]:
    records: list[tuple[str, str]] = []
    current: list[str] = []
    for line in text.splitlines():
        if starts.match(line):
            if current:
                records.append(_printed_and_shown(current, project_text))
            current = [line]
        elif current and (line.startswith((" ", "\t")) or not line.strip()):
            if line.strip():
                current.append(line)
        elif current:
            records.append(_printed_and_shown(current, project_text))
            current = []
    if current:
        records.append(_printed_and_shown(current, project_text))
    return records


def _category(message: str, code: str | None) -> str:
    lowered = message.lower()
    if "found logic loop in module" in lowered:
        return "combinational_loop"
    if (
        "multiple conflicting drivers for" in lowered
        or "drivers conflicting with a constant" in lowered
    ):
        return "multi_driver"
    if code in {"STA-0349", "STA-0441"}:
        return "constraint"
    if code == "STA-0503":
        return "deprecation"
    return "other"


def _disposition(message: str, category: str) -> tuple[WarningDisposition, str | None]:
    # Unknown warning forms default to "advisory" (actionable), so a new message
    # is never silently ignored; only a known-benign form earns "benign".
    if category in {"combinational_loop", "multi_driver"}:
        return "structural", None
    if _BENIGN_STA_0503_RE.match(message):
        return (
            "benign",
            "Booley-generated deprecated query; reported for traceability and fixed at source.",
        )
    return "advisory", None


def _as_printed(message: str) -> str:
    return message


def _yosys_records(
    text: str, project_text: Callable[[str], str] = _as_printed
) -> list[_WarningRecord]:
    result: list[_WarningRecord] = []
    for message, shown in _multiline_records(text, _YOSYS_WARNING_RE, project_text):
        tool = "abc" if message.lower().startswith("abc:") else "yosys"
        category = _category(message, None)
        disposition, rationale = _disposition(message, category)
        result.append(_warning_record(tool, None, category, disposition, shown, rationale))
    return [*result, *_located_records(text, project_text)]


def _located_records(text: str, project_text: Callable[[str], str]) -> list[_WarningRecord]:
    """Parse single-line located frontend warnings.

    The echoed source line and caret line that follow are never attached, and
    the location prefix is dropped so one warning groups across lines and files.
    """
    result: list[_WarningRecord] = []
    for line in text.splitlines():
        match = _LOCATED_WARNING_RE.match(line)
        if match is None:
            continue
        message, shown = _printed_and_shown(["Warning: " + match.group(3)], project_text)
        code_match = _SLANG_CODE_RE.search(message)
        code = code_match.group(1) if code_match else None
        category = _category(message, code)
        if category == "other":
            result.append(_warning_record("yosys", code, "frontend", "informational", shown))
            continue
        disposition, rationale = _disposition(message, category)
        result.append(_warning_record("yosys", code, category, disposition, shown, rationale))
    return result


def _openroad_records(text: str, project_text: Callable[[str], str]) -> list[_WarningRecord]:
    result: list[_WarningRecord] = []
    for line in text.splitlines():
        match = _OPENROAD_WARNING_RE.match(line)
        if match is None and not _PLAIN_WARNING_RE.match(line):
            continue
        code = match.group(1).upper() if match and match.group(1) else None
        message, shown = _printed_and_shown([line], project_text)
        category = _category(message, code)
        disposition, rationale = _disposition(message, category)
        result.append(_warning_record("openroad", code, category, disposition, shown, rationale))
    return result


def _removed_rationale(category: str, seen: int, expected_comb_loops: int, judged: bool) -> str:
    """Say why a removed structure still matters.

    Only loops have an allowance to declare; a *judged* run defers to the
    structure check, which no Synth Waiver covers for a multi-driven net.
    """
    if judged and category == "combinational_loop":
        verdict = "Synth Waivers judge the design before optimization."
    elif judged:
        verdict = "The structure check fails every multi-driven net before optimization."
    elif category != "combinational_loop":
        verdict = "Removed is not reviewed: check the RTL and fix it."
    else:
        verdict = (
            (
                "Declared as intentional"
                if seen <= expected_comb_loops
                else "Removed is not reviewed: check the RTL, then fix it or declare the count"
            )
            + f": [flows.synth].expected_comb_loops (this run {seen}, declared {expected_comb_loops})."
        )
    return (
        f"An earlier synthesis pass reported this; {_REMOVED_EVIDENCE[category]}, "
        f"so optimization removed it. {verdict}"
    )


def _annotate_removed(
    records: list[_WarningRecord],
    structural: StructuralConditions,
    expected_comb_loops: int,
    judged: bool,
) -> list[_WarningRecord]:
    """Mark earlier-pass loop and driver warnings the completed checks no longer find.

    They stay actionable, except loops within ``expected_comb_loops``: one more
    than declared warns again. Multi-driven nets have no allowance. A run
    *judged* by Synth Waivers names them as the judge instead.
    """
    if not structural.complete:
        return records
    remaining = {
        "combinational_loop": structural.comb_loops,
        "multi_driver": structural.multi_driven,
    }
    seen = Counter(item.category for item in records)
    result: list[_WarningRecord] = []
    for item in records:
        if remaining.get(item.category, 1):
            result.append(item)
            continue
        declared = (
            item.category == "combinational_loop" and seen[item.category] <= expected_comb_loops
        )
        result.append(
            replace(
                item,
                disposition="informational" if declared else "advisory",
                rationale=_removed_rationale(
                    item.category, seen[item.category], expected_comb_loops, judged
                ),
            )
        )
    return result


def _records(
    sources: Mapping[str, str],
    structural: StructuralConditions,
    project_text: Callable[[str], str],
    expected_comb_loops: int,
    judged: bool,
) -> list[_WarningRecord]:
    records: list[_WarningRecord] = []
    for source in _SOURCE_ORDER:
        text = sources.get(source, "")
        if not text:
            continue
        if source == "openroad":
            records.extend(_openroad_records(text, project_text))
        elif source == "sv2v":
            records.extend(_sv2v_records(text, project_text))
        elif source == "final_check":
            records.extend(_yosys_records(text, project_text))
        else:
            records.extend(
                _annotate_removed(
                    _yosys_records(text, project_text), structural, expected_comb_loops, judged
                )
            )
    if not judged:
        return records
    return [
        replace(item, disposition="informational") if item.category in _REMOVED_EVIDENCE else item
        for item in records
    ]


def _sv2v_records(text: str, project_text: Callable[[str], str]) -> list[_WarningRecord]:
    return [
        _warning_record("sv2v", None, "other", "advisory", shown)
        for _, shown in _multiline_records(text, _PLAIN_WARNING_RE, project_text)
    ]


def _warning_summary(records: list[_WarningRecord]) -> WarningSummary:
    grouped: Counter[_GroupKey] = Counter(
        (
            item.tool,
            item.code,
            item.category,
            item.disposition,
            item.message_sha256,
            item.message,
            item.original_bytes,
            item.truncated,
            item.rationale,
        )
        for item in records
    )
    groups = [
        WarningGroup(
            tool=key[0],
            code=key[1],
            category=key[2],
            disposition=key[3],
            message_sha256=key[4],
            message=key[5],
            original_bytes=key[6],
            truncated=key[7],
            rationale=key[8],
            count=count,
        )
        for key, count in grouped.items()
    ]
    groups.sort(
        key=lambda item: (
            not item.removed,
            item.disposition == "informational",
            item.tool,
            item.code or "",
            item.category,
            item.message,
        )
    )
    return WarningSummary(
        total_warnings=len(records),
        unique_warnings=len(groups),
        by_tool=dict(sorted(Counter(item.tool for item in records).items())),
        by_category=dict(sorted(Counter(item.category for item in records).items())),
        by_disposition=dict(sorted(Counter(item.disposition for item in records).items())),
        representatives=tuple(groups[:_REPRESENTATIVE_LIMIT]),
        actionable_unique_warnings=sum(
            item.disposition in {"advisory", "structural"} for item in groups
        ),
    )


def _structural_conditions(sources: Mapping[str, str]) -> StructuralConditions:
    """Count loops (pre-mapping, final) and multi-driven nets (final).

    Both checks must carry the completion marker, otherwise the counts are
    not trusted. The loop count is the larger of the two so a loop that the
    final check ever reports counts toward ``expected_comb_loops``.
    """
    premap_check = sources.get("premap_check", "")
    final_check = sources.get("final_check", "")
    if (
        _YOSYS_CHECK_COMPLETE_RE.search(premap_check) is None
        or _YOSYS_CHECK_COMPLETE_RE.search(final_check) is None
    ):
        return StructuralConditions()
    premap_records = _yosys_records(premap_check)
    final_records = _yosys_records(final_check)
    return StructuralConditions(
        complete=True,
        comb_loops=max(
            sum(item.category == "combinational_loop" for item in premap_records),
            sum(item.category == "combinational_loop" for item in final_records),
        ),
        multi_driven=sum(item.category == "multi_driver" for item in final_records),
    )


def parse_synth_diagnostics(
    sources: Mapping[str, str],
    project_text: Callable[[str], str] = _as_printed,
    *,
    expected_comb_loops: int = 0,
    judged: bool = False,
) -> SynthDiagnostics:
    """Parse fresh stage text into bounded warnings and structural conditions.

    *project_text* renames the source files a warning message names before
    warnings are grouped; classification reads the message as printed.
    ``expected_comb_loops`` is the Project's declared loop count, which also
    covers earlier-pass loop warnings that optimization removed. In a run
    *judged* by Synth Waivers every loop and multi-driven warning is
    informational: the Synth Waiver verdict fails each unwaived finding.
    """
    structural = _structural_conditions(sources)
    return SynthDiagnostics(
        warnings=_warning_summary(
            _records(sources, structural, project_text, expected_comb_loops, judged)
        ),
        structural=structural,
    )
