"""Validate ``.core`` documents against CAPI2 and Booley Target metadata.

Checks the structural CAPI2 schema, the Booley-owned ``flow_options`` metadata
(Doctor flows, coverage), and FuseSoC's own core parser, reporting each
rejection in Booley's words.
"""

from __future__ import annotations

import functools
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from fusesoc.capi2 import exprs
from fusesoc.capi2.coreparser import Core2Parser
from fusesoc.capi2.schema.fileset import FileAttributes
from fusesoc.core import Core as FuseSocCore
from fusesoc.coremanager import DependencyError
from fusesoc.librarymanager import Library, LibraryManager

from booley.core.boundary import is_str_list
from booley.fusesoc import core_discovery
from booley.fusesoc.launcher import IgnoringCoreManager
from booley.targets.domain import FuseSocError

_RETIRED_DOCTOR_FLOW_NAMES = frozenset({"elab", "elaborate"})
_CLASSIFICATION_FILE_ATTR_KEYS = ("tags", "file_type", "is_include_file")


@dataclass(frozen=True)
class _CoreManagerConfig:
    cache_root: str = ""
    library_root: str = ""
    resolve_env_vars_early: bool = False
    allow_additional_properties: bool = False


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


def booley_metadata_errors(core_doc: Mapping[str, Any]) -> list[str]:
    """Return Booley-owned Target metadata and Doctor self-test layout errors."""
    errors: list[str] = []
    targets = core_doc.get("targets")
    if not isinstance(targets, Mapping):
        return errors
    for tg_name, tg in targets.items():
        if isinstance(tg, Mapping):
            _check_booley_target_metadata(tg, f"targets.{tg_name}", errors)
    selectable = core_discovery.core_target_names(core_doc)
    selftests = [
        name
        for name in selectable
        if core_discovery.core_target_is_doctor_selftest(core_doc, name)
    ]
    public = [name for name in selectable if name not in selftests]
    if selftests and public:
        errors.append(
            "Doctor self-test Targets "
            f"({', '.join(selftests)}) must live in a dedicated .core without "
            f"public Targets ({', '.join(public)})"
        )
    return errors


def core_schema_errors(core_file: Path | str) -> list[str]:
    """Return CAPI2 schema violations (via FuseSoC's parser) and Booley metadata errors."""
    path = Path(core_file)
    try:
        doc = core_discovery.read_core(path)
    except FuseSocError as exc:
        # An unreadable / non-mapping .core is itself a schema violation to report.
        return [str(exc)]
    errors: list[str] = []
    rejection = fusesoc_core_rejection(path)
    if rejection is not None:
        errors.append(rejection.message)
    errors.extend(booley_metadata_errors(doc))
    return errors


def portable_core_data(data: Any) -> Mapping[str, Any]:
    """Normalize Windows fileset separators before FuseSoC parses expressions."""
    if not isinstance(data, Mapping) or not isinstance(data.get("filesets"), Mapping):
        return data
    filesets = dict(data["filesets"])
    for name, fileset in filesets.items():
        if not isinstance(fileset, Mapping):
            continue
        updated = dict(fileset)
        changed = False
        for key in ("files", "files_append"):
            raw = fileset.get(key)
            if not isinstance(raw, list):
                continue
            updated[key] = [
                entry.replace("\\", "/")
                if isinstance(entry, str)
                else (
                    {pair[0].replace("\\", "/"): pair[1]}
                    if isinstance(entry, Mapping)
                    and len(entry) == 1
                    and (pair := next(iter(entry.items())))
                    and isinstance(pair[0], str)
                    else entry
                )
                for entry in raw
            ]
            changed = True
        if changed:
            filesets[name] = updated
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


def _unknown_per_file_key_message(path: list[Any], violation: Any) -> str | None:
    """Enrich FuseSoC's ``oneOf`` error when a per-file entry has an unknown key."""
    if len(path) != 5 or path[1] != "filesets" or path[3] != "files":
        return None
    val = getattr(violation, "value", None)
    if (
        getattr(violation, "rule", None) != "oneOf"
        or not isinstance(val, Mapping)
        or len(val) != 1
    ):
        return None
    ((file_path, attrs),) = val.items()
    if isinstance(attrs, Mapping):
        for key in attrs:
            if key not in FileAttributes.model_fields:
                return f"filesets.{path[2]}.files[{file_path}].{key} is not a valid CAPI2 per-file key"
    return None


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
        enriched = _unknown_per_file_key_message(path, violation)
        if enriched is not None:
            message = enriched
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


def _project_classification_fileset(fileset: Any) -> Any:
    if not isinstance(fileset, Mapping):
        return fileset
    out: dict[str, Any] = {k: fileset[k] for k in ("tags", "file_type") if k in fileset}
    for key in ("files", "files_append"):
        if key not in fileset:
            continue
        raw = fileset[key]
        if not isinstance(raw, list):
            out[key] = raw
        elif raw:
            out[key] = [
                {p: {k: a[k] for k in _CLASSIFICATION_FILE_ATTR_KEYS if k in a}}
                if isinstance(e, Mapping)
                and len(e) == 1
                and isinstance((pair := next(iter(e.items())))[1], Mapping)
                and isinstance((p := pair[0]), str)
                and (a := pair[1]) is not None
                else e
                for e in raw
            ]
    return out


def validate_capi2_classification(core_doc: Mapping[str, Any]) -> None:
    """Validate classification-relevant CAPI2 fields via FuseSoC's ``Core2Parser``."""
    projected: dict[str, Any] = {"name": "::_:0"}
    if "filesets" in core_doc:
        raw_fs = core_doc["filesets"]
        projected["filesets"] = (
            {k: _project_classification_fileset(v) for k, v in raw_fs.items()}
            if isinstance(raw_fs, Mapping)
            else raw_fs
        )
    if "targets" in core_doc:
        raw_tg = core_doc["targets"]
        projected["targets"] = (
            {
                k: (
                    {f: v[f] for f in ("filesets", "filesets_append") if f in v}
                    if isinstance(v, Mapping)
                    else v
                )
                for k, v in raw_tg.items()
            }
            if isinstance(raw_tg, Mapping)
            else raw_tg
        )
    fusesoc_core_parser().validate(portable_core_data(projected))


def capi2_expr_values(value: str) -> list[str]:
    """Return every leaf value a CAPI2 conditional expression can select."""
    try:
        ast = exprs.parse(value)
    except ValueError:
        return [value]
    values: list[str] = []

    def _walk(nodes: list[Any]) -> None:
        for node in nodes:
            if isinstance(node, str):
                values.append(node)
            elif isinstance(node, tuple) and len(node) == 3 and isinstance(node[2], list):
                _walk(node[2])

    _walk(ast)
    return values


def capi2_expr_flags(
    value: str, *, include_negated: bool = False, recursive: bool = True
) -> set[str]:
    """Return condition flag names referenced by a CAPI2 expression."""
    if "?" not in value:
        return set()
    try:
        ast = exprs.parse(value)
    except ValueError:
        return set()
    flags: set[str] = set()

    def _walk(nodes: list[Any]) -> None:
        for node in nodes:
            if isinstance(node, tuple) and len(node) == 3:
                negated, flag_name, body = node
                if isinstance(flag_name, str) and (include_negated or not negated):
                    flags.add(flag_name)
                if recursive and isinstance(body, list):
                    _walk(body)

    _walk(ast)
    return flags


def project_core_manager(
    project_root: Path | str,
) -> tuple[core_discovery.CoreLibraryPlan, IgnoringCoreManager]:
    """Build an ``IgnoringCoreManager`` over a Project's core libraries."""
    plan = core_discovery.prepare_core_library_plan(Path(project_root))
    manager = IgnoringCoreManager(_CoreManagerConfig(), library_manager=LibraryManager())
    manager.core2parser = fusesoc_core_parser()
    for index, (library_root, ignored_dirs) in enumerate(
        zip(plan.roots, plan.ignored_dirs, strict=True)
    ):
        manager.add_library(
            Library(f"project-{index}", str(library_root)), ignored_dirs=set(ignored_dirs)
        )
    return plan, manager


def target_dependency_flags(core: Any, target_name: str) -> dict[str, Any]:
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


def _default_resolvable_with_conditional_flags(core: Any, flags: Mapping[str, Any]) -> bool:
    """Return whether a ``default`` target resolves once conditional fileset flags are enabled."""
    raw = getattr(getattr(core, "handle", None), "_raw", None)
    raw_filesets: Mapping[str, Any] = raw.filesets if raw is not None else {}
    extra = {
        flag: True
        for key in raw_filesets
        if isinstance(key, str)
        for flag in capi2_expr_flags(key, include_negated=False, recursive=False)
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
        flags = target_dependency_flags(core, target_name)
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


def _manager_resolves_target(
    manager: IgnoringCoreManager, core: Any, core_file: Path, flags: Mapping[str, Any]
) -> bool:
    """Return whether *manager* solves *core*'s transitive dependency graph."""
    try:
        loaded: Any = manager.get_core(core.name)
        if Path(loaded.core_file).resolve() != core_file.resolve():
            return False
        manager.get_depends(loaded.name, dict(flags))
    except (DependencyError, OSError, RuntimeError, SyntaxError, ValueError):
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
    manager: IgnoringCoreManager | None = None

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
            flags = target_dependency_flags(core, target_name)
            deps = core.get_depends(flags)
        except (RuntimeError, SyntaxError, ValueError):
            continue
        if not deps:
            return selector
        if manager is None:
            _plan, manager = project_core_manager(project_root)
        if _manager_resolves_target(manager, core, core_file, flags):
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
