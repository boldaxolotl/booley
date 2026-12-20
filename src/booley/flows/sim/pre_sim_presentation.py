"""Pre-Sim Commands presentation: the card's Pre-Sim block and the sim.json Pre-Sim detail."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import cast

from booley.flows.sim.record_files import document_digest
from booley.runtime.endpoint_execution import EXIT_ERROR, EndpointOutcome

from .record.artifact_reference import report_artifact_reference
from .record.checkpoint import CHECKPOINT_MAX_BYTES
from .record.pre_sim_evidence import PreSimFiring

_Firings = Mapping[tuple[str, str, str, int], PreSimFiring]
_Keys = AbstractSet[tuple[str, str, str, int]]


def _append_missing_report_lines(result: EndpointOutcome, lines: list[str]) -> EndpointOutcome:
    present = Counter(result.report_text.splitlines())
    missing = []
    for line in lines:
        if present[line]:
            present[line] -= 1
        else:
            missing.append(line)
    if missing:
        result.report_text += "\n" + "\n".join(missing)
    return result


_PRE_SIM_ROLE_LABELS = {"candidate": "Candidate", "cycle_count_baseline": "Cycle Count baseline"}
_PRE_SIM_ROLE_HEADINGS = frozenset(f"{label}:" for label in _PRE_SIM_ROLE_LABELS.values())


def _is_pre_sim_card_line(line: str) -> bool:
    """Whether *line* belongs to the card's Pre-Sim block (firing line or role heading)."""
    return line.startswith("pre_run_commands ") or line in _PRE_SIM_ROLE_HEADINGS


def pre_sim_integrity_failure(
    result: EndpointOutcome, error: Exception, *, retain_hook_evidence: bool = False
) -> EndpointOutcome:
    result.exit_code = EXIT_ERROR
    if not retain_hook_evidence:
        references = [record.get("reference") for record in result.detail.get("pre_sim_runs", ())]
        result.detail = {
            key: value for key, value in result.detail.items() if not key.startswith("pre_sim_")
        }
        result.detail["pre_sim_unauthenticated_references"] = references
        result.report_text = "\n".join(
            line for line in result.report_text.splitlines() if not _is_pre_sim_card_line(line)
        )
    result.detail["record_integrity_error"] = str(error)
    line = f"Simulation Record integrity failure: {error}"
    if line not in result.report_text.splitlines():
        result.report_text += f"\n{line}"
    return result


def pre_sim_report_line(selector: str, evidence: Mapping[str, object]) -> str:
    """Render the same line for durable and coverage execution."""
    names = evidence["test_names"]
    assert isinstance(
        names, list | tuple
    )  # a fresh document holds a list, a stored record a tuple
    label = ",".join(names) if names else "default"
    rc = evidence.get("returncode")
    return (
        f"pre_run_commands ({evidence['command_count']} line(s)) for {selector}/{label}: "
        f"rc={rc if rc is not None else 'unavailable'} in {evidence['elapsed_s']:.1f}s"
    )


def pre_sim_lines(firings: _Firings, current_keys: _Keys) -> tuple[list[str], list[str]]:
    """Render each current firing once: ``(flat, card)``.

    *flat* keeps firing order (sim.json); *card* groups the same lines by role, with
    role headings only when several roles are current.
    """
    groups: dict[str, list[str]] = {}
    flat: list[str] = []
    for key, firing in firings.items():
        if key in current_keys:
            document = firing.document
            target = cast("Mapping[str, str]", document["target"])
            line = pre_sim_report_line(target["selector"], document)
            flat.append(line)
            groups.setdefault(str(document["role"]), []).append(line)
    card = [
        line
        for role, lines in groups.items()
        for line in ([_PRE_SIM_ROLE_LABELS[role] + ":"] if len(groups) > 1 else []) + lines
    ]
    return flat, card


def pre_sim_projection(
    firings: _Firings, current_keys: _Keys, invocation: Path | None
) -> tuple[dict[str, object], list[str]]:
    """The sim.json Pre-Sim detail and the matching card lines, from one pass."""
    lines, card = pre_sim_lines(firings, current_keys)
    manifest_refs = {}
    preview = []
    preview_full = False
    roles: dict[str, dict[str, object]] = {}
    for firing in firings.values():
        _register_pre_sim_role(
            roles, manifest_refs, firing, invocation, firing.key in current_keys
        )
        if not preview_full and len(preview) < 32:
            record = _pre_sim_preview_record(firing, invocation)
            if len(json.dumps([*preview, record]).encode("utf-8")) <= 16384:
                preview.append(record)
            else:
                preview_full = True
    detail = {
        "pre_sim_lines": lines,
        "pre_sim_runs": preview,
        "pre_sim_total": len(firings),
        "pre_sim_current": len(lines),
        "pre_sim_historical": len(firings) - len(lines),
        "pre_sim_preview_truncated": len(preview) != len(firings),
        "pre_sim_roles": roles,
    }
    return detail, card


def _register_pre_sim_role(roles, manifest_refs, firing, invocation, current) -> None:
    document = firing.document
    role = str(document["role"])
    role_detail = roles.setdefault(role, {"total": 0, "current": 0, "manifests": []})
    role_detail["total"] += 1
    role_detail["current"] += int(current)
    if firing.simulation_path not in manifest_refs:
        manifest_refs[firing.simulation_path] = report_artifact_reference(
            firing.simulation_path,
            report_invocation=invocation,
            external_origin_target=firing.target_root,
            kind="simulation_projection",
            owner=str(document["simulation_record_id"]),
            maximum=CHECKPOINT_MAX_BYTES,
        )
    manifest_ref = manifest_refs[firing.simulation_path]
    if manifest_ref not in role_detail["manifests"]:
        role_detail["manifests"].append(manifest_ref)
    role_detail["external_origin_requires_context"] = role_detail.get(
        "external_origin_requires_context", False
    ) or (manifest_ref is not None and manifest_ref["path_base"] == "external_origin_target")


def _pre_sim_preview_record(firing, invocation: Path | None) -> dict[str, object]:
    document = firing.document
    record = {
        key: value
        for key, value in document.items()
        if key not in {"stdout_tail", "stderr_tail", "detail", "target", "test_names"}
    }
    record.update(
        target=dict(document["target"]),
        test_count=len(document["test_names"]),
        test_names=list(document["test_names"][:8]),
        test_names_sha256=document_digest(list(document["test_names"])),
        terminal=firing.terminal,
        reference=report_artifact_reference(
            firing.path,
            report_invocation=invocation,
            external_origin_target=firing.target_root,
            kind="pre_sim_commands",
            owner=str(document["attempt_id"]),
            maximum=16 * 1024 * 1024,
        ),
    )
    return record


def published_pre_sim_outcome(
    result: EndpointOutcome, firings: _Firings, current_keys: _Keys, invocation: Path | None
) -> EndpointOutcome:
    """Project *firings* onto *result*'s detail and card, replacing any Pre-Sim card lines."""
    detail, card = pre_sim_projection(firings, current_keys, invocation)
    result.detail.update(detail)
    result.report_text = "\n".join(
        line for line in result.report_text.splitlines() if not _is_pre_sim_card_line(line)
    )
    return _append_missing_report_lines(result, card)
