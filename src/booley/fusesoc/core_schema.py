"""Validate ``.core`` documents against CAPI2 and Booley Target metadata.

Checks the structural CAPI2 schema, the Booley-owned ``flow_options`` metadata
(Doctor flows, coverage), and FuseSoC's own core parser, reporting each
rejection in Booley's words.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from fusesoc.capi2.coreparser import Core2Parser
from fusesoc.core import Core as FuseSocCore
from fusesoc.coremanager import CoreDB, DependencyError

from booley.core.boundary import is_str_list
from booley.fusesoc import core_discovery
from booley.targets.domain import FuseSocError

_RETIRED_DOCTOR_FLOW_NAMES = frozenset({"elab", "elaborate"})


# CAPI2 fields FuseSoC's schema requires to be YAML sequences (arrays). Booley's
# own reader (``read_core``) is more permissive than the FuseSoC pinned in
# the sandbox image, so a scalar — or a bare ``depend:`` that parses to ``None`` —
# where an array belongs passes Booley's cheap host-side audit and only explodes
# at ``--deep`` resolution with FuseSoC's ``... must be array`` verdict. These
# tables let the cheap pass reproduce that verdict host-side (no subprocess).
_CAPI2_FILESET_ARRAY_FIELDS = ("files", "depend", "tags")
# ``filesets_append`` MUST stay in this table: target_fileset_names() splats it
# (``[*td.get("filesets_append")]``), so a malformed scalar such as
# ``filesets_append: rtl`` that slipped past the audit would explode into
# per-character fileset names ["r", "t", "l"]. The golden schema test pins
# every key that reader consumes to an entry here.
_CAPI2_TARGET_ARRAY_FIELDS = (
    "filesets",
    "filesets_append",
    "depend",
    "parameters",
    "parameters_append",
    "flags",
)

# The ONLY per-file attribute keys FuseSoC's CAPI2 schema permits inside a
# ``{path: {attrs}}`` file entry. Verbatim from fusesoc 2.4.6's authoritative
# json_schema.py (the ``files`` ``$def`` — ``additionalProperties: false``), so
# any other key makes real fusesoc reject the whole core at schema validation.
# Booley's tolerant ``read_core`` swallows a stray key (e.g. ``vendored``)
# and greenlights a core that only explodes under ``--deep``; this set lets the
# cheap host-side pass reproduce fusesoc's ``additionalProperties`` verdict.
_CAPI2_FILE_ATTR_KEYS = frozenset(
    ("define", "is_include_file", "include_path", "file_type", "logical_name", "tags", "copyto")
)


def _check_file_attr_keys(fileset: Mapping[str, Any], fs_label: str, errors: list[str]) -> None:
    """Append an error for every non-CAPI2 per-file attribute key in a fileset.

    A file entry may be a bare path string (no attrs) or a single-key
    ``{path: {attrs}}`` map; only the map form can carry attributes. FuseSoC's
    schema pins those attribute keys with ``additionalProperties: false``
    (:data:`_CAPI2_FILE_ATTR_KEYS`), so a stray key such as ``vendored`` makes
    real fusesoc drop the entire core. Reproduce that host-side.
    """
    files = fileset.get("files")
    if not isinstance(files, list):
        return  # non-list ``files`` is already flagged by the array-field check
    for entry in files:
        if not isinstance(entry, Mapping) or len(entry) != 1:
            continue  # bare-string path, or a malformed entry other checks own
        ((path, attrs),) = entry.items()
        if not isinstance(attrs, Mapping):
            continue
        for key in attrs:
            if key not in _CAPI2_FILE_ATTR_KEYS:
                errors.append(f"{fs_label}.files[{path}].{key} is not a valid CAPI2 per-file key")


def _check_booley_target_metadata(
    target: Mapping[str, Any], target_label: str, errors: list[str]
) -> None:
    """Validate Booley's namespaced metadata inside one CAPI2 Target."""
    flow_options = target.get("flow_options")
    if not isinstance(flow_options, Mapping) or "booley" not in flow_options:
        return
    booley = flow_options["booley"]
    label = f"{target_label}.flow_options.booley"
    if not isinstance(booley, Mapping):
        errors.append(f"{label} must be a mapping")
        return
    for key in sorted(set(booley) - {"coverage", "doctor", "doctor_selftest"}):
        errors.append(f"{label}.{key} is not a supported Booley Target key")
    if "doctor" in booley:
        doctor = booley["doctor"]
        if not isinstance(doctor, list):
            errors.append(f"{label}.doctor must be an array")
        else:
            retired = [flow for flow in doctor if flow in _RETIRED_DOCTOR_FLOW_NAMES]
            if retired:
                errors.append(
                    f"{label}.doctor contains retired Flow value(s) {retired!r}; "
                    "Elaboration Check is now Simulation mode, so replace "
                    "doctor: [sim, elab] with doctor: [sim]"
                )
            invalid = [
                flow
                for flow in doctor
                if not isinstance(flow, str)
                or (
                    flow not in core_discovery.DOCTOR_FLOW_NAMES
                    and flow not in _RETIRED_DOCTOR_FLOW_NAMES
                )
            ]
            if invalid:
                allowed = ", ".join(sorted(core_discovery.DOCTOR_FLOW_NAMES))
                errors.append(
                    f"{label}.doctor contains invalid Flow values {invalid!r}; "
                    f"choose from {allowed}"
                )
            if len({str(flow) for flow in doctor}) != len(doctor):
                errors.append(f"{label}.doctor must not contain duplicates")
    if "doctor_selftest" in booley and not isinstance(booley["doctor_selftest"], bool):
        errors.append(f"{label}.doctor_selftest must be a boolean")
    if "coverage" in booley:
        _check_coverage_target_metadata(booley["coverage"], label, errors)


def _check_coverage_target_metadata(value: Any, label: str, errors: list[str]) -> None:
    """Validate the private Phase-3 coverage recipe on one Simulation Target."""
    coverage_label = f"{label}.coverage"
    if not isinstance(value, Mapping):
        errors.append(f"{coverage_label} must be a mapping")
        return
    for key in sorted(set(value) - {"custom_main_hooks", "reset_included"}):
        errors.append(f"{coverage_label}.{key} is not a supported coverage key")
    if "reset_included" in value and not isinstance(value["reset_included"], bool):
        errors.append(f"{coverage_label}.reset_included must be a boolean")
    if "custom_main_hooks" not in value:
        return
    hooks = value["custom_main_hooks"]
    if not isinstance(hooks, list):
        errors.append(f"{coverage_label}.custom_main_hooks must be an array")
        return
    if not is_str_list(hooks):
        errors.append(f"{coverage_label}.custom_main_hooks must contain only strings")
        return
    invalid = [hook for hook in hooks if hook not in {"start_hook", "write_hook"}]
    if invalid:
        errors.append(f"{coverage_label}.custom_main_hooks contains unknown hook(s) {invalid!r}")
    if len({str(hook) for hook in hooks}) != len(hooks):
        errors.append(f"{coverage_label}.custom_main_hooks must not contain duplicates")


def coverage_target_metadata_errors(value: Any, label: str) -> list[str]:
    """Return canonical schema errors for one coverage metadata value."""
    errors: list[str] = []
    _check_coverage_target_metadata(value, label, errors)
    return errors


def core_target_coverage_errors(core_file: Path | str, target_name: str) -> list[str]:
    """Return coverage-recipe schema errors for one authored Target.

    The raw ``.core`` value is validated before Target inspection freezes YAML
    arrays into tuples. Malformed parent Booley metadata remains part of the
    whole-core Doctor audit rather than this selected-Target boundary.
    """
    doc = core_discovery.read_core(core_file)
    booley = core_discovery.core_target_flow_option(doc, target_name, "booley")
    if not isinstance(booley, Mapping) or "coverage" not in booley:
        return []
    return coverage_target_metadata_errors(
        booley["coverage"], f"targets.{target_name}.flow_options.booley"
    )


def core_schema_errors(core_file: Path | str) -> list[str]:
    """Return the CAPI2 array-field schema violations in a single ``.core``.

    A host-side subset of FuseSoC's capi2 schema, focused on the ``must be array``
    class of error that Booley's tolerant ``read_core`` silently accepts but
    the pinned FuseSoC rejects at resolution (decision 6). Messages mirror
    FuseSoC's own phrasing (``filesets.<name>.depend must be array``) so the cheap
    pass fails with the same reason the deep resolve would. Empty list = clean.
    """
    path = Path(core_file)
    try:
        doc = core_discovery.read_core(path)
    except FuseSocError as exc:
        # An unreadable / non-mapping .core is itself a schema violation to report.
        return [str(exc)]

    errors: list[str] = []

    def _check_array_fields(container: Any, container_label: str, fields: tuple[str, ...]) -> None:
        for field_name in fields:
            # Absent field is fine; a present field that isn't a YAML list is not.
            # ``depend:`` with no value parses to ``None`` — FuseSoC still rejects it.
            if field_name in container and not isinstance(container[field_name], list):
                errors.append(f"{container_label}.{field_name} must be array")

    filesets = doc.get("filesets")
    if filesets is not None and not isinstance(filesets, Mapping):
        errors.append("filesets must be a mapping")
    elif isinstance(filesets, Mapping):
        for fs_name, fs in filesets.items():
            if not isinstance(fs, Mapping):
                errors.append(f"filesets.{fs_name} must be a mapping")
                continue
            _check_array_fields(fs, f"filesets.{fs_name}", _CAPI2_FILESET_ARRAY_FIELDS)
            _check_file_attr_keys(fs, f"filesets.{fs_name}", errors)

    targets = doc.get("targets")
    if targets is not None and not isinstance(targets, Mapping):
        errors.append("targets must be a mapping")
    elif isinstance(targets, Mapping):
        for tg_name, tg in targets.items():
            if not isinstance(tg, Mapping):
                errors.append(f"targets.{tg_name} must be a mapping")
                continue
            _check_array_fields(tg, f"targets.{tg_name}", _CAPI2_TARGET_ARRAY_FIELDS)
            _check_booley_target_metadata(tg, f"targets.{tg_name}", errors)

        selectable = core_discovery.core_target_names(doc)
        selftests = [
            name for name in selectable if core_discovery.core_target_is_doctor_selftest(doc, name)
        ]
        public = [name for name in selectable if name not in selftests]
        if selftests and public:
            errors.append(
                "Doctor self-test Targets "
                f"({', '.join(selftests)}) must live in a dedicated .core without "
                f"public Targets ({', '.join(public)})"
            )

    return errors


def portable_core_data(data: Any) -> Mapping[str, Any]:
    """Normalize Windows fileset separators before FuseSoC parses expressions."""
    if not isinstance(data, Mapping) or not isinstance(data.get("filesets"), Mapping):
        return data
    filesets = dict(data["filesets"])
    for name, fileset in filesets.items():
        if not isinstance(fileset, Mapping) or not isinstance(fileset.get("files"), list):
            continue
        entries: list[Any] = []
        for entry in fileset["files"]:
            if isinstance(entry, str):
                entries.append(entry.replace("\\", "/"))
            elif isinstance(entry, Mapping) and len(entry) == 1:
                path, attributes = next(iter(entry.items()))
                entries.append({str(path).replace("\\", "/"): attributes})
            else:
                entries.append(entry)
        filesets[name] = {**fileset, "files": entries}
    return {**data, "filesets": filesets}


class PortableCoreParser(Core2Parser):
    """FuseSoC's CAPI2 parser, kept portable across host path conventions.

    Shared by Target inspection and Doctor's FuseSoC verdict so both accept the
    same Windows-separator fileset paths. A ``Core2Parser`` subclass so FuseSoC's
    ``CoreManager`` accepts it; only ``read`` differs.
    """

    def read(self, core_file: str, validate_core: bool = True) -> Mapping[str, Any]:
        return portable_core_data(super().read(core_file, validate_core))


@dataclass(frozen=True)
class FuseSocCoreRejection:
    """FuseSoC's own reason for ignoring one ``.core`` file."""

    message: str  # FuseSoC's message, without its "Error validating data." prefix
    entry: str | None  # violation path cut to section + entry ("targets.u", "filesets")
    target: str | None  # Target named by the violation path, when it names one
    misplaced_booley: bool  # a ``booley:`` mapping sits directly under that Target
    misplaced_flows: frozenset[str] = frozenset()  # Flows its ``doctor:`` list names


@dataclass(frozen=True)
class FuseSocTargetRejection:
    """FuseSoC's reason for ignoring one Target's dependency or fileset resolution."""

    target: str
    message: str


@dataclass(frozen=True)
class FuseSocCoreValidation:
    """FuseSoC's whole-core and per-Target verdict for one ``.core`` file."""

    core_rejection: FuseSocCoreRejection | None = None
    target_rejections: tuple[FuseSocTargetRejection, ...] = ()


@functools.cache
def fusesoc_core_parser() -> PortableCoreParser:
    """FuseSoC's CAPI2 parser, built on first use (schema compilation is slow).

    Shared with Target inspection and built with FuseSoC's default settings, so
    Doctor's verdict and a Flow's resolution agree.
    """
    return PortableCoreParser()


def _fusesoc_rejection_message(raw: str) -> str:
    """Normalize a FuseSoC parse-error message for Booley diagnostics.

    FuseSoC prefixes schema errors with ``"\\nError validating data."``; the
    ``data`` root is an implementation detail of its JSON-schema validator.
    """
    message = raw.strip().removeprefix("Error validating ")
    return message.removeprefix("data.")


def _rejection_from(exc: BaseException) -> FuseSocCoreRejection:
    """Describe a FuseSoC parse failure, reading the schema violation if present."""
    message = _fusesoc_rejection_message(str(getattr(exc, "msg", None) or exc))
    violation = exc.__context__
    path = getattr(violation, "path", None)
    entry: str | None = None
    target: str | None = None
    misplaced_booley = False
    misplaced_flows: frozenset[str] = frozenset()
    if isinstance(path, list) and path[:1] == ["data"] and path[1:2]:
        section = path[1:3]  # ["targets", "u"] or ["filesets"]
        entry = ".".join(section)
        if path[1] == "targets" and len(path) >= 3:
            target = path[2]
            offenders = getattr(violation, "value", None)
            misplaced_booley = (
                len(path) == 3
                and getattr(violation, "rule", None) == "additionalProperties"
                and isinstance(offenders, Mapping)
                and "booley" in offenders
            )
            if misplaced_booley and isinstance(offenders, Mapping):
                misplaced_flows = _misplaced_doctor_flows(offenders["booley"])
    return FuseSocCoreRejection(message, entry, target, misplaced_booley, misplaced_flows)


def _misplaced_doctor_flows(booley: Any) -> frozenset[str]:
    """Flows named by a misplaced ``booley: {doctor: [...]}`` mapping."""
    doctor = booley.get("doctor") if isinstance(booley, Mapping) else None
    if not isinstance(doctor, list):
        return frozenset()
    return frozenset(flow for flow in doctor if isinstance(flow, str))


def _has_capi2_header(core_file: Path | str) -> bool:
    """Mirror ``CoreManager._detect_capi_version``: first token is ``CAPI=2:``."""
    try:
        with Path(core_file).open() as handle:
            tokens = handle.readline().split()
    except (OSError, UnicodeDecodeError):
        return False
    return tokens[:1] == ["CAPI=2:"]


def _load_fusesoc_core(
    core_file: Path | str,
) -> tuple[bool, Any | None, FuseSocCoreRejection | None]:
    """Load one CAPI2 ``.core`` through FuseSoC's parser, returning any whole-core rejection."""
    if not _has_capi2_header(core_file):
        return False, None, None
    try:
        core = FuseSocCore(parser=fusesoc_core_parser(), core_file=str(core_file))
    except (SyntaxError, ImportError, ValueError, yaml.YAMLError) as exc:
        return True, None, _rejection_from(exc)
    return True, core, None


def _target_dependency_flags(core: Any, target_name: str) -> dict[str, Any]:
    """Build FuseSoC's dependency-evaluation flags for one Target in *core*."""
    targets = core.get_data({}).targets
    if target_name == "default":
        base = dict(core.get_flags("default")) if "default" in targets else {}
        return {**base, "is_toplevel": False}
    base = dict(core.get_flags(target_name))
    flags: dict[str, Any] = {**base, "is_toplevel": True, "target": target_name}
    flow = core.get_flow(flags)
    if flow:
        flags["flow"] = flow
    flow_options = core.get_flow_options(flags)
    raw_tool = flow_options.get("tool") if isinstance(flow_options, Mapping) else None
    tool = raw_tool if isinstance(raw_tool, str) and raw_tool else base.get("tool")
    if isinstance(tool, str) and tool:
        flags["tool"] = tool
        flags[f"tool_{tool}"] = True
    return flags


_CONDITIONAL_FLAG_RE = re.compile(r"^\s*([A-Za-z0-9_-]+)\s*\?\s*\(")


def _default_resolvable_with_conditional_flags(core: Any, flags: Mapping[str, Any]) -> bool:
    """Return whether a ``default`` target resolves once conditional fileset flags are enabled."""
    raw = getattr(getattr(core, "handle", None), "_raw", None)
    raw_filesets: Mapping[str, Any] = raw.filesets if raw is not None else {}
    extra = {
        match.group(1): True for key in raw_filesets if (match := _CONDITIONAL_FLAG_RE.match(key))
    }
    if not extra:
        return False
    try:
        core.get_depends({**flags, **extra})
    except (SyntaxError, ValueError):
        return False
    return True


def _target_rejections(core: Any) -> tuple[FuseSocTargetRejection, ...]:
    """Return FuseSoC dependency/fileset rejections across every Target in *core*."""
    rejections: list[FuseSocTargetRejection] = []
    for target_name in sorted(core.get_data({}).targets):
        flags = _target_dependency_flags(core, target_name)
        try:
            core.get_depends(flags)
        except (SyntaxError, ValueError) as exc:
            if target_name == "default" and _default_resolvable_with_conditional_flags(
                core, flags
            ):
                continue
            message = _fusesoc_rejection_message(str(getattr(exc, "msg", None) or exc))
            rejections.append(FuseSocTargetRejection(target=target_name, message=message))
    return tuple(rejections)


def _dependency_graph_resolvable(
    top_core: Any, flags: Mapping[str, Any], project_cores: Mapping[Path, Any]
) -> bool:
    """Return whether FuseSoC's CoreDB solves *top_core*'s transitive dependency graph."""
    db = CoreDB()
    db.add(top_core, None)
    dep_flags = {**flags, "is_toplevel": False}
    for core in project_cores.values():
        if core is top_core or core.name == top_core.name:
            continue
        try:
            core.get_depends(dep_flags)
        except (SyntaxError, ValueError):
            continue
        db.add(core, None)
    try:
        db.solve(top_core.name, dict(flags))
    except (DependencyError, SyntaxError, ValueError, RuntimeError):
        return False
    return True


def validate_fusesoc_core(core_file: Path | str) -> FuseSocCoreValidation:
    """Return FuseSoC's whole-core and per-Target verdict for one ``.core`` file."""
    capi2, core, rejection = _load_fusesoc_core(core_file)
    if not capi2 or core is None:
        return FuseSocCoreValidation(core_rejection=rejection)
    return FuseSocCoreValidation(target_rejections=_target_rejections(core))


def first_resolvable_fusesoc_target(
    project_root: Path, candidates: Iterable[tuple[Path, str, str]]
) -> str:
    """Return the selector of the first candidate Target FuseSoC accepts and resolves."""
    loaded: dict[Path, Any | None] = {}
    all_loaded = False

    def _core_for(path: Path) -> Any | None:
        resolved = path.resolve()
        if resolved not in loaded:
            capi2, core, _ = _load_fusesoc_core(resolved)
            loaded[resolved] = core if capi2 else None
        return loaded[resolved]

    for core_file, target_name, selector in candidates:
        core = _core_for(core_file)
        if core is None:
            continue
        try:
            flags = _target_dependency_flags(core, target_name)
            deps = core.get_depends(flags)
        except (RuntimeError, SyntaxError, ValueError):
            continue
        if not deps:
            return selector
        if not all_loaded:
            for discovered in core_discovery.discover_cores(project_root):
                _core_for(discovered)
            all_loaded = True
        project_cores = {path: item for path, item in loaded.items() if item is not None}
        if _dependency_graph_resolvable(core, flags, project_cores):
            return selector
    return ""


def fusesoc_core_rejection(core_file: Path | str) -> FuseSocCoreRejection | None:
    """Return FuseSoC's CAPI2 verdict for one core, or ``None`` when it accepts it.

    Builds ``fusesoc.core.Core`` exactly as ``CoreManager.find_cores`` does and
    treats the failures it ignores a file for (``SyntaxError``, ``ImportError``,
    ``ValueError``) as a rejection, so Doctor and Target inspection report the
    reason FuseSoC itself would give instead of re-deriving the schema. FuseSoC's
    loader lets some YAML errors escape as ``yaml.YAMLError``; those count too.
    The caller has already read the file, so no ``OSError`` is expected. A file
    whose first line is not ``CAPI=2:`` is one ``find_cores`` skips silently (CAPI1
    or not a FuseSoC core), so it has no rejection to report.
    """
    _, _, rejection = _load_fusesoc_core(core_file)
    return rejection
