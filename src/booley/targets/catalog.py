"""Immutable Project-scoped Target discovery, selection, and inspection."""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, ClassVar

from booley.core.doctor_selftest import bad_selftest_requested
from booley.fusesoc import core_discovery, core_schema, target_enumeration, target_sources
from booley.fusesoc.target_inspection import (
    # Intentional private adapter seam: TargetCatalog is the only production
    # owner allowed to drive source inspection.
    _TargetSourceInspector,  # pyright: ignore[reportPrivateUsage]
)
from booley.targets import target_naming
from booley.targets.domain import (
    # Intentional private construction key: only this catalog creates handles.
    _HANDLE_FACTORY_KEY,  # pyright: ignore[reportPrivateUsage]
    LINT_EDA_TOOL_FAMILIES,
    TARGET_AWARE_FLOWS,
    DuplicateTargetError,
    ForeignTargetHandleError,
    IncompatibleTargetError,
    StaleTargetCatalogError,
    TargetHandle,
    TargetInspection,
    TargetRef,
    TargetResolutionError,
    UnknownTargetError,
    flow_can_drive,
    immutable_mapping,
)
from booley.targets.selection import minimal_selector, resolve, split_selector, vlnv_matches


def selector_names_match(first: str, second: str) -> bool:
    """Compare selector names without claiming their core identities match."""
    return split_selector(first)[1] == split_selector(second)[1]


def selector_is_alias(authored: str, displayed: str) -> bool:
    """Check a display abbreviation preserves the authored Target's name and core."""
    qualifier, name = split_selector(authored)
    display_qualifier, display_name = split_selector(displayed)
    return name == display_name and (
        display_qualifier is None
        or (qualifier is not None and vlnv_matches(qualifier, display_qualifier))
    )


logger = logging.getLogger(__name__)


def _doctor_private_authority() -> bool:
    return bad_selftest_requested(os.environ)


def _rejected_cores(root: Path) -> Mapping[Path, str]:
    rejected: dict[Path, str] = {}
    for core_file in core_discovery.discover_cores(root):
        resolved = core_file.resolve()
        rejection = core_schema.fusesoc_core_rejection(resolved)
        if rejection is not None:
            rejected[resolved] = " ".join(rejection.message.split())
    return MappingProxyType(rejected)


@dataclass
class _OperationalState:
    authored_cores: core_discovery.CoreDocuments
    documents: dict[Path, dict[str, Any]]
    rejected_cores: Mapping[Path, str]
    inspector: _TargetSourceInspector | None = None


@dataclass(frozen=True)
class TargetCompileSurface:
    """A resolved Target's immutable authored compile paths."""

    project_root: Path
    authored_paths: tuple[Path, ...]


@dataclass(frozen=True)
class PreparedTargetSelection:
    """One catalog snapshot and its ordered selection for an authored request."""

    catalog: TargetCatalog
    handles: tuple[TargetHandle, ...]
    target_arg: str
    automatic: bool = False

    @classmethod
    def resolve(
        cls,
        project_root: Path | str,
        target_arg: str,
        *,
        for_flow: str | None = None,
        select_omitted: bool = False,
    ) -> PreparedTargetSelection:
        """Resolve an authored selection once against one catalog snapshot."""
        catalog = TargetCatalog.build(project_root)
        if select_omitted and not target_arg:
            eligible = catalog.list(for_flow=for_flow)
            if len(eligible) != 1:
                choices = ", ".join(handle.selector for handle in eligible) or "(none)"
                raise TargetResolutionError(
                    "--target is required with zero or multiple eligible Targets. "
                    f"Eligible Targets: {choices}"
                )
            return cls(catalog, eligible, eligible[0].selector, automatic=True)
        handles = catalog.select_many(target_arg, for_flow=for_flow)
        return cls(catalog, handles, target_arg)

    def matches(self, project_root: Path | str, target_arg: str) -> bool:
        """Return whether this selection belongs to the same authored request."""
        return (
            self.catalog.project_root == Path(project_root).resolve()
            and self.target_arg == target_arg
        )


@dataclass(frozen=True)
class TargetCatalog:
    """One immutable Target declaration snapshot for one Project Root."""

    project_root: Path
    snapshot_id: str
    _declarations: tuple[tuple[str, tuple[TargetRef, ...]], ...] = field(repr=False)
    _raw_declarations: tuple[tuple[str, tuple[TargetRef, ...]], ...] = field(repr=False)
    _doctor_private: bool = field(repr=False)
    _state: _OperationalState = field(repr=False, compare=False)
    _cache: ClassVar[dict[tuple[Path, bool], TargetCatalog]] = {}
    _cache_lock: ClassVar[threading.Lock] = threading.Lock()

    @classmethod
    def build(cls, project_root: Path | str) -> TargetCatalog:
        """Build a read-only declaration snapshot without preparing FuseSoC."""
        root = Path(project_root).resolve()
        doctor_private = _doctor_private_authority()
        cache_key = (root, doctor_private)
        snapshot_id = core_discovery.target_snapshot_id(root)
        with cls._cache_lock:
            cached = cls._cache.get(cache_key)
            if cached is not None and cached.snapshot_id == snapshot_id:
                return cached
        authored_cores = core_discovery.read_core_documents(root)
        for failure in authored_cores.failures:
            logger.warning("skipping unreadable core during Target enumeration: %s", failure)
        documents = {path.resolve(): doc for path, doc in authored_cores.documents.items()}
        rejected_cores = _rejected_cores(root)
        runnable_documents = {
            path: doc for path, doc in documents.items() if path not in rejected_cores
        }
        # Intentional private adapter seam: discovery stays behind this catalog.
        enumerate_declarations = target_enumeration._target_declarations  # pyright: ignore[reportPrivateUsage]
        declarations = enumerate_declarations(root, documents=runnable_documents)
        raw_declarations = enumerate_declarations(root, documents=documents)
        if core_discovery.target_snapshot_id(root) != snapshot_id:
            raise StaleTargetCatalogError(
                f"Target inputs for {root} changed while the catalog was being built"
            )
        frozen = tuple((name, tuple(refs)) for name, refs in sorted(declarations.items()))
        frozen_raw = tuple((name, tuple(refs)) for name, refs in sorted(raw_declarations.items()))
        catalog = cls(
            root,
            snapshot_id,
            frozen,
            frozen_raw,
            doctor_private,
            _OperationalState(
                authored_cores=authored_cores, documents=documents, rejected_cores=rejected_cores
            ),
        )
        with cls._cache_lock:
            existing = cls._cache.get(cache_key)
            if existing is not None and existing.snapshot_id == snapshot_id:
                return existing
            cls._cache[cache_key] = catalog
        return catalog

    def rejected_cores(self) -> Mapping[Path, str]:
        """Map resolved FuseSoC-rejected ``.core`` paths to their single-line parse error."""
        self._require_fresh()
        return self._state.rejected_cores

    def list(
        self, *, for_flow: str | None = None, include_rejected: bool = False
    ) -> tuple[TargetHandle, ...]:
        """List visible Targets from this snapshot, optionally by compatible Flow."""
        self._require_fresh()
        for_flow = _target_aware_flow(for_flow)
        source = self._raw_declarations if include_rejected else self._declarations
        handles: list[TargetHandle] = []
        for _name, refs in source:
            visible = self._visible(refs)
            for ref in visible:
                handle = self._handle(ref, visible)
                if for_flow is None or flow_can_drive(for_flow, handle):
                    handles.append(handle)
        return tuple(sorted(handles, key=lambda item: (item.vlnv, item.name)))

    def select(
        self, token: str, *, for_flow: str | None = None, include_rejected: bool = False
    ) -> TargetHandle:
        """Resolve one authored token once and return its canonical handle."""
        self._require_fresh()
        for_flow = _target_aware_flow(for_flow)
        ref, declarations = self._resolve_ref(token, include_rejected=include_rejected)
        if for_flow is not None and not flow_can_drive(for_flow, ref):
            guidance = f"Choose a compatible Target with `booley targets --for {for_flow}`."
            if for_flow == "sim":
                guidance = (
                    "Declare either `flow: sim` with `flow_options.tool`, or legacy "
                    "`default_tool`, using Verilator or Icarus."
                )
            elif (
                for_flow == "lint"
                and not target_naming.fpga_intent(ref.name, ref.eda_tool)
                and (
                    (
                        ref.flow == "lint"
                        and (
                            ref.lint_flow_eda_tool_missing
                            or ref.eda_tool not in LINT_EDA_TOOL_FAMILIES
                        )
                    )
                    or (ref.flow is None and ref.eda_tool == "veriblelint")
                )
            ):
                if ref.lint_flow_eda_tool_missing:
                    guidance += " Explicit lint requires flow_options.tool."
                    if ref.eda_tool is not None:
                        guidance += " default_tool does not supply it."
                guidance += (
                    " "
                    "Declare `flow: lint` with `flow_options.tool` set to verilator, "
                    "verible, or veriblelint; veriblelint requires explicit `flow: lint`."
                )
            raise IncompatibleTargetError(
                f"Target {token!r} cannot be driven by the {for_flow!r} Flow "
                f"(declared flow={ref.flow!r}, EDA tool={ref.eda_tool!r}). "
                f"{guidance}"
            )
        return self._handle(ref, declarations[ref.name])

    def select_many(
        self, target_arg: str | None, *, for_flow: str | None = None
    ) -> tuple[TargetHandle, ...]:
        """Resolve a comma-separated endpoint Target argument."""
        tokens = [token.strip() for token in (target_arg or "").split(",") if token.strip()]
        handles = tuple(self.select(token, for_flow=for_flow) for token in tokens)
        first_selector_by_identity: dict[str, str] = {}
        for token, handle in zip(tokens, handles, strict=True):
            first = first_selector_by_identity.get(handle.identity)
            if first is not None:
                raise DuplicateTargetError(
                    f"Target selector {token!r} resolves to {handle.identity!r}, "
                    f"which was already selected by {first!r}"
                )
            first_selector_by_identity[handle.identity] = token
        return handles

    def declaration_count(self, name: str, *, include_private: bool = False) -> int:
        """Count declarations without granting handles to hidden Doctor Targets."""
        self._require_fresh()
        refs = next(
            (refs for target_name, refs in self._raw_declarations if target_name == name), ()
        )
        return len(refs if include_private else self._visible(refs))

    def inspect(self, handle: TargetHandle) -> TargetInspection:
        """Inspect a handle through this snapshot's shared FuseSoC library view."""
        self._require_handle(handle)
        self._require_fresh()
        if self._state.inspector is not None:
            return self._state.inspector.inspect_catalog_handle(handle)
        self._state.inspector = _TargetSourceInspector(
            self.project_root, self._state.authored_cores
        )
        try:
            return self._state.inspector.inspect_catalog_handle(handle)
        finally:
            # FuseSoC scanned the live cores; this snapshot's documents classify them.
            self._require_fresh()

    def core_closure(self, handles: Collection[TargetHandle]) -> frozenset[Path] | None:
        """Return dependency cores reachable from selected handles."""
        self._require_fresh()
        if not handles:
            return None
        for handle in handles:
            self._require_handle(handle)
        manager = (
            self._state.inspector.prepared_core_manager
            if self._state.inspector is not None
            else None
        )
        # Intentional private adapter seam: handles are authorized above and the
        # walker receives only this catalog's frozen declaration documents.
        closure = target_sources._selectable_core_closure_for_refs(  # pyright: ignore[reportPrivateUsage]
            self.project_root, handles, documents=self._state.documents, core_manager=manager
        )
        self._require_fresh()
        return closure

    def declared_flow_options(self, handle: TargetHandle) -> Mapping[str, object]:
        """Return the Target's declared ``flow_options`` from the snapshot's parsed ``.core``."""
        self._require_handle(handle)
        document = self._state.documents.get(handle.core_file)
        if document is None:
            raise RuntimeError(
                f"Target catalog snapshot omitted declaration document {handle.core_file}"
            )
        return immutable_mapping(core_discovery.core_target_flow_options(document, handle.name))

    def unprovided_dependencies(self, handle: TargetHandle) -> tuple[str, ...]:
        """Return ``depend:`` entries in the handle's closure that no Project core provides."""
        self._require_handle(handle)
        self._require_fresh()
        manager = (
            self._state.inspector.prepared_core_manager
            if self._state.inspector is not None
            else None
        )
        # Intentional private adapter seam, as in :meth:`core_closure`.
        missing = target_sources._unprovided_dependencies(  # pyright: ignore[reportPrivateUsage]
            self.project_root, (handle,), documents=self._state.documents, core_manager=manager
        )
        self._require_fresh()
        return missing

    def compile_inputs(self, handle: TargetHandle) -> TargetCompileSurface:
        """Resolve one immutable Target-scoped compile-input set."""
        self._require_handle(handle)
        self._require_fresh()
        inspection = self.inspect(handle)
        closure = self.core_closure((handle,)) or frozenset()
        selected = tuple(
            sorted(
                {
                    path if path.is_absolute() else self.project_root / path
                    for item in inspection.inputs
                    if (path := Path(item.path))
                }
            )
        )
        self._require_fresh()
        return TargetCompileSurface(
            project_root=self.project_root, authored_paths=tuple(sorted({*selected, *closure}))
        )

    def _visible(self, refs: tuple[TargetRef, ...]) -> tuple[TargetRef, ...]:
        if self._doctor_private:
            return refs
        return tuple(ref for ref in refs if not ref.doctor_selftest)

    def _visible_declarations(
        self, source: tuple[tuple[str, tuple[TargetRef, ...]], ...]
    ) -> dict[str, tuple[TargetRef, ...]]:
        return {name: visible for name, refs in source if (visible := self._visible(refs))}

    def _resolve_ref(
        self, token: str, *, include_rejected: bool = False
    ) -> tuple[TargetRef, dict[str, tuple[TargetRef, ...]]]:
        if include_rejected:
            raw_declarations = self._visible_declarations(self._raw_declarations)
            return resolve(raw_declarations, token), raw_declarations
        declarations = self._visible_declarations(self._declarations)
        try:
            return resolve(declarations, token), declarations
        except UnknownTargetError as runnable_err:
            if not self._state.rejected_cores:
                raise
            raw_declarations = self._visible_declarations(self._raw_declarations)
            try:
                return resolve(raw_declarations, token), raw_declarations
            except UnknownTargetError:
                raise runnable_err from None

    def _handle(self, ref: TargetRef, bucket: tuple[TargetRef, ...]) -> TargetHandle:
        core_file = ref.core_file.resolve()
        document = self._state.documents.get(core_file)
        if document is None:
            raise RuntimeError(f"Target catalog snapshot omitted declaration document {core_file}")
        return TargetHandle(
            identity=f"{ref.vlnv}#{ref.name}",
            selector=minimal_selector(ref, bucket),
            name=ref.name,
            vlnv=ref.vlnv,
            core_file=core_file,
            flow=ref.flow,
            eda_tool=ref.eda_tool,
            lint_flow_eda_tool_missing=ref.lint_flow_eda_tool_missing,
            flow_options_tool=ref.flow_options_tool,
            drivable_by=tuple(flow for flow in TARGET_AWARE_FLOWS if flow_can_drive(flow, ref)),
            project_root=self.project_root,
            doctor_private=ref.doctor_selftest,
            cocotb_module=ref.cocotb_module,
            doctor_flows=ref.doctor_flows,
            declared_toplevel=core_discovery.core_target_toplevel(document, ref.name),
            snapshot_id=self.snapshot_id,
            _factory_key=_HANDLE_FACTORY_KEY,
        )

    def _require_handle(self, handle: TargetHandle) -> None:
        if handle.project_root != self.project_root:
            raise ForeignTargetHandleError(
                f"Target {handle.identity!r} was selected for Project "
                f"{handle.project_root}, not {self.project_root}"
            )
        if handle.snapshot_id != self.snapshot_id:
            raise ForeignTargetHandleError(
                f"Target {handle.identity!r} belongs to another Target catalog snapshot"
            )

    def _require_fresh(self) -> None:
        current = core_discovery.target_snapshot_id(self.project_root)
        if current != self.snapshot_id:
            raise StaleTargetCatalogError(
                f"Target catalog for {self.project_root} is stale; build a new catalog"
            )


def _target_aware_flow(flow: str | None) -> str | None:
    if flow is None:
        return None
    if flow not in TARGET_AWARE_FLOWS:
        raise ValueError(
            f"{flow!r} is not a target-aware Booley Flow; "
            f"choose one of: {', '.join(TARGET_AWARE_FLOWS)}"
        )
    return flow


__all__ = ["TargetCatalog", "TargetCompileSurface", "selector_is_alias", "selector_names_match"]
