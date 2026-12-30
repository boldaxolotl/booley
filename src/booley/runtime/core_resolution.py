"""Diagnostic owner for resolving Doctor-selected ``.core`` Targets in the Sandbox.

Takes a typed request and returns a :class:`CoreResolutionResult`; the caller
(Doctor) only renders the report and records which selectors produced a verdict.
The owner knows nothing of Doctor, CLI orchestration or rendering. It decides
what a resolvable Target is: each selector is selected through the Project's
``TargetCatalog`` (a selection failure is that Target's FAIL), one resolver
runs inside the Sandbox for every selectable Target, and exactly one bounded
verdict per selected Target is required back (missing, incomplete, duplicate or
malformed evidence fails). A failing Target carries an always-shown excerpt of
its error.

Permitted effects: reads ``.core`` files through ``TargetCatalog``; runs one
``python3 -c`` resolver in place in the current Sandbox (600-second timeout) and
never starts a Sandbox; creates the checkout's ``build/`` holding its
``.gitignore``; the resolver writes FuseSoC build trees under the checkout's
Booley Directory at ``build/core-resolve/<key>``.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from booley.audit.diagnostic_results import DiagnosticReport, Findings
from booley.audit.output_excerpt import output_excerpt_lines
from booley.core.booley_dir_parts import DOCTOR_CORE_RESOLVE
from booley.core.boundary import (
    BoundaryError,
    require_bool,
    require_dict,
    require_list,
    require_str,
)
from booley.core.build_paths import prepare_work_roots
from booley.fusesoc.target_sources import unprovided_dependency_hint
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import FuseSocError, TargetHandle

__all__ = ["CoreResolutionRequest", "CoreResolutionResult", "inspect_core_resolution"]

# Budget for the one Sandbox command that resolves every selected Target.
_CORE_RESOLVE_TIMEOUT_S = 600
_VERDICT_MARKER = "[[CORE_RESOLVE_JSON]]"
# A selector the catalog cannot select has no Target and so no .core to name.
_GENERIC_HINT = "fix the .core / depends graph"


@dataclass(frozen=True, slots=True)
class CoreResolutionRequest:
    """Inputs of the Sandbox resolution of one Project's Doctor-selected Targets."""

    project_root: Path  # the Project Root whose .core files declare the Targets
    selectors: tuple[str, ...]  # Doctor's seed Target selectors, in matrix order


@dataclass(frozen=True, slots=True)
class CoreResolutionResult:
    """The graded report and the selectors whose resolution produced a verdict."""

    report: DiagnosticReport
    completed: tuple[str, ...]


def inspect_core_resolution(request: CoreResolutionRequest) -> CoreResolutionResult:
    """Resolve each selected Target in the Sandbox and grade the verdicts.

    Transitive dependencies remain covered because FuseSoC resolves the full
    dependency closure of every selected Target. Unselected vendored Targets
    are not configured merely to produce advisory notes.
    """
    findings = Findings()
    catalog = TargetCatalog.build(request.project_root)
    refs: dict[str, TargetHandle] = {}
    for selector in request.selectors:
        try:
            refs[selector] = catalog.select(selector)
        except FuseSocError as exc:
            _report_target(findings, selector, False, str(exc), _GENERIC_HINT)
    if not refs:
        return CoreResolutionResult(findings.report(), ())
    completed = _execute(request, refs, findings, catalog)
    return CoreResolutionResult(findings.report(), completed)


def _resolution_hint(catalog: TargetCatalog, handle: TargetHandle) -> str:
    """The fix for a failed Target: name an unprovided ``depend:``, else its ``.core``."""
    try:
        missing = catalog.unprovided_dependencies(handle)
    except FuseSocError:  # a .core changed during the Sandbox run: the generic hint stays true
        missing = ()
    if missing:
        return unprovided_dependency_hint(missing)
    return f"fix {handle.core_file.name} (declares Target '{handle.name}') or its depends graph"


_CORE_RESOLVE_CHECK_ID = "core.resolve"


def _report_target(findings: Findings, name: str, ok: bool, err: str, hint: str = "") -> None:
    """Grade one Doctor-selected Target resolution; *hint* is the FAIL's fix."""
    if ok:
        findings.pass_(f".core Target '{name}' resolves")
        return
    findings.fail(
        f".core Target '{name}' fails to resolve",
        hint,
        check_id=_CORE_RESOLVE_CHECK_ID,
        subject=name if name.strip() else None,
    )
    # A failure's excerpt is the evidence the reader needs: shown always. The
    # Sandbox resolver's message already ends with the hint the FAIL shows.
    for line in output_excerpt_lines(err.removesuffix(f"\n{hint}")):
        findings.detail(line, verbose_only=False)


def _execute(
    request: CoreResolutionRequest,
    refs: Mapping[str, TargetHandle],
    findings: Findings,
    catalog: TargetCatalog,
) -> tuple[str, ...]:
    """Run the resolver once in the Sandbox and grade what it printed."""
    payload = json.dumps(_payload(refs), separators=(",", ":"))
    try:
        # The snippet's FuseSoC trees go below ``build/``: create it holding its ``.gitignore``.
        prepare_work_roots(request.project_root)
        proc = subprocess.run(
            ["python3", "-c", _CORE_RESOLVE_SNIPPET, payload],
            cwd=request.project_root,
            capture_output=True,
            text=True,
            timeout=_CORE_RESOLVE_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        findings.fail(
            f".core resolvability could not complete in the Sandbox: {exc}",
            "check the Sandbox",
            check_id=_CORE_RESOLVE_CHECK_ID,
        )
        return ()
    return _grade(proc, refs, findings, catalog)


def _grade(
    proc: subprocess.CompletedProcess[str],
    refs: Mapping[str, TargetHandle],
    findings: Findings,
    catalog: TargetCatalog,
) -> tuple[str, ...]:
    """Require exactly one bounded verdict for every selected Target."""
    line = next(
        (line for line in reversed(proc.stdout.splitlines()) if line.startswith(_VERDICT_MARKER)),
        None,
    )
    try:
        if line is None or proc.returncode != 0:
            raise BoundaryError("missing completed Sandbox resolution verdict")
        entries = require_list(
            json.loads(line[len(_VERDICT_MARKER) :]), field="core resolution verdicts"
        )
        if len(entries) != len(refs):
            raise BoundaryError("incomplete Target resolution verdicts")
        seen: set[str] = set()
        for raw in entries:
            entry = require_dict(raw, field="core resolution")
            selector = require_str(entry, "selector")
            ok = require_bool(entry, "ok")
            if selector not in refs or selector in seen:
                raise BoundaryError("invalid Target resolution verdict")
            seen.add(selector)
            hint = "" if ok else _resolution_hint(catalog, refs[selector])
            _report_target(findings, selector, ok, str(entry.get("err", "")), hint)
        return tuple(sorted(seen))
    except (ValueError, BoundaryError):
        findings.fail(
            ".core resolvability produced incomplete Sandbox evidence",
            "check the Sandbox / FuseSoC",
            check_id=_CORE_RESOLVE_CHECK_ID,
        )
        return ()


# Sandbox-side resolver: resolve the Doctor-selected Targets in one command and
# emit a machine-readable JSON verdict line the owner parses back into checks.
# Kept as a module constant so the quoting is auditable in one place. The row's
# relative path is formatted in, so the snippet imports no row that an older
# Booley installed for ``python3`` lacks.
_CORE_RESOLVE_RELATIVE = DOCTOR_CORE_RESOLVE.under(PurePosixPath()).as_posix()
_CORE_RESOLVE_SNIPPET = (
    "import json, os, sys\n"
    "from pathlib import Path\n"
    "from booley.config.feature_flags import readable_features\n"
    "from booley.core.booley_dir import BooleyPaths\n"
    "from booley.fusesoc import target_setup\n"
    "from booley.targets.catalog import TargetCatalog\n"
    "from booley.targets.domain import FuseSocError\n"
    "root = os.getcwd()\n"
    "catalog = TargetCatalog.build(root)\n"
    "targets = json.loads(sys.argv[1])\n"
    "flag_on = 'fpga-nextpnr' in readable_features(Path(root))\n"
    "out = []\n"
    "for target in targets:\n"
    "    selector = target['selector']\n"
    "    br = BooleyPaths.for_checkout(Path(root)).checkout_dir / "
    + repr(_CORE_RESOLVE_RELATIVE)
    + " / target['build_key']\n"
    "    try:\n"
    "        handle = catalog.select(selector)\n"
    "        options = None\n"
    "        if flag_on:\n"
    "            options = target_setup.generic_nextpnr_setup_options(\n"
    "                handle, catalog.declared_flow_options(handle))\n"
    "        target_setup.resolve_target_handle(handle, build_root=br, setup_options=options)\n"
    "        out.append({'selector': selector, 'ok': True})\n"
    "    except FuseSocError as exc:\n"
    "        out.append({'selector': selector, 'ok': False, 'err': str(exc)})\n"
    "print('[[CORE_RESOLVE_JSON]]' + json.dumps(out))\n"
)


def inspection_setup_options(project_root: Path, selector: str) -> dict[str, str] | None:
    """FuseSoC setup options ``booley targets`` supplies for one Target.

    With the ``fpga-nextpnr`` flag on, a generic nextpnr Target that writes no
    ``arch`` gets ``arch: ecp5``. A written ``arch`` and a ``trellis`` Target stay
    as written. ``booley.fusesoc`` does not read Feature Flags.
    """
    from booley.config.feature_flags import readable_features
    from booley.fusesoc import target_setup

    if "fpga-nextpnr" not in readable_features(project_root):
        return None
    catalog = TargetCatalog.build(project_root)
    handle = catalog.select(selector)
    return target_setup.generic_nextpnr_setup_options(
        handle, catalog.declared_flow_options(handle)
    )


def _payload(refs: Mapping[str, TargetHandle]) -> list[dict[str, str]]:
    """Serialize the immutable selected Target set for the Sandbox."""
    return [
        {
            "selector": selector,
            "name": ref.name,
            "vlnv": ref.vlnv,
            "build_key": hashlib.sha256(selector.encode()).hexdigest()[:16],
        }
        for selector, ref in sorted(refs.items())
    ]
