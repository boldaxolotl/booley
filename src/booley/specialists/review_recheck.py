"""Re-check the open findings of an earlier Reviewer evidence file (issue #4522).

Pure functions, no model call: read and validate the evidence file, sample the current
in-scope files for recheck provenance, build the prompt, and judge the model's verdicts.
``reviewer.py`` runs the call and writes the new evidence file.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from booley.core.boundary import as_dict, is_str_list
from booley.core.file_hash import file_sha256
from booley.evidence.review_receipt import REVIEW_DETAIL_VERSION
from booley.evidence.review_vocabulary import (
    OPEN_STATUSES,
    STATUS_CANT_TELL,
    STATUS_FIXED,
    STATUS_STILL_OPEN,
    STATUS_WAIVED,
)

REASON_UNKNOWN_FINDING = "unknown_finding"
REASON_DUPLICATE_VERDICT = "duplicate_verdict"
REASON_INVALID_VERDICT = "invalid_verdict"
REASON_FIXED_WITHOUT_EVIDENCE = "fixed_without_evidence"
REASON_OMITTED_FINDING = "omitted_finding"
REASON_UNSOLICITED_WAIVER = "unsolicited_waiver"
REASON_INVALID_REGRADE = "invalid_regrade"
REASON_REGRADE_NOT_STILL_OPEN = "regrade_not_still_open"
REGRADE_ACTOR_REVIEWER = "reviewer"

# How the report names each status a re-check writes.
STATUS_LABELS = {
    STATUS_FIXED: "fixed",
    STATUS_STILL_OPEN: "still open",
    STATUS_CANT_TELL: "can't tell",
    STATUS_WAIVED: "waived",
}


class RecheckInputError(ValueError):
    """A Reviewer evidence file a re-check refuses; the message names the reason."""


@dataclass(frozen=True)
class RecheckInput:
    """A validated Reviewer evidence file."""

    path: Path
    contract: dict[str, Any]
    category: str
    focus: str
    scope: tuple[str, ...]
    findings: list[dict[str, Any]]

    @property
    def open_findings(self) -> list[dict[str, Any]]:
        """The records a re-check sends to the model."""
        return [row for row in self.findings if row["status"] in OPEN_STATUSES]


@dataclass(frozen=True)
class Regrade:
    """A Reviewer severity re-grade on a ``still_open`` finding."""

    severity: str
    reason: str


@dataclass(frozen=True)
class Verdict:
    """The judged state of one open finding."""

    status: str
    evidence: dict[str, Any] | None = None
    ruling: str = ""
    regrade: Regrade | None = None


def _obj(value: Any) -> dict[str, Any]:
    """*value* when it is a JSON object, else an empty one."""
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def _read_detail(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise RecheckInputError(f"Reviewer evidence file not found: {path}")
    try:
        data: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RecheckInputError(f"Reviewer evidence file {path} is not JSON: {exc}") from exc
    detail = as_dict(_obj(data).get("detail"))
    if detail is None:
        raise RecheckInputError(f"{path} is not a Reviewer evidence file")
    version = detail.get("review_detail_version")
    contract_version = _obj(detail.get("contract")).get("version")
    for name, found in (("detail", version), ("contract", contract_version)):
        if found != REVIEW_DETAIL_VERSION:
            raise RecheckInputError(
                f"Reviewer evidence file {path} has {name} version {found}; this Booley reads "
                f"version {REVIEW_DETAIL_VERSION}. Run a new full review."
            )
    return detail


def _valid_regrade_record(entry: Mapping[str, Any], severities: Collection[str]) -> bool:
    if "regrade" not in entry:
        return True
    raw = entry["regrade"]
    if not isinstance(raw, dict):
        return False
    orig, sev, reason, actor = (
        raw.get("original_severity"),
        raw.get("severity"),
        raw.get("reason"),
        raw.get("actor"),
    )
    return (
        isinstance(orig, str)
        and orig.upper() in severities
        and isinstance(sev, str)
        and sev.upper() in severities
        and sev.upper() == entry["severity"].upper()
        and isinstance(reason, str)
        and bool(reason.strip())
        and actor == REGRADE_ACTOR_REVIEWER
    )


def _finding_rows(path: Path, detail: dict[str, Any], severities: Collection[str]) -> list[Any]:
    rows: Any = detail.get("issue_list")
    if not isinstance(rows, list):
        raise RecheckInputError(f"Reviewer evidence file {path} has no findings list")
    for number, row in enumerate(rows, 1):
        entry = _obj(row)
        if not (
            isinstance(entry.get("finding_id"), str)
            and isinstance(entry.get("status"), str)
            and isinstance(entry.get("severity"), str)
            and entry["severity"].upper() in severities
            and isinstance(entry.get("file"), str)
            and isinstance(entry.get("line"), int)
            and isinstance(entry.get("summary"), str)
            and _valid_regrade_record(entry, severities)
        ):
            raise RecheckInputError(f"Reviewer evidence file {path} finding {number} is malformed")
    return rows


def load_recheck_input(
    path: Path,
    *,
    rtl_focuses: Collection[str],
    tb_focuses: Collection[str],
    severities: Collection[str],
) -> RecheckInput:
    """Validate the evidence file at *path*; raise ``RecheckInputError`` naming the reason."""
    detail = _read_detail(path)
    findings = _finding_rows(path, detail, severities)
    contract = _obj(detail["contract"])
    category, focus, scope = contract.get("category"), contract.get("focus"), contract.get("scope")
    valid_focuses = {"rtl": rtl_focuses, "tb": tb_focuses}.get(str(category), ())
    if not (focus in valid_focuses and is_str_list(scope) and scope):
        raise RecheckInputError(f"Reviewer evidence file {path} has no usable review contract")
    recheck = RecheckInput(path, contract, str(category), str(focus), tuple(scope), findings)
    # A file whose last open finding was waived is still re-checked: it lists its waivers again.
    if not recheck.open_findings and not any(row["status"] == STATUS_WAIVED for row in findings):
        raise RecheckInputError(
            f"Reviewer evidence file {path} has no open findings; nothing to re-check."
        )
    return recheck


def validate_waivers(recheck: RecheckInput, waivers: Sequence[Sequence[str]]) -> dict[str, str]:
    """The waiver proposals as ``{finding ID: reason}``; refuse one that cannot be judged."""
    open_ids = {row["finding_id"] for row in recheck.open_findings}
    proposals: dict[str, str] = {}
    for finding_id, reason in waivers:
        if finding_id not in open_ids:
            problem = "not an open finding of the evidence file"
        elif finding_id in proposals:
            problem = "proposed more than once"
        elif not reason.strip():
            problem = "the reason is blank"
        else:
            proposals[finding_id] = reason.strip()
            continue
        raise RecheckInputError(f"--waive {finding_id}: {problem}")
    return proposals


def _resolve_scope_path(root: Path, name: str) -> Path:
    candidate = Path(name)
    target = (root / candidate).resolve()
    if candidate.is_absolute() or not target.is_relative_to(root):
        raise RecheckInputError(f"Reviewer recheck scope path {name!r} escapes {root}")
    return target


def existing_scope(recheck: RecheckInput, work_dir: Path) -> tuple[list[str], list[str]]:
    """Split the review's scope into files still in *work_dir* and files removed since."""
    root = work_dir.resolve()
    present: list[str] = []
    removed: list[str] = []
    for name in recheck.scope:
        target = _resolve_scope_path(root, name)
        (present if target.is_file() else removed).append(name)
    return present, removed


def _normalize_scope_path(raw: str) -> str:
    return raw.replace("\\", "/").removeprefix("./")


def sample_recheck_sources(
    recheck: RecheckInput, work_dir: Path, *, head_sha: str | None
) -> dict[str, Any]:
    """Sample current in-scope files for a recheck's ``recheck_sample`` provenance block.

    Returns a JSON-ready mapping recorded alongside the preserved ``contract`` and
    ``recheck_of`` fields:

    - ``scope_hashes``: sorted ``{normalized_path: sha256_hex}`` for every scope file
      present in *work_dir*.
    - ``removed_scope``: sorted normalized paths from ``recheck.scope`` absent from
      *work_dir* (empty list when all scope files still exist).
    - ``head_sha``: full Git ``HEAD`` commit SHA of the source checkout, or ``None``
      when unavailable.
    """
    root = work_dir.resolve()
    present, removed = existing_scope(recheck, root)
    scope_hashes: dict[str, str] = {}
    for normalized, raw in sorted(
        ((_normalize_scope_path(name), name) for name in present), key=lambda item: item[0]
    ):
        scope_hashes[normalized] = file_sha256(_resolve_scope_path(root, raw))
    removed_scope = sorted({_normalize_scope_path(name) for name in removed} - scope_hashes.keys())
    normalized_head = (head_sha or "").strip() or None
    return {
        "scope_hashes": scope_hashes,
        "removed_scope": removed_scope,
        "head_sha": normalized_head,
    }


_WAIVER_RULES = (
    "- waived: only for a finding that lists a waiver proposal, and only when its reason "
    "justifies leaving the code as it is. A reason that does not hold is refused: judge the "
    "finding as fixed, still_open or cant_tell instead. Every finding with a waiver proposal "
    'gets a "waiver_ruling": one sentence on why the waiver is accepted or refused.\n'
)


def recheck_system_prompt(category: str, focus: str, *, waivers: bool) -> str:
    """The system prompt: judge each listed finding, never report a new one."""
    label = "RTL" if category == "rtl" else "testbench"
    return (
        f"You are a {label} code reviewer re-checking the {focus} findings of an earlier "
        "review against the current sources.\n\n"
        "Your only job is to judge each finding listed in the request: has the current code "
        "fixed it? Read the cited code. Never report a new finding, and never judge code the "
        "listed findings do not cite. You can only read files; you cannot run anything.\n\n"
        "Verdicts:\n"
        "- fixed: the cited problem is gone. Cite the current code that shows it: the file, "
        "a line number in that file and one sentence on why that line settles it. A fixed "
        "verdict without that evidence counts as still_open.\n"
        "- still_open: the problem is still there, or the fix is incomplete. When your "
        "independent inspection of the current sources justifies changing severity, you may "
        "also re-grade the finding up or down to CRITICAL, MAJOR, or MINOR with a required "
        "non-empty reason; blocking against resolve / --fail-on uses the new severity while "
        "the finding stays open and the re-grade is listed in the report. A waiver proposal "
        "or source comment never decides severity.\n"
        "- cant_tell: the sources do not let you decide.\n" + (_WAIVER_RULES if waivers else "")
    )


def _finding_block(row: dict[str, Any], proposals: Mapping[str, str]) -> str:
    lines = [
        f"### {row['finding_id']}",
        f"- severity: {row['severity']}",
        f"- location: {row.get('file', '')}:{row.get('line', 0)}",
        f"- summary: {row.get('summary', '')}",
    ]
    if isinstance(row.get("regrade"), Mapping) and row["regrade"].get("original_severity"):
        lines.append(f"- original_severity: {row['regrade']['original_severity']}")
    if row.get("ticket_clause"):
        lines.append(f"- ticket_clause: {row['ticket_clause']}")
    if row.get("fix_suggestion"):
        lines.append(f"- fix_suggestion: {row['fix_suggestion']}")
    if row["finding_id"] in proposals:
        lines.append(f"- waiver proposal: {proposals[row['finding_id']]}")
    return "\n".join(lines)


def recheck_prompt(
    recheck: RecheckInput, spec_section: str, work_dir: Path, proposals: Mapping[str, str]
) -> str:
    """The user prompt: scope, specification, the open findings and the output schema."""
    present, removed = existing_scope(recheck, work_dir)
    sections = ["Re-check the findings below against the current sources.\n", "Files in scope:"]
    sections.extend(f"  - {name}" for name in present)
    if removed:
        sections.append(
            f"\nFiles removed since the review: {', '.join(removed)}. "
            "Judge their findings from the files that exist now."
        )
    if spec_section:
        sections.extend(["", spec_section])
    sections.extend(["", "## Findings to re-check", ""])
    waivers = proposals
    sections.extend(f"{_finding_block(row, waivers)}\n" for row in recheck.open_findings)
    verdicts = '"fixed" | "still_open" | "cant_tell"'
    extra = ""
    if waivers:
        verdicts += ' | "waived"'
        extra = ' Add "waiver_ruling": "<one sentence>" to every finding with a waiver proposal.'
    sections.append(
        "Emit one JSON object with a ``verdicts`` array holding one entry per finding above: "
        f'{{"verdicts": [{{"finding_id": "<id>", "verdict": {verdicts}, '
        '"evidence": {"file": "<path>", "line": <positive integer>, "reason": "<one sentence>"}}]}. '
        "``evidence`` is required for ``fixed`` and omitted otherwise. On ``still_open`` only, "
        'you may add "regrade": {"severity": "CRITICAL" | "MAJOR" | "MINOR", '
        '"reason": "<one sentence>"} to change the severity (both ``severity`` and a non-empty '
        "``reason`` are required); omit ``regrade`` when keeping the current severity and on "
        "``fixed``, ``waived``, or ``cant_tell``."
        + extra
        + " Prose outside the JSON does not count."
    )
    return "\n".join(sections)


def _citation(entry: dict[str, Any], work_dir: Path) -> dict[str, Any] | None:
    """The entry's evidence when it cites an existing line of a file inside *work_dir*."""
    evidence = _obj(entry.get("evidence"))
    cited, line, reason = evidence.get("file"), evidence.get("line"), evidence.get("reason")
    if not (
        isinstance(cited, str)
        and cited.strip()
        and isinstance(line, int)
        and not isinstance(line, bool)
        and line >= 1
        and isinstance(reason, str)
        and reason.strip()
    ):
        return None
    root = work_dir.resolve()
    try:
        target = (root / cited).resolve()
        if not (target.is_relative_to(root) and target.is_file()):
            return None
        last_line = len(target.read_text(encoding="utf-8", errors="replace").splitlines())
    except (OSError, ValueError):
        return None
    if line > last_line:
        return None
    return {"file": cited.strip(), "line": line, "reason": reason.strip()}


def _row(ordinal: int, finding_id: str, reason: str, raw: Any) -> dict[str, Any]:
    return {"ordinal": ordinal, "finding_id": finding_id, "reason": reason, "raw": raw}


def _ruling(entry: dict[str, Any]) -> str:
    ruling = entry.get("waiver_ruling")
    return ruling.strip() if isinstance(ruling, str) else ""


def _parse_regrade(
    entry: dict[str, Any], current_severity: str, severities: Collection[str]
) -> tuple[Regrade | None, str | None]:
    if "regrade" not in entry or entry["regrade"] is None:
        return None, None
    if entry["verdict"] != STATUS_STILL_OPEN:
        return None, REASON_REGRADE_NOT_STILL_OPEN
    raw = entry["regrade"]
    if not isinstance(raw, dict):
        return None, REASON_INVALID_REGRADE
    sev, reason = raw.get("severity"), raw.get("reason")
    if not (
        isinstance(sev, str)
        and sev.upper() in severities
        and sev.upper() != current_severity.upper()
        and isinstance(reason, str)
        and reason.strip()
    ):
        return None, REASON_INVALID_REGRADE
    return Regrade(sev.upper(), reason.strip()), None


def _judge_entry(
    ordinal: int,
    raw: Any,
    open_by_id: Mapping[str, dict[str, Any]],
    verdicts: dict[str, Verdict],
    work_dir: Path,
    proposals: Mapping[str, str],
    severities: Collection[str],
) -> dict[str, Any] | None:
    entry = _obj(raw)
    finding_id = entry.get("finding_id")
    if not isinstance(finding_id, str) or finding_id not in open_by_id:
        return _row(ordinal, str(finding_id), REASON_UNKNOWN_FINDING, raw)
    if finding_id in verdicts:
        return _row(ordinal, finding_id, REASON_DUPLICATE_VERDICT, raw)
    if not isinstance(entry.get("verdict"), str) or entry["verdict"] not in STATUS_LABELS:
        return _row(ordinal, finding_id, REASON_INVALID_VERDICT, raw)
    reason: str | None = None
    if entry["verdict"] == STATUS_WAIVED and finding_id not in proposals:
        verdicts[finding_id] = Verdict(STATUS_STILL_OPEN)
        reason = REASON_UNSOLICITED_WAIVER
    else:
        regrade, rejection = _parse_regrade(entry, open_by_id[finding_id]["severity"], severities)
        if rejection is not None:
            verdicts[finding_id] = Verdict(STATUS_STILL_OPEN, ruling=_ruling(entry))
            reason = rejection
        elif entry["verdict"] != STATUS_FIXED:
            verdicts[finding_id] = Verdict(
                entry["verdict"], ruling=_ruling(entry), regrade=regrade
            )
        elif citation := _citation(entry, work_dir):
            verdicts[finding_id] = Verdict(STATUS_FIXED, citation, _ruling(entry))
        else:
            verdicts[finding_id] = Verdict(STATUS_STILL_OPEN, ruling=_ruling(entry))
            reason = REASON_FIXED_WITHOUT_EVIDENCE
    return _row(ordinal, finding_id, reason, raw) if reason is not None else None


def judge_verdicts(
    entries: list[Any],
    open_findings: list[dict[str, Any]],
    work_dir: Path,
    proposals: Mapping[str, str],
    *,
    severities: Collection[str],
) -> tuple[dict[str, Verdict], list[dict[str, Any]]]:
    """One verdict per open finding, and the audit rows of every entry dropped or demoted.

    A ``waived`` verdict stands only for a finding with a waiver proposal; for any other it is
    ``still_open``. A malformed re-grade keeps the finding's severity and leaves it ``still_open``.
    """
    open_by_id = {row["finding_id"]: row for row in open_findings}
    verdicts: dict[str, Verdict] = {}
    audit: list[dict[str, Any]] = []
    for ordinal, raw in enumerate(entries, 1):
        rejected = _judge_entry(
            ordinal, raw, open_by_id, verdicts, work_dir, proposals, severities
        )
        if rejected is not None:
            audit.append(rejected)
    for finding_id in sorted(open_by_id.keys() - verdicts.keys()):
        audit.append(_row(0, finding_id, REASON_OMITTED_FINDING, None))
        verdicts[finding_id] = Verdict(STATUS_CANT_TELL)
    return verdicts, audit


def rechecked_records(
    recheck: RecheckInput, verdicts: dict[str, Verdict], proposals: Mapping[str, str]
) -> list[dict[str, Any]]:
    """Every input record in input order; an open one takes its verdict, the rest are unchanged.

    An accepted waiver carries the user's reason and the Reviewer's ruling; a valid re-grade
    updates ``severity`` and records ``original_severity``, ``severity``, ``reason``, and ``actor``.
    """
    reasons = proposals
    records: list[dict[str, Any]] = []
    for row in recheck.findings:
        record = dict(row)
        prior_regrade = row.get("regrade")
        if isinstance(prior_regrade, Mapping):
            record["regrade"] = dict(prior_regrade)
        verdict = verdicts.get(row["finding_id"])
        if verdict is not None and row["status"] in OPEN_STATUSES:
            record["status"] = verdict.status
            if verdict.evidence is not None:
                record["recheck_evidence"] = verdict.evidence
            if verdict.regrade is not None:
                original = (
                    str(prior_regrade["original_severity"]).upper()
                    if isinstance(prior_regrade, Mapping)
                    and prior_regrade.get("original_severity")
                    else str(row["severity"]).upper()
                )
                record["severity"] = verdict.regrade.severity
                record["regrade"] = {
                    "original_severity": original,
                    "severity": verdict.regrade.severity,
                    "reason": verdict.regrade.reason,
                    "actor": REGRADE_ACTOR_REVIEWER,
                }
            if verdict.status == STATUS_WAIVED:
                record["justification"] = reasons[row["finding_id"]]
                if verdict.ruling:
                    record["waiver_ruling"] = verdict.ruling
        records.append(record)
    return records


def refused_waivers(
    proposals: Mapping[str, str], verdicts: Mapping[str, Verdict]
) -> list[dict[str, str]]:
    """The proposals whose finding did not end ``waived``, with the Reviewer's ruling if any."""
    return [
        {"finding_id": finding_id, "justification": reason, "ruling": verdicts[finding_id].ruling}
        for finding_id, reason in proposals.items()
        if verdicts[finding_id].status != STATUS_WAIVED
    ]
