"""``booley targets``: list the Project's ``.core`` Targets or detail one."""

from __future__ import annotations

import argparse
import shlex
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from booley.runtime import runtime_context

if TYPE_CHECKING:
    from booley.targets.target_surface import TargetDetailPayload


def _target_detail_payload(
    project_root: Path, selector: str, *, as_json: bool, show_files: bool = False
) -> TargetDetailPayload:
    """Resolve Target detail in-Sandbox, or return actionable host metadata."""
    from booley.flows.synth.recipe import synth_target_tools
    from booley.targets import target_surface

    inside_runtime = runtime_context.inside_session_runtime()
    setup_options = None
    if inside_runtime:
        from booley.runtime.core_resolution import inspection_setup_options

        setup_options = inspection_setup_options(project_root, selector)
    payload = target_surface.detail_payload(
        project_root,
        selector,
        resolve=inside_runtime,
        synth_tools=synth_target_tools,
        setup_options=setup_options,
    )
    if inside_runtime:
        return payload
    if any("FuseSoC rejects this .core" in warning for warning in payload["warnings"]):
        payload["resolved_error"] = payload["warnings"][0]
        return payload
    command = ["booley", "session", "enter", "--", "booley", "targets", selector]
    if show_files:
        command.append("--files")
    if as_json:
        command.append("--json")
    payload["resolved_error"] = "detailed Target resolution requires the Sandbox"
    payload["resolution_command"] = shlex.join(command)
    return payload


def _cmd_targets_detail(
    project_root: Path, selector: str, *, for_flow: str | None, as_json: bool, show_files: bool
) -> int:
    import json as _json

    from booley.harness import targets_view
    from booley.targets.domain import FuseSocError

    if for_flow:
        print(
            "ERROR: --for filters the listing; it cannot combine with a single-Target detail view.",
            file=sys.stderr,
        )
        return 2
    try:
        payload = _target_detail_payload(
            project_root, selector, as_json=as_json, show_files=show_files
        )
    except FuseSocError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(
        _json.dumps(payload, indent=2)
        if as_json
        else targets_view.render_detail(payload, show_files=show_files)
    )
    return 0


def run_targets(args: argparse.Namespace, project_root: Path) -> int:
    """List the project's ``.core`` Targets, or detail one: `booley targets`.

    Pure ``.core``-YAML enumeration works on either side of the Sandbox
    boundary. Single-Target resolution runs only inside the Sandbox;
    host detail degrades to the cheap half with an entry command.
    """
    import json as _json

    from booley.flows.synth.recipe import synth_target_tools
    from booley.harness import targets_view
    from booley.targets import target_surface
    from booley.targets.domain import FuseSocError

    selector: str | None = getattr(args, "selector", None)
    for_flow: str | None = getattr(args, "for_flow", None)
    as_json: bool = getattr(args, "json", False)
    show_files: bool = getattr(args, "files", False)

    if selector and not target_surface.is_glob(selector):
        return _cmd_targets_detail(
            project_root, selector, for_flow=for_flow, as_json=as_json, show_files=show_files
        )

    if show_files:
        print("ERROR: --files requires a single-Target detail view.", file=sys.stderr)
        return 2

    try:
        surface = target_surface.collect_surface(project_root)
        nothing_authored = not surface.groups and not surface.warnings
        surface = target_surface.filter_surface(surface, for_flow=for_flow, glob=selector)
    except FuseSocError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:  # --for names a non-Target-aware endpoint
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    payload = target_surface.surface_payload(surface, project_root, synth_tools=synth_target_tools)
    if as_json:
        print(_json.dumps(payload, indent=2))
    elif nothing_authored:
        print("no .core Targets authored yet")
    else:
        print(targets_view.render_listing(payload))
    return 0
