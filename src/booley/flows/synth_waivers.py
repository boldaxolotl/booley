"""Synth Waiver files and the matcher of synth and FPGA structural findings (ADR 0106).

A waiver file mirrors one RTL file under the configured directory. FPGA loops
that name no RTL source are waived by net name, in one file per Target under
the reserved ``_targets/`` subfolder.
"""

from __future__ import annotations

import tomllib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from booley.config.coverage_waiver_inputs import is_sha256
from booley.config.synth_waiver_inputs import SynthWaiverConfig
from booley.core.boundary import BoundaryError, as_str, is_str_list, require_dict, require_list
from booley.core.waiver_files import SecureFileScan, SecurePathError, SecureTree

_SCHEMA = "booley.synth-waivers/v1"
_TARGET_FOLDER = "_targets/"
_KINDS = ("latch", "comb_loop", "multi_driven")
_MODULE_STRINGS = ("kind", "module", "reason", "justification", "source_lines_sha256")
_NET_STRINGS = ("kind", "net", "reason", "justification")

SynthFindingKind = Literal["latch", "comb_loop", "multi_driven"]


@dataclass(frozen=True)
class ModuleWaiver:
    """One waived finding of a module defined in the RTL file its waiver file mirrors."""

    waiver_file: str
    rtl_file: str
    kind: SynthFindingKind
    module: str
    signals: frozenset[str]
    target: str | None
    reason: str
    justification: str
    source_lines_sha256: str


@dataclass(frozen=True)
class TargetLoopWaiver:
    """One waived combinational loop that only a Target and a net name identify."""

    waiver_file: str
    target: str
    net: str
    reason: str
    justification: str


SynthWaiver = ModuleWaiver | TargetLoopWaiver


@dataclass(frozen=True)
class ModuleFinding:
    """One structural finding with RTL source; ``signals`` is empty for some loops."""

    kind: SynthFindingKind
    module: str
    signals: frozenset[str]
    source_lines_sha256: str


@dataclass(frozen=True)
class TargetLoopFinding:
    """One combinational loop of the run's Target that names no RTL source."""

    net: str


SynthFinding = ModuleFinding | TargetLoopFinding


@dataclass(frozen=True)
class StaleSynthWaiver:
    """One applicable entry that waives nothing, with a message naming it."""

    waiver: SynthWaiver
    message: str


@dataclass(frozen=True)
class SynthWaiverMatch:
    """What each entry waives, the findings left over, and the stale entries."""

    waived: Mapping[SynthWaiver, tuple[SynthFinding, ...]]
    unmatched: tuple[SynthFinding, ...]
    stale: tuple[StaleSynthWaiver, ...]


class SynthWaiverError(ValueError):
    """Every problem of one invalid set of waiver files, each starting with its path."""

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = tuple(problems)
        super().__init__("\n".join(self.problems))


def _same_identity(waiver: SynthWaiver, finding: SynthFinding) -> bool:
    """Whether *finding* is the one *waiver* names, leaving a signal entry's digest aside."""
    if isinstance(waiver, TargetLoopWaiver):
        return isinstance(finding, TargetLoopFinding) and finding.net == waiver.net
    return (
        isinstance(finding, ModuleFinding)
        and (finding.kind, finding.module, finding.signals)
        == (waiver.kind, waiver.module, waiver.signals)
        # A loop without signals is identified by its source lines.
        and (bool(waiver.signals) or finding.source_lines_sha256 == waiver.source_lines_sha256)
    )


def _same_source(waiver: SynthWaiver, finding: SynthFinding) -> bool:
    if isinstance(waiver, TargetLoopWaiver):
        return True
    assert isinstance(finding, ModuleFinding)
    return finding.source_lines_sha256 == waiver.source_lines_sha256


def _stale(waiver: SynthWaiver, directory: str, why: str) -> StaleSynthWaiver:
    if isinstance(waiver, TargetLoopWaiver):
        entry = f"comb_loop on net {waiver.net}, Target {waiver.target}"
    elif waiver.signals:
        names = ", ".join(sorted(waiver.signals))
        entry = f"{waiver.kind} in module {waiver.module}, signals {names}"
    else:
        entry = (
            f"{waiver.kind} in module {waiver.module}, source lines {waiver.source_lines_sha256}"
        )
    return StaleSynthWaiver(waiver, f"{directory}/{waiver.waiver_file}: {entry}: {why}")


def _applies(waiver: SynthWaiver, target: str, rtl_files: Collection[str]) -> bool:
    if isinstance(waiver, TargetLoopWaiver):
        return waiver.target == target
    return waiver.rtl_file in rtl_files and waiver.target in (None, target)


@dataclass(frozen=True)
class SynthWaivers:
    """The entries of every waiver file under the configured directory."""

    directory: str = ""
    waivers: tuple[SynthWaiver, ...] = ()

    def match(
        self, findings: Sequence[SynthFinding], *, target: str, rtl_files: Collection[str]
    ) -> SynthWaiverMatch:
        """Match the findings of one run of *target* that compiled *rtl_files*.

        *rtl_files* are RTL-repository-relative POSIX paths. An entry for
        another Target or an uncompiled RTL file is neither used nor stale.
        """
        waived: dict[SynthWaiver, tuple[SynthFinding, ...]] = {}
        stale: list[StaleSynthWaiver] = []
        for waiver in self.waivers:
            if not _applies(waiver, target, rtl_files):
                continue
            named = [item for item in findings if _same_identity(waiver, item)]
            current = tuple(item for item in named if _same_source(waiver, item))
            if current:
                waived[waiver] = current
            else:
                why = "source lines changed" if named else "finding absent"
                stale.append(_stale(waiver, self.directory, why))
        covered = {item for items in waived.values() for item in items}
        unmatched = tuple(item for item in findings if item not in covered)
        return SynthWaiverMatch(waived, unmatched, tuple(stale))


def _field_problems(
    record: Mapping[str, object], strings: Sequence[str], optional: Sequence[str]
) -> list[str]:
    required = [*strings, *(["signals"] if "module" in strings else [])]
    problems = [f"unknown field: {name}" for name in sorted(set(record) - {*required, *optional})]
    problems += [f"missing field: {name}" for name in required if name not in record]
    problems += [
        f"{name} must be a non-empty string"
        for name in (*strings, *optional)
        if name in record and not as_str(record[name])
    ]
    return problems


def _signal_problems(signals: object, kind: object) -> list[str]:
    if not is_str_list(signals) or not all(signals):
        return ["signals must be an array of non-empty strings"]
    if len(set(signals)) != len(signals):
        return ["signals repeat a name"]
    if not signals and kind != "comb_loop":
        return ["only a comb_loop may name no signal"]
    return []


def _module_entry(record: Mapping[str, object], waiver_file: str) -> ModuleWaiver | list[str]:
    problems = _field_problems(record, _MODULE_STRINGS, ("target",))
    if problems:
        return problems
    if record["kind"] not in _KINDS:
        problems.append(f"kind must be one of {', '.join(_KINDS)}")
    problems += _signal_problems(record["signals"], record["kind"])
    if not is_sha256(record["source_lines_sha256"]):
        problems.append("source_lines_sha256 must be sha256: and 64 lowercase hex digits")
    if problems:
        return problems
    return ModuleWaiver(
        waiver_file=waiver_file,
        rtl_file=waiver_file.removesuffix(".toml"),
        kind=cast(SynthFindingKind, record["kind"]),
        module=str(record["module"]),
        signals=frozenset(cast(list[str], record["signals"])),
        target=as_str(record.get("target")),
        reason=str(record["reason"]),
        justification=str(record["justification"]),
        source_lines_sha256=str(record["source_lines_sha256"]),
    )


def _net_entry(
    record: Mapping[str, object], waiver_file: str, target: str
) -> TargetLoopWaiver | list[str]:
    problems = _field_problems(record, _NET_STRINGS, ())
    if not problems and record["kind"] != "comb_loop":
        problems.append("kind must be comb_loop")
    if problems:
        return problems
    return TargetLoopWaiver(
        waiver_file=waiver_file,
        target=target,
        net=str(record["net"]),
        reason=str(record["reason"]),
        justification=str(record["justification"]),
    )


def _identity(waiver: SynthWaiver) -> tuple[object, ...]:
    """What two entries of one waiver file may not share."""
    if isinstance(waiver, TargetLoopWaiver):
        return (waiver.net,)
    digest = None if waiver.signals else waiver.source_lines_sha256
    return (waiver.kind, waiver.module, waiver.signals, waiver.target, digest)


def _entries(
    records: Sequence[object], waiver_file: str, target: str | None
) -> tuple[list[SynthWaiver], list[str]]:
    """The entries of one file; *target* is set for a per-Target file."""
    entries: list[SynthWaiver] = []
    problems: list[str] = []
    seen: set[tuple[object, ...]] = set()
    for number, item in enumerate(records, start=1):
        try:
            record = require_dict(item, field="waiver")
        except BoundaryError:
            problems.append(f"waiver {number}: must be a table")
            continue
        parsed = (
            _module_entry(record, waiver_file)
            if target is None
            else _net_entry(record, waiver_file, target)
        )
        if isinstance(parsed, list):
            problems += [f"waiver {number}: {problem}" for problem in parsed]
        elif _identity(parsed) in seen:
            problems.append(f"waiver {number}: repeats an earlier entry")
        else:
            seen.add(_identity(parsed))
            entries.append(parsed)
    return entries, problems


def _parse_file(raw: bytes, waiver_file: str) -> tuple[list[SynthWaiver], str | None, list[str]]:
    """The entries, declared Target, and problems of one waiver file."""
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        return [], None, [f"not valid TOML: {exc}"]
    per_target = waiver_file.startswith(_TARGET_FOLDER)
    allowed = {"schema", "waiver", *(["target"] if per_target else [])}
    problems = [f"unknown key: {name}" for name in sorted(set(document) - allowed)]
    if document.get("schema") != _SCHEMA:
        problems.append(f'schema must be "{_SCHEMA}"')
    target = as_str(document.get("target")) if per_target else None
    if per_target and not target:
        return [], None, [*problems, "target must be a non-empty string"]
    try:
        records = require_list(document.get("waiver", []), field="waiver")
    except BoundaryError:
        return [], target, [*problems, "waiver must be an array of tables"]
    entries, entry_problems = _entries(records, waiver_file, target)
    return entries, target, [*problems, *entry_problems]


def _parse_scan(scan: SecureFileScan, directory: str) -> SynthWaivers:
    """Parse every ``.toml`` file of *scan*; any problem rejects the whole set."""
    problems = [
        f"{directory}/{item.relative_path}: {item.entry_kind} is {item.kind}"
        for item in scan.problems
        if item.entry_kind == "directory" or item.relative_path.endswith(".toml")
    ]
    waivers: list[SynthWaiver] = []
    targets: dict[str, str] = {}
    for file in scan.files:
        if not file.relative_path.endswith(".toml"):
            continue
        path = f"{directory}/{file.relative_path}"
        entries, target, file_problems = _parse_file(file.raw, file.relative_path)
        if target is not None:
            first = targets.setdefault(target, path)
            if first != path:
                file_problems.append(f"Target {target} is already declared by {first}")
        problems += [f"{path}: {problem}" for problem in file_problems]
        waivers += entries
    if problems:
        raise SynthWaiverError(problems)
    return SynthWaivers(directory, tuple(waivers))


def load_synth_waivers(
    config: SynthWaiverConfig | None, *, rtl_repository: Path, project_data_repository: Path
) -> SynthWaivers:
    """Load every waiver file; no configuration or no directory means no waivers."""
    if config is None:
        return SynthWaivers()
    roots = {"rtl_repository": rtl_repository, "project_data_repository": project_data_repository}
    try:
        with SecureTree(roots[config.anchor]) as tree:
            try:
                scan = tree.scan_files(config.directory)
            except SecurePathError as error:
                if error.kind != "missing":
                    raise
                return SynthWaivers(config.directory)
    except SecurePathError as error:
        # "." is the anchor itself; every other path lies on the way to the directory.
        path = config.anchor if error.relative_path == "." else error.relative_path
        raise SynthWaiverError([f"{path}: {error.entry_kind} is {error.kind}"]) from error
    return _parse_scan(scan, config.directory)
