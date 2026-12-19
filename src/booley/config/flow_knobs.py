"""One validator per ``[flows.<name>]`` knob that Flows and Doctor both read.

Each reader raises :class:`BoundaryError`; its text is both the Flow's refusal
and Doctor's FAIL, so a knob is judged the same wherever it is read.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from functools import partial
from types import MappingProxyType
from typing import Any

from booley.core.boundary import BoundaryError, is_str_list, require_bool, require_positive_int

SELECTIVE_FLOW_KNOBS: dict[str, frozenset[str]] = {
    "timeout_ms": frozenset({"sim", "lint", "synth", "fpga", "mutation"}),
    "build_timeout_ms": frozenset({"sim"}),
    "trace_convert_timeout_ms": frozenset({"sim"}),
    "pre_run_commands": frozenset({"sim"}),
    "pre_sim_concurrency": frozenset({"sim"}),
    "sim_time_grace_s": frozenset({"sim"}),
    "fail_on_timing_violation": frozenset({"synth"}),
    "warnings_as_errors": frozenset({"lint"}),
    "run_cwd": frozenset({"sim"}),
    "trace_args": frozenset({"sim"}),
    "trace_files": frozenset({"sim"}),
    "output_dir": frozenset({"synth"}),
    "timing_report_paths": frozenset({"synth"}),
}

BUILTIN_FLOW_KEYS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "sim": frozenset(
            {
                "enabled",
                "timeout_ms",
                "build_timeout_ms",
                "trace_convert_timeout_ms",
                "pre_run_commands",
                "pre_sim_concurrency",
                "pre_sim_build_access",
                "sim_time_grace_s",
                "run_cwd",
                "trace_args",
                "trace_files",
                "pass_sentinels",
                "fail_sentinels",
                "cycle_sentinels",
                "max_rundir_bytes",
                "compiler_cache",
            }
        ),
        "lint": frozenset({"enabled", "timeout_ms", "warnings_as_errors"}),
        "synth": frozenset(
            {
                "enabled",
                "timeout_ms",
                "fail_on_timing_violation",
                "output_dir",
                "timing",
                "timing_report_paths",
            }
        ),
        "fpga": frozenset({"enabled", "timeout_ms"}),
        "mutation": frozenset({"enabled", "timeout_ms"}),
    }
)


def validate_flow_keys(
    flow_name: str, section: Mapping[str, Any], *, ignore: Collection[str] = ()
) -> None:
    """Reject unknown keys in a built-in Flow table."""
    builtin_keys = BUILTIN_FLOW_KEYS.get(flow_name)
    if builtin_keys is None:
        return
    allowed = builtin_keys | SELECTIVE_FLOW_KNOBS.keys() | set(ignore)
    unknown = sorted(str(key) for key in section if key not in allowed)
    if unknown:
        raise BoundaryError(
            f"booley.toml [flows.{flow_name}] has unknown key(s): {', '.join(unknown)}"
        )


def _field(flow_name: str, knob: str) -> str:
    return f"booley.toml [flows.{flow_name}].{knob}"


def timeout_ms(flow_name: str, section: Mapping[str, Any], knob: str) -> int | None:
    """Return a positive timeout knob in milliseconds, or ``None`` when unset."""
    if knob not in section:
        return None
    return require_positive_int(section[knob], field=_field(flow_name, knob))


def enabled(flow_name: str, section: Mapping[str, Any]) -> bool:
    """Return ``enabled`` (default ``True``); anything but a boolean raises."""
    return require_bool(section, "enabled", default=True, field=_field(flow_name, "enabled"))


def pre_run_commands(flow_name: str, section: Mapping[str, Any]) -> list[str]:
    """Return the shell lines to run before each sim run; unset yields ``[]``."""
    value = section.get("pre_run_commands")
    if value is None:
        return []
    if not is_str_list(value) or not all(value):
        raise BoundaryError(
            f"{_field(flow_name, 'pre_run_commands')} must be a list of strings, "
            "none empty (shell lines run before each sim run)"
        )
    return list(value)


PRE_SIM_CONCURRENCY_MODES = ("per-target", "per-test")


def pre_sim_concurrency(flow_name: str, section: Mapping[str, Any]) -> str:
    """Return how Pre-Sim Command firings take turns; unset yields ``per-target``."""
    value = section.get("pre_sim_concurrency", PRE_SIM_CONCURRENCY_MODES[0])
    if value not in PRE_SIM_CONCURRENCY_MODES:
        raise BoundaryError(
            f"{_field(flow_name, 'pre_sim_concurrency')} must be 'per-target' or 'per-test'"
        )
    return str(value)


PRE_SIM_BUILD_ACCESS_MIGRATION = (
    "pre_sim_build_access = 'legacy-per-test' was removed in Booley 0.6.0; delete the "
    "setting. Move steps that change compile inputs into the Target's FuseSoC generators, "
    "and build Pre-Sim output the tests read under $BOOLEY_DIR/build/pre-sim, then copy "
    "or link it into $BOOLEY_RUN_CWD"
)


def pre_sim_build_access(flow_name: str, section: Mapping[str, Any]) -> str:
    """Return the Pre-Sim build access mode; only ``immutable`` (the default) is accepted."""
    value = section.get("pre_sim_build_access", "immutable")
    if value == "legacy-per-test":
        raise BoundaryError(f"booley.toml [flows.{flow_name}].{PRE_SIM_BUILD_ACCESS_MIGRATION}")
    if value != "immutable":
        raise BoundaryError(f"{_field(flow_name, 'pre_sim_build_access')} must be 'immutable'")
    return value


SHARED_KNOBS: Mapping[str, Callable[[str, Mapping[str, Any]], object]] = MappingProxyType(
    {
        "timeout_ms": partial(timeout_ms, knob="timeout_ms"),
        "build_timeout_ms": partial(timeout_ms, knob="build_timeout_ms"),
        "trace_convert_timeout_ms": partial(timeout_ms, knob="trace_convert_timeout_ms"),
        "enabled": enabled,
        "pre_run_commands": pre_run_commands,
    }
)
