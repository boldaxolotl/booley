"""Enumerate Target declarations from ``.core`` YAML (ADR 0022 seam).

ADR 0022 makes FuseSoC the home for *design-description* — files, parameters,
top modules, build targets. Enumeration reads Target *names* straight from
``.core`` YAML — data Booley already owns and parses, so it crosses no trust
boundary and need not scrape the brittle human-formatted ``fusesoc
list-cores`` text (decision 6). A name may be declared by several cores
(ADR 0030, retiring decision 10's global uniqueness);
:class:`~booley.targets.catalog.TargetCatalog` disambiguates selection. These
names power ``--target`` validation and per-Target criteria expansion.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from booley.fusesoc import core_discovery
from booley.targets.domain import FuseSocError, TargetRef
from booley.targets.selection import vlnv_key as _vlnv_key

logger = logging.getLogger(__name__)


def enumerated_ref(doc: Mapping[str, Any], name: str, vlnv: str, core_file: Path) -> TargetRef:
    """Preserve one authored declaration and its explicit lint selection fact."""
    cocotb_module = core_discovery.core_target_flow_option(doc, name, "cocotb_module")
    flow = core_discovery.core_target_flow(doc, name)
    return TargetRef(
        name=name,
        vlnv=vlnv,
        core_file=core_file,
        eda_tool=core_discovery.core_target_eda_tool(doc, name),
        flow=flow,
        cocotb_module=str(cocotb_module) if cocotb_module else None,
        doctor_flows=core_discovery.core_target_doctor_flows(doc, name),
        doctor_selftest=core_discovery.core_target_is_doctor_selftest(doc, name),
        lint_flow_eda_tool_missing=flow == "lint"
        and not core_discovery.core_target_flow_option(doc, name, "tool"),
    )


def _declarations_from_documents(
    documents: Mapping[Path, Mapping[str, Any]],
) -> dict[str, list[TargetRef]]:
    """Map selectable Target names to declaring cores from pre-read documents."""
    refs: dict[str, list[TargetRef]] = {}
    for core_file, doc in documents.items():
        vlnv = doc.get("name")
        if not isinstance(vlnv, str) or not vlnv:
            logger.debug("skipping core without a name: %s", core_file)
            continue
        for name in core_discovery.core_target_names(doc):
            bucket = refs.setdefault(name, [])
            if any(_vlnv_key(r.vlnv) == _vlnv_key(vlnv) for r in bucket):
                continue  # same logical core, another version — first wins
            bucket.append(enumerated_ref(doc, name, vlnv, core_file))
    return refs


def _enumerate_all(project_root: Path | str) -> dict[str, list[TargetRef]]:
    """Map selectable Target names to all declaring cores (ADR 0030).

    Read core YAML directly without CLI/trust boundaries (decision 6). Keep
    distinct cores in deterministic discover_cores order; versions of the same
    vendor:library:name collapse to the first discovered for runtime resolution.
    Exclude the implicit default. Name clashes are legal: selection resolves
    them, replacing retired global uniqueness (ADR 0022 decision 10).
    """
    root = Path(project_root)
    documents: dict[Path, Mapping[str, Any]] = {}
    for core_file in core_discovery.discover_cores(root):
        try:
            documents[core_file] = core_discovery.read_core(core_file)
        except FuseSocError as exc:
            # Enumeration powers selection menus and qualified lookups. One
            # unrelated malformed core must not make every valid Target
            # undiscoverable; Doctor's structural audit still reports it.
            logger.warning("skipping unreadable core during Target enumeration: %s", exc)
    return _declarations_from_documents(documents)


def _target_declarations(
    project_root: Path | str, *, documents: Mapping[Path, Mapping[str, Any]] | None = None
) -> dict[str, list[TargetRef]]:
    """Map every selectable Target name to ALL cores that declare it (ADR 0030).

    The multi-core companion of :func:`enumerate_targets`: instead of the
    first-wins direct-lookup view, every declaring core's ref is kept, in
    :func:`discover_cores` order — the view a per-core listing (``booley
    targets``) needs to show *why* a bare name is ambiguous.
    """
    source = (
        _declarations_from_documents(documents)
        if documents is not None
        else _enumerate_all(project_root)
    )
    return {name: list(bucket) for name, bucket in source.items()}
