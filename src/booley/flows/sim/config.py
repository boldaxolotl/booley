"""Public project-configuration interface shared by simulation consumers."""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path, PurePosixPath, PureWindowsPath
from string import Formatter
from typing import Any, Final

from booley.config import flow_knobs
from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.core.booley_layout import BooleyLayoutError
from booley.core.boundary import (
    BoundaryError,
    as_str_list,
    require_bool,
    require_dict,
    require_str_value,
)
from booley.core.checkout_role import SourceCheckoutProjectError
from booley.core.config_paths import resolve_toml
from booley.flows.invocation import default_timeout_ms, resolve_timeout_ms
from booley.flows.sim.record_reports import is_report_link, simulation_booley_dir
from booley.targets.flow_names import config_section

DEFAULT_MAX_RUNDIR_BYTES = 5 * 1024**3
DEFAULT_SIM_TIMEOUT_MS: Final[int] = default_timeout_ms("sim")
DEFAULT_SIM_BUILD_TIMEOUT_MS: Final[int] = 3_600_000
# One attempt's budget for every post-run VCD-to-FST conversion (30 minutes).
DEFAULT_SIM_TRACE_CONVERT_TIMEOUT_MS: Final[int] = 1_800_000
DEFAULT_SIM_TRACE_CONVERT_TIMEOUT_S: Final[int] = DEFAULT_SIM_TRACE_CONVERT_TIMEOUT_MS // 1000
_RUN_CWD_FIELDS = frozenset({"record", "target", "test", "attempt"})


def _sim_config(work_dir: Path | str | None) -> Mapping[str, Any]:
    """Return the configured Simulation Flow section, or an empty mapping."""
    from booley.runtime.shared_infra import load_rtl_config

    config = load_rtl_config(None if work_dir is None else Path(work_dir))
    if not config:
        return {}
    flows = config.get("flows", {})
    return config_section(flows, "sim") if isinstance(flows, Mapping) else {}


def configured_run_cwd(work_dir: Path | str | None = None) -> str | None:
    """Return the ``[flows.sim].run_cwd`` ``booley.toml`` sets, or ``None`` when unset or empty."""
    value = _sim_config(work_dir).get("run_cwd")
    return str(value) if value else None


def _view_cwd(configured: str) -> PurePosixPath | None:
    """The relative POSIX path of a literal *configured* ``run_cwd``; ``None`` for any other value.

    A templated, absolute, drive-anchored, or ``..`` value has no place inside an attempt's own
    run directory, and an invalid template is reported by planning.
    """
    if Path(configured).anchor or PureWindowsPath(configured).anchor or "{" in configured:
        return None
    view = PurePosixPath(configured.replace("\\", "/"))
    return None if ".." in view.parts else view


def sim_runs_root(work_dir: Path | str) -> Path:
    """Return the Booley Directory's simulation runs root without creating it."""
    return BooleyPaths.for_checkout(Path(work_dir)).path(booley_dir_parts.SIMULATION_RUNS)


def own_run_cwd(work_dir: Path | str | None = None) -> str | None:
    """Return the per-attempt Run View template, or ``None``.

    ``None`` unless *work_dir* is given inside a Project and ``[flows.sim].run_cwd`` is unset
    or a literal path relative to the Project Root (which :func:`run_view_cwd` places inside
    the Run View). The template is spelled relative to the Project Root when the Booley
    Directory lies inside it, absolute otherwise. No directory is created.
    """
    if work_dir is None:
        return None
    configured = configured_run_cwd(work_dir)
    if configured is not None and _view_cwd(configured) is None:
        return None
    root = Path(work_dir)
    try:
        runs = sim_runs_root(root)
    except (BooleyLayoutError, FileNotFoundError, SourceCheckoutProjectError):
        return None
    for base in (root, root.resolve()):
        if runs.is_relative_to(base):
            runs = runs.relative_to(base)
            break
    return (runs / "{record}" / "{test}" / "{attempt}").as_posix()


def run_view_cwd(work_dir: Path | str | None = None) -> str | None:
    """Return the literal ``run_cwd`` placed inside each attempt's Run View.

    ``None`` when ``run_cwd`` is unset, ``.`` (the Run View root itself), templated,
    absolute, or outside a Project.
    """
    if own_run_cwd(work_dir) is None:
        return None
    configured = configured_run_cwd(work_dir)
    view = None if configured is None else _view_cwd(configured)
    return view.as_posix() if view is not None and view.parts else None


def resolve_run_cwd(work_dir: Path | str | None = None) -> str:
    """Return the simulation cwd relative to the Project Root.

    Each attempt defaults to its own Run View inside a Project, falling back to ``.``
    (the Project Root) outside a Project so no run falls back to its simulator build
    directory.
    """
    return configured_run_cwd(work_dir) or own_run_cwd(work_dir) or "."


def shared_literal_run_cwd(project_root: Path | str) -> str | None:
    """Return the canonical path of a shared literal ``run_cwd``, or ``None`` when isolated.

    Mirrors ``_planned_run_cwd`` and ``expand_run_directory``: returns ``None`` when a
    Run View isolates attempts with working symlinks, when ``run_cwd`` is templated, or
    when the template is invalid (so Simulation Flow planning reports the error).
    """
    root = Path(project_root)
    if own_run_cwd(root) is not None:
        from booley.flows.sim.record.own_run_directory import probe_run_view_symlinks

        if probe_run_view_symlinks(root) is None:
            return None
        configured = configured_run_cwd(root) or "."
    else:
        configured = resolve_run_cwd(root)
    try:
        placeholders = parse_run_cwd_template(configured)
    except ValueError:
        return None
    if placeholders:
        return None
    path = Path(configured)
    resolved = (path if path.is_absolute() else root / path).absolute()
    return os.path.normcase(str(resolved.resolve(strict=False)))


def unfilled_run_cwd(configured: str) -> str:
    """Show each placeholder of *configured* as ``<name>``; a literal value is unchanged.

    For a run directory no attempt has filled yet, so no path carries a placeholder brace.
    """
    try:
        placeholders = parse_run_cwd_template(configured)
    except ValueError:  # planning rejects it; keep the text as configured
        return configured
    for name in placeholders:
        configured = configured.replace("{" + name + "}", f"<{name}>")
    return configured


def parse_run_cwd_template(configured: str) -> tuple[str, ...]:
    """Validate and return first-occurrence ordered ``run_cwd`` placeholders."""
    if not configured or "\0" in configured:
        raise ValueError("[flows.sim].run_cwd must be a nonempty path template")
    # Either separator: a backslash path must not pass on POSIX and fail on Windows.
    if ".." in re.split(r"[\\/]", configured):
        raise ValueError(f"[flows.sim].run_cwd must not contain a '..' component: {configured}")
    fields: list[str] = []
    try:
        parsed = Formatter().parse(configured)
        for _literal, field, format_spec, conversion in parsed:
            if field is None:
                continue
            if field == "campaign":
                raise ValueError("run_cwd placeholder {campaign} was renamed to {record}")
            if field not in _RUN_CWD_FIELDS:
                raise ValueError(f"unsupported run_cwd placeholder {field!r}")
            if format_spec or conversion:
                raise ValueError("run_cwd placeholders do not accept formatting")
            if field not in fields:
                fields.append(field)
    except ValueError as exc:
        raise ValueError(f"invalid [flows.sim].run_cwd template: {exc}") from exc
    return tuple(fields)


# The one remedy sentence shared by the run-time error and the Doctor WARN fix column.
LITERAL_RUN_CWD_REMEDY: Final[str] = (
    "Booley never creates a literal [flows.sim].run_cwd. Create it and commit a "
    "placeholder file so it exists in every checkout and worktree (for "
    "example: mkdir -p <dir> && touch <dir>/.gitkeep, then git add -f the "
    ".gitkeep in the repository that contains it and commit). Or, if the "
    "directory only receives per-run outputs, add an {attempt} placeholder (for "
    'example "runs/{attempt}") so Booley creates, owns, and removes one '
    "directory per attempt."
)


def literal_run_cwd_error(path: Path) -> str | None:
    """Return why a resolved literal run_cwd cannot be used, with the remedy; None when usable."""
    if is_report_link(path):
        return (
            f"literal run directory must be a real directory, not a link: {path}. "
            "Point [flows.sim].run_cwd at the directory itself."
        )
    if not path.exists():
        return f"literal run directory must already exist: {path}. {LITERAL_RUN_CWD_REMEDY}"
    if not path.is_dir():
        return (
            f"literal run directory path exists but is not a directory: {path}. "
            "Remove or rename it, or point [flows.sim].run_cwd at a directory."
        )
    return None


def literal_run_cwd_problem(project_root: Path | str) -> str | None:
    """Explain why the configured literal ``run_cwd`` is unusable; templated values pass.

    An invalid template is reported as the problem, since planning rejects it too.
    """
    configured = resolve_run_cwd(project_root)
    try:
        placeholders = parse_run_cwd_template(configured)
    except ValueError as exc:
        return str(exc)
    if placeholders:
        return None
    return literal_run_cwd_error((Path(project_root) / configured).absolute())


def resolve_trace_args(work_dir: Path | str | None = None) -> list[str]:
    """Return project-owned arguments that enable its trace harness."""
    return [str(argument) for argument in (_sim_config(work_dir).get("trace_args") or [])]


def resolve_trace_files(work_dir: Path | str | None = None) -> list[str]:
    """Return declared trace artifact paths or globs in search order."""
    return [str(path) for path in (_sim_config(work_dir).get("trace_files") or [])]


def resolve_pre_sim_commands(work_dir: Path | str | None = None) -> list[str]:
    """Return Project-owned shell lines run before each Simulation work unit.

    This is the only reader of ``[flows.sim].pre_run_commands`` (ADR 0039), a
    per-test non-RTL build step such as compiling a firmware image.  An unset
    knob yields ``[]`` and a list of strings is returned unchanged.

    Raises:
        BoundaryError: The value is anything else (a bare string, a table, a
            number, or a list with a non-string entry).  The message is the
            shared validator's, so run time and Doctor agree and no command runs.
    """
    return flow_knobs.pre_run_commands("sim", _sim_config(work_dir))


def resolve_pre_sim_build_access(work_dir: Path | str | None = None) -> str:
    """Return the workload-identifying Pre-Sim build-access contract.

    ``immutable`` (default) runs Pre-Sim Commands after the build and checks they
    did not change build inputs; a hook that cannot start or does change them is
    an integrity error (exit 2). ``legacy-per-test`` runs them before a private
    per-test build; native coverage refuses it. A hook that fails or times out
    becomes that test's ``elab_error`` and can never produce a pass.
    ``TargetHandle.project_root`` stays authoritative: registry fields and
    ``[flows.sim]`` load from each run's own checkout, so a baseline checkout is
    judged by its own configuration.
    """
    value = _sim_config(work_dir).get("pre_sim_build_access", "immutable")
    if value not in {"immutable", "legacy-per-test"}:
        raise ValueError(
            "[flows.sim].pre_sim_build_access must be 'immutable' or 'legacy-per-test'"
        )
    return str(value)


def resolve_pre_sim_concurrency(work_dir: Path | str | None = None) -> str:
    """Return how Pre-Sim Command firings take turns.

    ``per-target`` (default) lets one firing of a Target run at a time; ``per-test`` lets
    firings of different Tests overlap.

    Raises:
        BoundaryError: The configured value is not a valid mode.
    """
    return flow_knobs.pre_sim_concurrency("sim", _sim_config(work_dir))


def resolve_max_rundir_bytes(work_dir: Path | str | None = None) -> int:
    """Return the maximum growth allowed for one simulator run directory."""
    value = _sim_config(work_dir).get("max_rundir_bytes", DEFAULT_MAX_RUNDIR_BYTES)
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return DEFAULT_MAX_RUNDIR_BYTES


def resolve_sim_timeout_ms(work_dir: Path | str | None = None) -> int:
    """Return the Project-owned default simulator timeout in milliseconds."""
    path = Path(work_dir) if work_dir is not None else None
    return resolve_timeout_ms("sim", path, None)


def resolve_sim_build_timeout_ms(work_dir: Path | str | None = None) -> int:
    """Return the Project-owned simulator-image build timeout in milliseconds."""
    configured = flow_knobs.timeout_ms("sim", _sim_config(work_dir), "build_timeout_ms")
    return DEFAULT_SIM_BUILD_TIMEOUT_MS if configured is None else configured


def resolve_sim_trace_convert_timeout_ms(work_dir: Path | str | None = None) -> int:
    """Return the Project-owned post-run trace conversion budget in milliseconds."""
    configured = flow_knobs.timeout_ms("sim", _sim_config(work_dir), "trace_convert_timeout_ms")
    return DEFAULT_SIM_TRACE_CONVERT_TIMEOUT_MS if configured is None else configured


_CACHE_SIZE_RE = re.compile(r"[1-9][0-9]*(?:M|G|Mi|Gi)")


def resolve_compiler_cache_settings(work_dir: Path | str | None = None) -> tuple[bool, str]:
    """Return ``(enabled, max_size)`` from ``[flows.sim.compiler_cache]``."""
    field = "flows.sim.compiler_cache"
    section = require_dict(_sim_config(work_dir).get("compiler_cache", {}), field=field)
    enabled = require_bool(section, "enabled", default=True, field=f"{field}.enabled")
    max_size = require_str_value(section.get("max_size", "5G"), field=f"{field}.max_size")
    if not _CACHE_SIZE_RE.fullmatch(max_size):
        raise BoundaryError(
            f"{field}.max_size must be a positive integer with suffix M, G, Mi, or Gi "
            f"(for example 5G), got {max_size!r}"
        )
    return enabled, max_size


def resolve_sim_time_grace_s(work_dir: Path | str | None = None) -> float:
    """Return the frozen-simulator-clock watchdog grace period."""
    from booley.flows.sim.run_guard import DEFAULT_SIM_TIME_GRACE_S

    value = _sim_config(work_dir).get("sim_time_grace_s", DEFAULT_SIM_TIME_GRACE_S)
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return DEFAULT_SIM_TIME_GRACE_S


def _booley_dir_sim_config(work_dir: Path | str | None) -> Mapping[str, Any] | None:
    if work_dir is None:
        return None
    booley_dir = simulation_booley_dir(Path(work_dir))
    if booley_dir is None:
        return None
    config_path = resolve_toml(booley_dir)
    if not config_path.is_file():
        return None
    try:
        with config_path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    flows = data.get("flows")
    return config_section(flows, "sim") if isinstance(flows, Mapping) else {}


def resolve_cycle_sentinels(work_dir: Path | str | None = None) -> list[str]:
    """Return configured Cycle Count record prefixes."""
    sim = _booley_dir_sim_config(work_dir)
    if sim is None:
        sim = _sim_config(work_dir)
    return [value for value in as_str_list(sim.get("cycle_sentinels")) if value]


def resolve_sim_sentinels(work_dir: Path | str | None = None) -> tuple[list[str], list[str]]:
    """Return project-defined passing and failing simulator-output markers."""
    sim = _sim_config(work_dir)
    passes = [str(s) for s in (sim.get("pass_sentinels") or [])]
    fails = [str(s) for s in (sim.get("fail_sentinels") or [])]
    return passes, fails
