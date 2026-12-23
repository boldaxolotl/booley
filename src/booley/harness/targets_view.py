"""Terminal views of the Target surface: ``booley targets`` without ``--json``.

Both views render the JSON payloads of :mod:`booley.targets.target_surface`, so
the text and ``--json`` outputs always come from the same data. They live in
the harness because they use the harness palette and table renderer, which
``booley.targets`` may not import.

In the FLOW column a Target shows the Booley Flows that can drive it
(``drivable_by``), the same meaning as the detail view's ``flow`` row. The
edalize flow the ``.core`` file authors stays visible in the detail view as
the ``.core flow`` row.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, cast

from booley.presentation.colors import accent, bold, bold_accent, dim, green
from booley.presentation.terminal_table import render_table

if TYPE_CHECKING:
    from booley.targets.target_surface import (
        ResolvedDetail,
        SurfacePayload,
        TargetDetailPayload,
        TargetRow,
    )

_HEADERS = ("TARGET", "FLOW", "EDA TOOL", "TOP", "DOCTOR")
_TOP_COLUMN = _HEADERS.index("TOP")

# A declared toplevel is normally one module name; upstream cores occasionally
# declare CAPI2 conditional expressions ("tool_verilator? (wrapper)" ...) that
# would stretch the column across the whole terminal. Cap the display: the
# detail view and --json carry the full string.
_TOP_DISPLAY_CHARS = 28

_FOOTER = (
    "✓ = selected by flow_options.booley.doctor · "
    "`booley targets <name>` resolves parameters/files/SDC/XDC"
)
_DETAIL_LABEL_WIDTH = 13
_DETAIL_FILE_LIMIT = 10


def _doctor_cell(doctor_flows: list[str]) -> str:
    return green("✓ " + ", ".join(doctor_flows)) if doctor_flows else ""


def _eda_tools_cell(target: TargetRow | TargetDetailPayload) -> str:
    """Every EDA program the Target runs, else the declared tool."""
    eda_tools = target["eda_tools"]
    return "+".join(eda_tools) if eda_tools else target["eda_tool"] or "-"


def _listing_row(target: TargetRow) -> list[str]:
    return [
        bold(target["selector"]),
        ", ".join(target["drivable_by"]) or "-",
        _eda_tools_cell(target),
        target["toplevel"] or "-",
        _doctor_cell(target["doctor_flows"]),
    ]


def render_listing(payload: SurfacePayload) -> str:
    """The grouped-by-core terminal listing: header, rule, Targets, footer."""
    targets = [t for core in payload["cores"] for t in core["targets"]]
    lines: list[str] = []
    if targets:
        table = render_table(
            _HEADERS,
            [_listing_row(t) for t in targets],
            max_widths={_TOP_COLUMN: _TOP_DISPLAY_CHARS},
        )
        lines.extend(table[:2])
        table_lines = iter(table[2:])
        for core in payload["cores"]:
            lines.append(bold_accent(core["vlnv"]) + "  " + dim(f"({core['core_file']})"))
            for target in core["targets"]:
                lines.append(next(table_lines))
                if target["cocotb_module"]:
                    lines.append("    " + dim(f"cocotb {target['cocotb_module']}"))
            lines.append("")
        lines.append(dim(_FOOTER))
    else:
        lines.append("(no Targets match)")
    lines.extend(f"WARNING: {warning}" for warning in payload["warnings"])
    return "\n".join(lines)


def _row(label: str, value: str) -> str:
    """One ``label value`` detail line; padding follows the plain label width."""
    return f"  {dim(label.ljust(_DETAIL_LABEL_WIDTH))} {value}"


def _file_list_rows(label: str, paths: Sequence[str], *, limit: int | None) -> list[str]:
    """Count row followed by indented resolved paths, capped when *limit* is set."""
    if not paths:
        return [_row(label, "0")]
    indent = " " * (_DETAIL_LABEL_WIDTH + 3)
    shown = paths if limit is None else paths[:limit]
    lines = [_row(label, str(len(paths))), *(f"{indent}{path}" for path in shown)]
    hidden = len(paths) - len(shown)
    if hidden > 0:
        lines.append(f"{indent}{dim(f'... ({hidden} more; pass --files to show all)')}")
    return lines


def _resolved_lines(resolved: ResolvedDetail, *, show_files: bool) -> list[str]:
    """Render the FuseSoC-resolved section of a single-Target detail view."""
    limit = None if show_files else _DETAIL_FILE_LIMIT
    lines = [
        "",
        accent("Resolved via `fusesoc run --setup`:"),
        _row("toplevel", resolved["toplevel"] or "-"),
        _row("EDA tool", resolved["eda_tool"] or "-"),
        _row("parameters", _render_parameters(resolved["parameters"])),
    ]
    lines.extend(_file_list_rows("rtl sources", resolved["rtl_hdl_source_paths"], limit=limit))
    lines.extend(_file_list_rows("include dirs", resolved["rtl_include_dir_paths"], limit=limit))
    lines.extend(_file_list_rows("tb files", resolved["tb_file_paths"], limit=limit))
    lines.extend(_file_list_rows("user files", resolved["user_files"], limit=limit))
    lines.append(_row("SDC", ", ".join(resolved["sdc_files"]) or "(none)"))
    lines.append(_row("XDC", ", ".join(resolved["xdc_files"]) or "(none)"))
    lines.append(_row("build dir", resolved["build_root"]))
    return lines


def render_detail(payload: TargetDetailPayload, *, show_files: bool = False) -> str:
    """The single-Target detail view."""
    doctor = payload["doctor_flows"]
    lines = [
        bold_accent(f"Target {payload['name']}")
        + dim(f"  (core {payload['vlnv']}, {payload['core_file']})"),
        _row("selector", payload["selector"]),
        _row("flow", ", ".join(payload["drivable_by"]) or "-"),
        _row(".core flow", payload["flow"] or "-"),
        _row("EDA tool", _eda_tools_cell(payload)),
    ]
    if payload["synth_mode"]:
        lines.append(_row("synth mode", payload["synth_mode"]))
        lines.append(_row("frontend", payload["frontend"] or "-"))
    if payload["cocotb_module"]:
        lines.append(_row("cocotb", payload["cocotb_module"]))
    lines.append(_row("toplevel", (payload["toplevel"] or "-") + "  (declared in .core)"))
    lines.append(_row("Doctor", _doctor_cell(doctor) or "(not selected)"))

    resolved = payload.get("resolved")
    if resolved is not None:
        lines.extend(_resolved_lines(resolved, show_files=show_files))
    elif resolved_error := payload.get("resolved_error"):
        lines.append("")
        lines.append(f"Resolved view unavailable: {resolved_error}")
        if resolution_command := payload.get("resolution_command"):
            lines.extend(_entry_lines(resolution_command))

    lines.extend(f"WARNING: {warning}" for warning in payload.get("warnings", []))
    return "\n".join(lines)


def _entry_lines(host_command: str) -> list[str]:
    """How to resolve this Target in the Sandbox: Booley UI first, then a host shell."""
    return [
        "  Run `booley session up` on the host, open the pairing link it prints and run",
        "  `booley targets` for this Target in a Booley UI thread's terminal.",
        f"  From a host shell, run `{host_command}`.",
    ]


def _render_parameters(params: Mapping[str, object]) -> str:
    """One-line EDAM ``parameters`` summary: ``NAME (datatype) = default``."""
    if not params:
        return "(none)"
    parts: list[str] = []
    for name, spec in params.items():
        if isinstance(spec, Mapping):
            item = cast(Mapping[object, object], spec)
            datatype = item.get("datatype")
            default = item.get("default")
            piece = name + (f" ({datatype})" if datatype else "")
            if default is not None:
                piece += f" = {default}"
            parts.append(piece)
        else:
            parts.append(f"{name} = {spec}")
    return ", ".join(parts)
