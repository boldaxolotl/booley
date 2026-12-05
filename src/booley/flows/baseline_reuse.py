"""Stored Measurement Run baseline reuse for ``synth`` and ``fpga`` Flows (ADR 0092, #6606).

All eligibility, export-equivalence, confinement, and Stealth self-comparison
checks run in-process against Git trees without creating a baseline worktree.
Any mismatch, ambiguity, or unreadable artifact fails closed to ``None``, so
the caller falls back cleanly to a fresh baseline worktree run.

Note on residual risk: external data-file parameters passed to tool-bundled
vendor IP primitives (such as Vivado ``xpm_memory_sprom`` ``.MEMORY_INIT_FILE``)
are accepted residual risk under ADR 0092's trust model.
"""

from __future__ import annotations

import configparser
import copy
import dataclasses
import hashlib
import logging
import os
import posixpath
import re
import tomllib
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Generic, Literal, TypeVar

import yaml
from fusesoc.capi2 import exprs as capi2_exprs
from fusesoc.utils import yaml_read as fusesoc_yaml_read

from booley.core.booley_dir import BOOLEY_DIR_NAME, main_booley_dir_of
from booley.evidence.acceptance import PairedProjectBaseline
from booley.evidence.measurement_runs import (
    MeasurementStoreError,
    RulesNotVersionedError,
    collect_toolchain_fingerprint,
    latest_completed_measurement,
    resolve_measurement_key,
    toolchain_matches,
)
from booley.evidence.recipe import recipe_snapshot_fingerprint
from booley.flows.baseline_worktree import (
    BaselineWorktreeError,
    git_short_sha,
    resolve_baseline_commit,
    resolve_paired_booley_commit,
)
from booley.flows.constraint_grammar import tcl_decline_reason, xdc_decline_reason
from booley.flows.implementation_comparison import TargetPairPlan
from booley.flows.implementation_report import validate_implementation_baseline
from booley.flows.request import FlowRequest
from booley.flows.source_fingerprint import compute_source_fingerprint
from booley.fusesoc.fusesoc_registry import FuseSocError, discover_cores
from booley.fusesoc.stealth_cores import (
    native_cores_ignored,
    stealth_core_root,
    stealth_cores_enabled,
)
from booley.runtime.booley_dir import resolve_checkout_booley_dir
from booley.runtime.commit_export import (
    CHECKOUT_ATTRIBUTES,
    pinned_attributes,
    versioned_booley_dir,
)
from booley.runtime.execution_identity import IdentityError
from booley.runtime.pinned_history import FileCommitError, raw_git, tree_rows
from booley.runtime.worktree_snapshot import snapshot_entries

logger = logging.getLogger(__name__)
MetricsT = TypeVar("MetricsT")

_REUSABLE_VERDICTS = frozenset({"met", "unmet", "tracked"})
_HOOK_CANDIDATES = ("hooks/post-setup.sh", "hooks/post-setup.py", "hooks/post-setup")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_HDL_SUFFIXES = frozenset({".sv", ".v", ".svh", ".vh"})
_VHDL_SUFFIXES = frozenset({".vhd", ".vhdl"})
_COMMENT_OR_STR_RE = re.compile(
    r'"(?:\\(?:\r?\n|.)|[^"\\\r\n])*"|\\[^\s]+|/\*[\s\S]*?\*/|//[^\r\n]*'
)
_INCLUDE_RE = re.compile(r"`include\b([^\r\n]*)")
_QUOTED_INCLUDE_RE = re.compile(r'^[ \t]+"([^"\r\n]*)"[ \t]*$')
_FORBIDDEN_SYS_IO_RE = re.compile(
    r"(?i)\$(?:fopen|fread|fscanf|fgets|fgetc|ungetc|fseek|ftell|rewind|feof|ferror)\b"
)
_READMEM_RE = re.compile(r"(?i)\$readmem[hb]\b")
_READMEM_LITERAL_RE = re.compile(r'^\(\s*"([^"\r\n]+)"\s*,')
_VHDL_COMMENT_OR_STR_RE = re.compile(
    r"'[^'\r\n]'|\"(?:\"\"|[^\"\r\n])*\"|\\(?:\\\\|[^\\\r\n])+\\|/\*[\s\S]*?\*/|--[^\r\n]*"
)
_VHDL_FILE_RE = re.compile(r"(?i)\bfile_open\b|\bfile\b[^;]*\bis\b")
_MAX_HDL_VISITS = 4096
_STEALTH_ERRORS = (
    OSError,
    RuntimeError,
    ValueError,
    KeyError,
    TypeError,
    FileCommitError,
    FuseSocError,
    tomllib.TOMLDecodeError,
)
_FALLBACK_ERRORS = (ValueError, KeyError, TypeError, OverflowError, RecursionError)

UNSCRUBBED_ENV_EXACT: frozenset[str] = frozenset(
    {
        "BASH_ENV",
        "ENV",
        "CDPATH",
        "SHELLOPTS",
        "BASHOPTS",
        "GLOBIGNORE",
        "POSIXLY_CORRECT",
        "IFS",
        "FPATH",
        "ZDOTDIR",
        "SHINIT",
        "FUSESOC_CORES",
        "MAKEFLAGS",
        "MAKEFILES",
        "GNUMAKEFLAGS",
        "MFLAGS",
        "MAKELEVEL",
        "MAKEOVERRIDES",
        "GLIBC_TUNABLES",
        "GCONV_PATH",
        "LOCPATH",
        "MALLOC_CHECK_",
        "MALLOC_PERTURB_",
        "ENABLE_GPU",
        "ENABLE_EXTRA_DPL",
        "REPORTS_DIR",
        "BUILD_WORKSPACE_DIRECTORY",
        "MYVIVADO",
        "XILINX",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "PYTHONUSERBASE",
        "PYTHONPLATLIBDIR",
        "PYTHONWARNINGS",
        "PYTHONOPT",
        "QT_PLUGIN_PATH",
        "QT_QPA_PLATFORM_PLUGIN_PATH",
    }
)
UNSCRUBBED_ENV_PREFIXES: tuple[str, ...] = (
    "BASH_FUNC_",
    "LD_",
    "DYLD_",
    "MALLOC_",
    "FUSESOC_",
    "EDALIZE_",
    "TCL",
    "TK_",
    "OPENROAD",
    "OR_",
    "RSZ_",
    "GPL_",
    "KOKKOS_",
    "OMP_",
    "YOSYS_",
    "SV2V_",
    "SLANG_",
    "XILINX_",
    "XIL_",
    "VIVADO_",
    "RDI_",
    "_RDI_",
    "HDI_",
)
_BOOLEY_SOURCE_ROOT = Path(__file__).resolve().parents[2]
_SANDBOX_DEFAULT_PYTHONUSERBASE = "/home/agent/.local"
_FLOW_REQUEST_FIELDS = frozenset(f.name for f in dataclasses.fields(FlowRequest)) | {
    "baseline",
    "no_cache",
}


@dataclass(frozen=True)
class ReusedBaseline(Generic[MetricsT]):
    """Validated baseline metrics reconstructed from a stored Measurement Run."""

    run_id: str
    full_sha: str
    short_sha: str
    metrics_by_candidate: dict[str, MetricsT]
    self_compare_warning: str | None = None
    toolchain_verified: bool = True

    def planning_disclosure(self) -> str:
        """Return the planning disclosure line for this reused or candidate baseline."""
        if self.toolchain_verified:
            return (
                f"Baseline reused from Measurement Run {self.run_id} ({self.short_sha}); "
                "no baseline worktree or EDA execution planned."
            )
        return (
            f"Baseline reuse candidate: Measurement Run {self.run_id} ({self.short_sha}); "
            "toolchain match verified at execution (no baseline worktree planned)."
        )


def self_compare_warning_text(verb: str) -> str:
    """Shared self-comparison warning message for both fresh and reused baselines."""
    return (
        f"baseline and current {verb} byte-identical RTL with an unchanged "
        "Target recipe -- the reported delta is a no-op self-comparison, not a "
        "real regression check. Compare against a ref whose RTL or Target recipe "
        "differs before trusting a +0.0% delta."
    )


def has_cli_flow_overrides(request: Any, request_type: type[Any]) -> bool:
    """Return True if *request* sets any Flow-specific CLI override away from its default."""
    for field in dataclasses.fields(request_type):
        if not field.init or field.name in _FLOW_REQUEST_FIELDS:
            continue
        default = (
            field.default_factory()
            if field.default_factory is not dataclasses.MISSING
            else field.default
        )
        if getattr(request, field.name, default) != default:
            return True
    return False


def _is_unsafe_path_token(raw: str) -> bool:
    return (
        not raw
        or "\x00" in raw
        or "$" in raw
        or "\\" in raw
        or raw.startswith(("/", "~"))
        or _WIN_DRIVE_RE.match(raw) is not None
        or PurePosixPath(raw).is_absolute()
    )


def _is_unsafe_vlogdefine_value(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    return "$" in value or "`" in value or "include" in value.casefold()


def _is_unsafe_file_param_value(value: Any) -> bool:
    if value is None:
        return False
    return (
        not isinstance(value, str)
        or _is_unsafe_path_token(value)
        or ".." in PurePosixPath(value).parts
    )


def _validate_snapshot_parameters(raw_params: Any) -> bool:
    if not isinstance(raw_params, Mapping):
        return False
    for name, spec in raw_params.items():
        if not isinstance(name, str) or not isinstance(spec, Mapping):
            return False
        paramtype = str(spec.get("paramtype", "")).casefold()
        datatype = str(spec.get("datatype", "")).casefold()
        default = spec.get("default")
        if (paramtype == "vlogdefine" and _is_unsafe_vlogdefine_value(default)) or (
            datatype == "file" and _is_unsafe_file_param_value(default)
        ):
            return False
    return True


def _validate_snapshot_constraints(raw_constraints: Any, *, require_constraints: bool) -> bool:
    if not isinstance(raw_constraints, list) or (require_constraints and not raw_constraints):
        return False
    return all(
        isinstance(item, Mapping)
        and set(item.keys()) == {"core", "sha256"}
        and isinstance(item["core"], str)
        and bool(item["core"])
        and isinstance(item["sha256"], str)
        and bool(item["sha256"])
        for item in raw_constraints
    )


def snapshot_matches_common(
    payload: Mapping[str, Any],
    plan: TargetPairPlan,
    *,
    flow: str,
    allowed_schemas: frozenset[int],
    required_keys: frozenset[str],
    optional_keys: frozenset[str] = frozenset(),
    require_constraints: bool,
) -> Mapping[str, Any] | None:
    """Validate common recipe-snapshot integrity and return the snapshot, or ``None``."""
    recipe = payload.get("recipe")
    if not isinstance(recipe, Mapping):
        return None
    stored_fp, snapshot = recipe.get("fingerprint"), recipe.get("snapshot")
    if not isinstance(stored_fp, str) or not stored_fp or not isinstance(snapshot, Mapping):
        return None
    keys = set(snapshot.keys())
    schema, toplevel = snapshot.get("schema"), snapshot.get("toplevel")
    header_ok = (
        required_keys <= keys <= (required_keys | optional_keys)
        and type(schema) is int
        and schema in allowed_schemas
        and snapshot.get("flow") == flow
        and snapshot.get("vlnv") == plan.baseline.vlnv
        and snapshot.get("target") == plan.baseline.selector
        and isinstance(toplevel, str)
        and bool(toplevel)
    )
    if not header_ok or not _validate_snapshot_parameters(snapshot.get("parameters")):
        return None
    if not _validate_snapshot_constraints(
        snapshot.get("constraints"), require_constraints=require_constraints
    ):
        return None
    return snapshot if recipe_snapshot_fingerprint(snapshot) == stored_fp else None


def _pythonpath_is_booley_only(value: str) -> bool:
    entries = value.split(os.pathsep)
    if not entries or any(not part for part in entries):
        return False
    try:
        return all(Path(part).resolve() == _BOOLEY_SOURCE_ROOT for part in entries)
    except OSError:
        return False


def _caller_env_is_clean() -> bool:
    in_sandbox = os.environ.get("BOOLEY_CONTAINER") == "1"
    for name, value in os.environ.items():
        if name in {"IFS", "POSIXLY_CORRECT"} or name.startswith("BASH_FUNC_"):
            return False
        if not value:
            continue
        if name == "PYTHONPATH" and _pythonpath_is_booley_only(value):
            continue
        if name == "PYTHONUSERBASE" and in_sandbox and value == _SANDBOX_DEFAULT_PYTHONUSERBASE:
            continue
        if name in UNSCRUBBED_ENV_EXACT or name.startswith(UNSCRUBBED_ENV_PREFIXES):
            return False
    return True


def _walk_vivado_dir_is_clean(vivado_dir: Path) -> bool:
    had_error = False

    def on_error(_exc: OSError) -> None:
        nonlocal had_error
        had_error = True

    for dirpath, dirnames, filenames in os.walk(vivado_dir, followlinks=False, onerror=on_error):
        root = Path(dirpath)
        if had_error or any(
            (root / n).is_symlink() or n.casefold().endswith(".tcl")
            for n in (*dirnames, *filenames)
        ):
            return False
    return not had_error


def _vivado_home_is_clean() -> bool:
    try:
        xilinx_dir = Path.home() / ".Xilinx"
        vivado_dir = xilinx_dir / "Vivado"
        if xilinx_dir.is_symlink() or vivado_dir.is_symlink():
            return False
        if not vivado_dir.exists():
            return True
        return vivado_dir.is_dir() and _walk_vivado_dir_is_clean(vivado_dir)
    except (OSError, RuntimeError):
        return False


def _fusesoc_conf_is_empty(content: str) -> bool:
    cp = configparser.ConfigParser(default_section="main", interpolation=None)
    try:
        cp.read_string(content)
    except (configparser.Error, ValueError):
        return False
    return not cp.sections() and not cp.defaults()


def _host_fusesoc_configs_clean() -> bool:
    try:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        user_conf = (Path(xdg) if xdg else Path.home() / ".config") / "fusesoc" / "fusesoc.conf"
        sys_conf = Path("/etc/fusesoc/fusesoc.conf")
        if user_conf.is_symlink() or user_conf.exists() or sys_conf.is_symlink():
            return False
        if sys_conf.exists() and not _fusesoc_conf_is_empty(sys_conf.read_text(encoding="utf-8")):
            return False
    except (OSError, RuntimeError, UnicodeDecodeError):
        return False
    return True


def _fusesoc_configs_are_clean(project_root: Path, full_sha: str) -> bool:
    if not _host_fusesoc_configs_clean():
        return False
    try:
        meta = tree_rows(project_root, full_sha).get(b"fusesoc.conf")
        if meta is None:
            return True
        if meta.startswith(b"120000 "):
            return False
        text = raw_git(project_root, "cat-file", "blob", f"{full_sha}:fusesoc.conf").decode(
            "utf-8"
        )
    except (FileCommitError, UnicodeDecodeError):
        return False
    return _fusesoc_conf_is_empty(text)


def _untracked_root_fusesoc_ignore_present(project_root: Path, full_sha: str) -> bool:
    if not (project_root / "FUSESOC_IGNORE").is_file():
        return False
    try:
        raw_git(project_root, "cat-file", "-e", f"{full_sha}:FUSESOC_IGNORE")
    except FileCommitError:
        return True
    return False


def _rows_have_hook_or_guard_symlink(
    rows: Mapping[bytes, bytes], prefix: str, symlink_guards: tuple[bytes, ...]
) -> bool:
    return any(rows.get(guard, b"").startswith(b"120000 ") for guard in symlink_guards) or any(
        f"{prefix}{candidate}".encode() in rows for candidate in _HOOK_CANDIDATES
    )


def _booley_hooks_are_clean(project_root: Path, full_sha: str, booley_commit: str | None) -> bool:
    try:
        main_rows = tree_rows(project_root, full_sha)
        if _rows_have_hook_or_guard_symlink(
            main_rows,
            f"{BOOLEY_DIR_NAME}/",
            (BOOLEY_DIR_NAME.encode(), f"{BOOLEY_DIR_NAME}/hooks".encode()),
        ):
            return False
        if booley_commit is None:
            return True
        bd_repo = versioned_booley_dir(project_root)
        if bd_repo is None:
            return False
        bd_rows = tree_rows(bd_repo, booley_commit)
        return not _rows_have_hook_or_guard_symlink(bd_rows, "", (b"hooks",))
    except FileCommitError:
        return False


def _walk_snapshot_dir_has_additions(entry: Path, src: Path, committed: set[str]) -> bool:
    had_error = False

    def on_error(_exc: OSError) -> None:
        nonlocal had_error
        had_error = True

    for dirpath, dirnames, filenames in os.walk(entry, followlinks=False, onerror=on_error):
        if had_error:
            return True
        dirnames[:] = [d for d in dirnames if d not in {".git", ".venv", "__pycache__"}]
        base = Path(dirpath)
        for name in (*dirnames, *filenames):
            child = base / name
            if (child.is_symlink() or not child.is_dir()) and (
                child.relative_to(src).as_posix() not in committed
            ):
                return True
    return had_error


def _live_snapshot_has_additions(project_root: Path, full_sha: str) -> bool:
    try:
        src = resolve_checkout_booley_dir(project_root)
        copied, _named = snapshot_entries(src)
        rows = tree_rows(project_root, full_sha)
    except (OSError, FileCommitError):
        return True
    committed = {
        name.decode("utf-8", "surrogateescape").removeprefix(f"{BOOLEY_DIR_NAME}/")
        for name in rows
        if name.startswith(f"{BOOLEY_DIR_NAME}/".encode())
    }
    for rel in copied:
        if rel == ".managed" or rel.startswith(".managed/"):
            continue
        entry = src / rel
        if entry.is_symlink() or not entry.is_dir():
            if rel not in committed:
                return True
            continue
        if _walk_snapshot_dir_has_additions(entry, src, committed):
            return True
    return False


def _versioned_booley_has_gitlink(project_root: Path, booley_commit: str) -> bool:
    bd_repo = versioned_booley_dir(project_root)
    if bd_repo is None:
        return True
    try:
        rows = tree_rows(bd_repo, booley_commit)
    except FileCommitError:
        return True
    return any(meta.startswith(b"160000 ") for meta in rows.values())


@dataclass(frozen=True)
class _TreeEntry:
    repo: Path
    oid: str
    mode: bytes


def _extract_confined_symlinks(entries: Mapping[str, _TreeEntry]) -> dict[str, str] | None:
    symlinks: dict[str, str] = {}
    for rel, ent in entries.items():
        if ent.mode != b"120000":
            continue
        try:
            target = raw_git(ent.repo, "cat-file", "blob", ent.oid).decode("utf-8")
        except (FileCommitError, UnicodeDecodeError):
            return None
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(rel), target))
        if _is_unsafe_path_token(target) or resolved == ".." or resolved.startswith("../"):
            return None
        symlinks[rel] = target
    return symlinks


class _BaselineTree:
    """In-process virtual index of the baseline export across repo, .booley, and submodules."""

    def __init__(self, entries: dict[str, _TreeEntry], symlinks: dict[str, str]) -> None:
        self.entries = entries
        self.symlinks = symlinks
        self._blob_cache: dict[tuple[Path, str], bytes] = {}
        self.stealth_enabled = self._read_stealth_enabled()

    @classmethod
    def build(
        cls, project_root: Path, full_sha: str, booley_commit: str | None
    ) -> _BaselineTree | None:
        entries: dict[str, _TreeEntry] = {}
        if not cls._index_commit(project_root, full_sha, "", entries, depth=0):
            return None
        if booley_commit is not None and not cls._overlay_versioned_booley(
            project_root, booley_commit, entries
        ):
            return None
        symlinks = _extract_confined_symlinks(entries)
        if symlinks is None:
            return None
        tree = cls(entries, symlinks)
        return tree if tree._booley_symlinks_valid() else None

    @classmethod
    def _overlay_versioned_booley(
        cls, project_root: Path, booley_commit: str, entries: dict[str, _TreeEntry]
    ) -> bool:
        bd_repo = versioned_booley_dir(project_root)
        if bd_repo is None or BOOLEY_DIR_NAME in entries:
            return False
        return cls._index_commit(bd_repo, booley_commit, BOOLEY_DIR_NAME, entries, depth=0)

    @classmethod
    def _index_commit(
        cls, repo: Path, commit: str, prefix: str, entries: dict[str, _TreeEntry], *, depth: int
    ) -> bool:
        if depth > 16:
            return False
        try:
            rows = tree_rows(repo, commit)
        except FileCommitError:
            return False
        for raw_name, meta in rows.items():
            try:
                rel = raw_name.decode("utf-8")
            except UnicodeDecodeError:
                return False
            parts = meta.split(b" ")
            if len(parts) != 3:
                return False
            mode, kind, oid = parts[0], parts[1], parts[2].decode("ascii")
            full_rel = f"{prefix}/{rel}" if prefix else rel
            if kind == b"commit":
                sub_repo = repo / rel
                if not sub_repo.is_dir() or not cls._index_commit(
                    sub_repo, oid, full_rel, entries, depth=depth + 1
                ):
                    return False
            else:
                entries[full_rel] = _TreeEntry(repo=repo, oid=oid, mode=mode)
        return True

    def read_oid(self, entry: _TreeEntry) -> bytes | None:
        key = (entry.repo, entry.oid)
        if key not in self._blob_cache:
            try:
                self._blob_cache[key] = raw_git(entry.repo, "cat-file", "blob", entry.oid)
            except FileCommitError:
                return None
        return self._blob_cache[key]

    def resolve_path(self, rel_path: str, *, allow_root: bool = False) -> str | None:
        """Resolve *rel_path* through confined in-tree symlinks (POSIX order, bounded depth 40)."""
        if _is_unsafe_path_token(rel_path):
            return None
        pending: deque[str] = deque(rel_path.split("/"))
        resolved: list[str] = []
        expansions = 0
        while pending:
            part = pending.popleft()
            if part in ("", "."):
                continue
            if part == "..":
                if not resolved:
                    return None
                resolved.pop()
                continue
            candidate = "/".join((*resolved, part)) if resolved else part
            target = self.symlinks.get(candidate)
            if target is not None:
                expansions += 1
                if expansions > 40 or _is_unsafe_path_token(target):
                    return None
                pending.extendleft(reversed(target.split("/")))
            else:
                resolved.append(part)
        if resolved:
            return "/".join(resolved)
        return "." if allow_root else None

    def resolve_regular_blob(self, rel_path: str) -> tuple[str, bytes] | None:
        """Resolve *rel_path* to ``(canonical_rel, regular_blob_bytes)``, or ``None``."""
        canonical = self.resolve_path(rel_path)
        if canonical is None:
            return None
        entry = self.entries.get(canonical)
        if entry is None or entry.mode not in (b"100644", b"100755"):
            return None
        data = self.read_oid(entry)
        return (canonical, data) if data is not None else None

    def _booley_symlinks_valid(self) -> bool:
        for rel, target in self.symlinks.items():
            resolved = self.resolve_path(rel, allow_root=True)
            if resolved is None:
                return False
            if not rel.startswith(f"{BOOLEY_DIR_NAME}/"):
                continue
            lexical = posixpath.normpath(posixpath.join(posixpath.dirname(rel), target))
            if self.resolve_path(lexical, allow_root=True) != resolved:
                return False
            if resolved == "." or resolved.startswith(f"{BOOLEY_DIR_NAME}/.runtime/"):
                return False
            if resolved not in self.entries and not any(
                k.startswith(f"{resolved}/") for k in self.entries
            ):
                return False
        return True

    def _read_stealth_enabled(self) -> bool:
        blob = self.resolve_regular_blob(f"{BOOLEY_DIR_NAME}/booley.toml")
        if blob is None:
            return False
        try:
            parsed = tomllib.loads(blob[1].decode("utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError):
            return False
        stealth = parsed.get("stealth")
        return isinstance(stealth, dict) and stealth.get("enabled") is True


@dataclass
class _CoreScanLists:
    hdl_seeds: list[tuple[str, str]]
    vhdl_paths: list[str]
    constraint_paths: list[str]
    include_dirs: set[str]


def _expand_capi2_expr(raw: str) -> list[str] | None:
    try:
        parsed: Any = capi2_exprs.parse(raw)
    except (ValueError, TypeError):
        return None
    out: list[str] = []
    stack: list[Any] = [parsed]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, tuple) and len(item) == 3:
            stack.append(item[2])
        elif isinstance(item, list):
            stack.extend(reversed(item))
    return out


def _merge_append_keys(mapping: dict[Any, Any], allowed_appends: frozenset[str]) -> bool:
    for key in list(mapping.keys()):
        if not isinstance(key, str):
            return False
        if not key.endswith("_append"):
            continue
        if key not in allowed_appends:
            return False
        base = key.removesuffix("_append")
        extra, existing = mapping.pop(key), mapping.get(base, [])
        if not isinstance(extra, list) or not isinstance(existing, list):
            return False
        mapping[base] = [*existing, *extra]
    return True


def _normalize_targets(targets: Any) -> bool:
    if targets is None:
        return True
    if not isinstance(targets, dict):
        return False
    target_appends = frozenset(
        {"filesets_append", "filters_append", "parameters_append", "vpi_append", "generate_append"}
    )
    hook_appends = frozenset(
        {"pre_build_append", "post_build_append", "pre_run_append", "post_run_append"}
    )
    for tgt in targets.values():
        if not isinstance(tgt, dict) or not _merge_append_keys(tgt, target_appends):
            return False
        hooks = tgt.get("hooks")
        if hooks is not None and (
            not isinstance(hooks, dict) or not _merge_append_keys(hooks, hook_appends)
        ):
            return False
    return True


def _normalize_core_doc(doc: dict[Any, Any]) -> bool:
    if any(not isinstance(k, str) or k.endswith("_append") for k in doc):
        return False
    filesets = doc.get("filesets")
    if filesets is not None:
        if not isinstance(filesets, dict):
            return False
        for fs in filesets.values():
            if not isinstance(fs, dict) or not _merge_append_keys(
                fs, frozenset({"files_append", "depend_append"})
            ):
                return False
    return _normalize_targets(doc.get("targets"))


def _logical_parent_dir(tree: _BaselineTree, rel_path: str) -> str | None:
    parent = posixpath.dirname(rel_path)
    if not parent or parent == ".":
        return ""
    resolved = tree.resolve_path(parent, allow_root=True)
    if resolved is None:
        return None
    return "" if resolved == "." else resolved


def _check_confined_relpath(tree: _BaselineTree, base_dir: str, raw_path: str) -> str | None:
    if _is_unsafe_path_token(raw_path):
        return None
    joined = f"{base_dir}/{raw_path}" if base_dir and base_dir != "." else raw_path
    return tree.resolve_path(joined, allow_root=True)


def _parse_fileset_entry(entry: Any) -> tuple[str, Mapping[str, Any]] | None:
    if isinstance(entry, str):
        return entry, {}
    if isinstance(entry, Mapping) and len(entry) == 1:
        raw_expr, attrs = next(iter(entry.items()))
        if isinstance(raw_expr, str) and isinstance(attrs, Mapping):
            return raw_expr, attrs
    return None


def _record_fileset_candidate(
    rel: str,
    *,
    logical_parent: str,
    attrs: Mapping[str, Any],
    ft: str,
    target_constraint_ft: str,
    lists: _CoreScanLists,
) -> None:
    is_include = bool(attrs.get("is_include_file"))
    if is_include:
        lists.include_dirs.add(logical_parent)
        lists.include_dirs.add(posixpath.dirname(rel))
    if is_include or ft.startswith(("verilogsource", "systemverilogsource")):
        lists.hdl_seeds.append((logical_parent, rel))
    if ft.startswith("vhdlsource"):
        lists.vhdl_paths.append(rel)
    if ft == target_constraint_ft:
        lists.constraint_paths.append(rel)


def _inspect_fileset_entry_attrs(
    tree: _BaselineTree, attrs: Mapping[str, Any], *, base_dir: str, lists: _CoreScanLists
) -> bool:
    inc_path = attrs.get("include_path")
    if inc_path is not None:
        if (
            not isinstance(inc_path, str)
            or (r := _check_confined_relpath(tree, base_dir, inc_path)) is None
        ):
            return False
        lists.include_dirs.add("" if r == "." else r)
    copyto = attrs.get("copyto")
    return copyto is None or not _is_unsafe_file_param_value(copyto)


def _inspect_fileset_entry(
    tree: _BaselineTree,
    entry: Any,
    *,
    base_dir: str,
    fs_ft: str,
    target_constraint_ft: str,
    lists: _CoreScanLists,
) -> bool:
    parsed = _parse_fileset_entry(entry)
    if parsed is None:
        return False
    raw_expr, attrs = parsed
    ft = str(attrs.get("file_type", fs_ft)).casefold()
    if ft == "tclsource" or not _inspect_fileset_entry_attrs(
        tree, attrs, base_dir=base_dir, lists=lists
    ):
        return False
    expanded = _expand_capi2_expr(raw_expr)
    if expanded is None:
        return False
    for cand in expanded:
        rel = _check_confined_relpath(tree, base_dir, cand)
        joined = f"{base_dir}/{cand}" if base_dir and base_dir != "." else cand
        logical_parent = _logical_parent_dir(tree, joined) if rel is not None else None
        if rel is None or logical_parent is None:
            return False
        _record_fileset_candidate(
            rel,
            logical_parent=logical_parent,
            attrs=attrs,
            ft=ft,
            target_constraint_ft=target_constraint_ft,
            lists=lists,
        )
    return True


def _inspect_one_fileset(
    tree: _BaselineTree,
    fs: Any,
    *,
    base_dir: str,
    target_constraint_ft: str,
    lists: _CoreScanLists,
) -> bool:
    if not isinstance(fs, Mapping):
        return False
    fs_ft = str(fs.get("file_type", "")).casefold()
    fs_inc, files = fs.get("include_path"), fs.get("files", [])
    if fs_ft == "tclsource" or not isinstance(files, list):
        return False
    if fs_inc is not None:
        if (
            not isinstance(fs_inc, str)
            or (rel := _check_confined_relpath(tree, base_dir, fs_inc)) is None
        ):
            return False
        lists.include_dirs.add(rel)
    return all(
        _inspect_fileset_entry(
            tree,
            entry,
            base_dir=base_dir,
            fs_ft=fs_ft,
            target_constraint_ft=target_constraint_ft,
            lists=lists,
        )
        for entry in files
    )


def _inspect_core_filesets(
    tree: _BaselineTree, core_rel: str, doc: Mapping[str, Any], *, flow: str, lists: _CoreScanLists
) -> bool:
    filesets = doc.get("filesets")
    if filesets is None:
        return True
    if not isinstance(filesets, Mapping):
        return False
    base_dir = (
        ""
        if (tree.stealth_enabled and core_rel.startswith(f"{BOOLEY_DIR_NAME}/cores/"))
        else posixpath.dirname(core_rel)
    )
    target_constraint_ft = "sdc" if flow == "synth" else "xdc"
    return all(
        _inspect_one_fileset(
            tree, fs, base_dir=base_dir, target_constraint_ft=target_constraint_ft, lists=lists
        )
        for fs in filesets.values()
    )


def _inspect_target_param_list(tgt_params: Any, declared: Mapping[str, Mapping[str, Any]]) -> bool:
    if tgt_params is None:
        return True
    if not isinstance(tgt_params, list):
        return False
    for item in tgt_params:
        if not isinstance(item, str) or (expanded := _expand_capi2_expr(item)) is None:
            return False
        for expr in expanded:
            if "=" not in expr:
                continue
            pname, pvalue = expr.split("=", 1)
            spec = declared.get(pname)
            if _is_unsafe_vlogdefine_value(pvalue):
                return False
            if (
                spec is None or str(spec.get("datatype", "")).casefold() == "file"
            ) and _is_unsafe_file_param_value(pvalue):
                return False
    return True


def _inspect_core_parameters(doc: Mapping[str, Any]) -> bool:
    params = doc.get("parameters")
    declared: dict[str, Mapping[str, Any]] = {}
    if params is not None:
        if not isinstance(params, Mapping):
            return False
        for name, spec in params.items():
            if not isinstance(name, str) or not isinstance(spec, Mapping):
                return False
            declared[name] = spec
            if (
                str(spec.get("datatype", "")).casefold() == "file"
                and _is_unsafe_file_param_value(spec.get("default"))
            ) or (
                str(spec.get("paramtype", "")).casefold() == "vlogdefine"
                and _is_unsafe_vlogdefine_value(spec.get("default"))
            ):
                return False
    targets = doc.get("targets") or {}
    return all(
        _inspect_target_param_list(tgt.get("parameters"), declared) for tgt in targets.values()
    )


def _inspect_core_file(
    tree: _BaselineTree, core_rel: str, *, flow: str, lists: _CoreScanLists
) -> bool:
    entry = tree.entries.get(core_rel)
    if entry is None or entry.mode == b"120000" or (raw := tree.read_oid(entry)) is None:
        return False
    try:
        doc = fusesoc_yaml_read(raw.decode("utf-8"))
    except (
        UnicodeDecodeError,
        yaml.YAMLError,
        SyntaxError,
        TypeError,
        AttributeError,
        RecursionError,
    ):
        return False
    forbidden_top = ("generators", "generate", "scripts", "provider", "hooks", "filters")
    if (
        not isinstance(doc, dict)
        or not _normalize_core_doc(doc)
        or any(doc.get(k) for k in forbidden_top)
    ):
        return False
    targets = doc.get("targets")
    if targets is not None and (
        not isinstance(targets, dict)
        or any(
            not isinstance(t, dict) or any(t.get(k) for k in ("generate", "hooks", "filters"))
            for t in targets.values()
        )
    ):
        return False
    return _inspect_core_filesets(
        tree, core_rel, doc, flow=flow, lists=lists
    ) and _inspect_core_parameters(doc)


def _strip_hdl_comments(text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if token.startswith(('"', "\\")):
            return token
        return " " if token.startswith("/*") else ""

    return _COMMENT_OR_STR_RE.sub(_replace, text)


def _has_token_paste_outside_strings(text: str) -> bool:
    return "``" in _COMMENT_OR_STR_RE.sub(" ", text)


def _readmem_call_is_confined(tree: _BaselineTree, tail: str) -> bool:
    lit = _READMEM_LITERAL_RE.match(tail)
    if lit is None:
        return False
    rel = lit.group(1)
    return (
        not _is_unsafe_path_token(rel)
        and ".." not in PurePosixPath(rel).parts
        and tree.resolve_regular_blob(rel) is not None
    )


def _check_hdl_file_io(tree: _BaselineTree, stripped: str) -> bool:
    collapsed = re.sub(r"\\\r?\n", "", stripped)
    if _has_token_paste_outside_strings(collapsed) or _FORBIDDEN_SYS_IO_RE.search(collapsed):
        return False
    for line in collapsed.splitlines():
        is_define = line.lstrip().startswith("`define")
        for match in _READMEM_RE.finditer(line):
            if is_define or not _readmem_call_is_confined(tree, line[match.end() :]):
                return False
    return True


def _enqueue_hdl_includes(
    tree: _BaselineTree,
    stripped: str,
    search_bases: set[str],
    visited: set[tuple[str, str]],
    queue: list[tuple[str, str]],
) -> bool:
    for inc in _INCLUDE_RE.finditer(stripped):
        qmatch = _QUOTED_INCLUDE_RE.match(inc.group(1))
        if qmatch is None or _is_unsafe_path_token(inc_path := qmatch.group(1)):
            return False
        for base in (*search_bases, f"{BOOLEY_DIR_NAME}/.runtime/flow/target"):
            raw_cand = f"{base}/{inc_path}" if base and base != "." else inc_path
            if tree.resolve_path(raw_cand, allow_root=True) is None:
                return False
        matched = False
        for base in search_bases:
            cand = f"{base}/{inc_path}" if base and base != "." else inc_path
            target = tree.resolve_regular_blob(cand)
            if target is not None:
                matched = True
                logical_parent = _logical_parent_dir(tree, cand)
                if logical_parent is None:
                    return False
                nxt = (logical_parent, target[0])
                if nxt not in visited:
                    if len(visited) >= _MAX_HDL_VISITS:
                        return False
                    visited.add(nxt)
                    queue.append(nxt)
        if not matched:
            return False
    return True


def _check_hdl_transitive(
    tree: _BaselineTree, seeds: Sequence[tuple[str, str]], include_dirs: set[str]
) -> bool:
    visited: set[tuple[str, str]] = set()
    queue: list[tuple[str, str]] = []
    for logical_parent, seed in seeds:
        resolved = tree.resolve_regular_blob(seed)
        if resolved is None:
            return False
        item = (logical_parent, resolved[0])
        if item not in visited:
            visited.add(item)
            queue.append(item)
    while queue:
        logical_parent, canonical = queue.pop()
        blob = tree.resolve_regular_blob(canonical)
        if blob is None:
            return False
        try:
            stripped = _strip_hdl_comments(blob[1].decode("utf-8"))
        except UnicodeDecodeError:
            return False
        search_bases = {logical_parent, posixpath.dirname(canonical), *include_dirs}
        if not _check_hdl_file_io(tree, stripped) or not _enqueue_hdl_includes(
            tree, stripped, search_bases, visited, queue
        ):
            return False
    return True


def _strip_vhdl_comments(text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if token.startswith(("'", '"', "\\")):
            return token
        return " " if token.startswith("/*") else ""

    return _VHDL_COMMENT_OR_STR_RE.sub(_replace, text)


def _check_vhdl_and_constraints(
    tree: _BaselineTree, flow: str, vhdl_paths: Sequence[str], constraint_paths: Sequence[str]
) -> bool:
    for rel in vhdl_paths:
        blob = tree.resolve_regular_blob(rel)
        if blob is None:
            return False
        try:
            stripped = _strip_vhdl_comments(blob[1].decode("utf-8"))
        except UnicodeDecodeError:
            return False
        if _VHDL_FILE_RE.search(stripped) is not None:
            return False
    decline = tcl_decline_reason if flow == "synth" else xdc_decline_reason
    return all(
        (blob := tree.resolve_regular_blob(rel)) is not None and decline(blob[1]) is None
        for rel in constraint_paths
    )


def _baseline_trees_are_eligible(
    flow: str, project_root: Path, full_sha: str, booley_commit: str | None
) -> bool:
    tree = _BaselineTree.build(project_root, full_sha, booley_commit)
    if tree is None:
        return False
    lists = _CoreScanLists(hdl_seeds=[], vhdl_paths=[], constraint_paths=[], include_dirs=set())
    constraint_suffix = ".sdc" if flow == "synth" else ".xdc"
    for rel in sorted(tree.entries):
        lower = rel.casefold()
        if lower.endswith(".core"):
            if not _inspect_core_file(tree, rel, flow=flow, lists=lists):
                return False
        elif PurePosixPath(lower).suffix in _HDL_SUFFIXES:
            logical_parent = _logical_parent_dir(tree, rel)
            if logical_parent is None:
                return False
            lists.hdl_seeds.append((logical_parent, rel))
        elif PurePosixPath(lower).suffix in _VHDL_SUFFIXES:
            lists.vhdl_paths.append(rel)
        elif lower.endswith(constraint_suffix):
            lists.constraint_paths.append(rel)
    return _check_hdl_transitive(
        tree, lists.hdl_seeds, lists.include_dirs
    ) and _check_vhdl_and_constraints(tree, flow, lists.vhdl_paths, lists.constraint_paths)


def _baseline_export_matches_measurement(
    flow: str, project_root: Path, full_sha: str, booley_commit: str | None
) -> bool:
    env_ok = (
        _caller_env_is_clean()
        and (flow != "fpga" or _vivado_home_is_clean())
        and _fusesoc_configs_are_clean(project_root, full_sha)
        and not _untracked_root_fusesoc_ignore_present(project_root, full_sha)
        and _booley_hooks_are_clean(project_root, full_sha, booley_commit)
    )
    if not env_ok:
        return False
    if booley_commit is None and _live_snapshot_has_additions(project_root, full_sha):
        return False
    if booley_commit is not None and _versioned_booley_has_gitlink(project_root, booley_commit):
        return False
    return _baseline_trees_are_eligible(flow, project_root, full_sha, booley_commit)


def _has_active_checkout_attrs(
    repo: Path, commit: str, rows: Mapping[bytes, bytes], paths: Sequence[str]
) -> bool:
    if not paths or not any(
        name == b".gitattributes" or name.endswith(b"/.gitattributes") for name in rows
    ):
        return False
    attrs = pinned_attributes(repo, commit, [p.encode("utf-8") for p in paths])
    return any(
        per_file.get(a, "unspecified") not in ("unspecified", "unset")
        for per_file in attrs.values()
        for a in CHECKOUT_ATTRIBUTES
    )


def _live_symlinks_match_baseline(
    project_root: Path, baseline_links: Mapping[str, str], checked_paths: Sequence[str]
) -> bool:
    for rel, target in baseline_links.items():
        live = project_root / rel
        if not live.is_symlink():
            return False
        try:
            if str(live.readlink()) != target:
                return False
        except OSError:
            return False
    for rel in checked_paths:
        parts = PurePosixPath(rel).parts
        cur = project_root
        for idx, part in enumerate(parts):
            cur = cur / part
            prefix = "/".join(parts[: idx + 1])
            if cur.is_symlink():
                try:
                    if baseline_links.get(prefix) != str(cur.readlink()):
                        return False
                except OSError:
                    return False
    return True


def _has_symlink_or_gitlink_ancestor(rows: Mapping[bytes, bytes], key_rel: str) -> bool:
    parts = PurePosixPath(key_rel).parts
    for idx in range(len(parts)):
        meta = rows.get("/".join(parts[: idx + 1]).encode("utf-8"))
        if meta is not None and (meta.startswith(b"120000 ") or meta.startswith(b"160000 ")):
            return True
    return False


def _read_merged_baseline_blob(
    rel_name: str,
    project_root: Path,
    full_sha: str,
    booley_commit: str | None,
    main_rows: Mapping[bytes, bytes],
    bd_repo: Path | None,
    bd_rows: Mapping[bytes, bytes],
) -> bytes | None:
    if _has_symlink_or_gitlink_ancestor(main_rows, rel_name):
        return None
    source: tuple[Path, str, str] | None = None
    if booley_commit is not None and rel_name.startswith(f"{BOOLEY_DIR_NAME}/"):
        key_rel = rel_name.removeprefix(f"{BOOLEY_DIR_NAME}/")
        if bd_repo is None or _has_symlink_or_gitlink_ancestor(bd_rows, key_rel):
            return None
        if key_rel.encode("utf-8") in bd_rows:
            source = (bd_repo, booley_commit, key_rel)
    if source is None and rel_name.encode("utf-8") in main_rows:
        source = (project_root, full_sha, rel_name)
    if source is None:
        return b""
    repo, commit, key = source
    try:
        return raw_git(repo, "cat-file", "blob", f"{commit}:{key}")
    except FileCommitError:
        return None


def _baseline_rtl_digest(
    project_root: Path,
    full_sha: str,
    booley_commit: str | None,
    main_rows: Mapping[bytes, bytes],
    bd_repo: Path | None,
    bd_rows: Mapping[bytes, bytes],
    rtl_files: Sequence[str],
) -> str | None:
    digest = hashlib.sha256()
    for rel_name in sorted({PurePosixPath(n).as_posix() for n in rtl_files}):
        data = _read_merged_baseline_blob(
            rel_name, project_root, full_sha, booley_commit, main_rows, bd_repo, bd_rows
        )
        if data is None:
            return None
        digest.update(
            rel_name.encode("utf-8")
            + b"\0"
            + str(len(data)).encode("ascii")
            + b"\0"
            + data
            + b"\0"
        )
    return digest.hexdigest()


def _collect_baseline_symlinks_and_cores(
    project_root: Path,
    full_sha: str,
    booley_commit: str | None,
    main_rows: Mapping[bytes, bytes],
    bd_repo: Path | None,
    bd_rows: Mapping[bytes, bytes],
) -> tuple[dict[str, str], dict[str, bytes]]:
    links: dict[str, str] = {}
    cores: dict[str, bytes] = {}
    for raw_k, meta in main_rows.items():
        rel = raw_k.decode("utf-8")
        if meta.startswith(b"120000 "):
            links[rel] = raw_git(project_root, "cat-file", "blob", f"{full_sha}:{rel}").decode(
                "utf-8"
            )
        elif rel.endswith(".core"):
            cores[rel] = raw_git(project_root, "cat-file", "blob", f"{full_sha}:{rel}")
    if bd_repo and booley_commit:
        for raw_k, meta in bd_rows.items():
            rel = raw_k.decode("utf-8")
            prefixed = f"{BOOLEY_DIR_NAME}/{rel}"
            if meta.startswith(b"120000 "):
                links[prefixed] = raw_git(
                    bd_repo, "cat-file", "blob", f"{booley_commit}:{rel}"
                ).decode("utf-8")
            elif rel.endswith(".core"):
                cores[prefixed] = raw_git(bd_repo, "cat-file", "blob", f"{booley_commit}:{rel}")
    return links, cores


def _stealth_settings_match(
    project_root: Path,
    full_sha: str,
    booley_commit: str | None,
    main_rows: Mapping[bytes, bytes],
    bd_repo: Path | None,
    bd_rows: Mapping[bytes, bytes],
) -> bool:
    toml_repo = bd_repo if booley_commit is not None else project_root
    toml_commit = booley_commit if booley_commit is not None else full_sha
    toml_rows = bd_rows if booley_commit is not None else main_rows
    toml_key = (
        b"booley.toml" if booley_commit is not None else f"{BOOLEY_DIR_NAME}/booley.toml".encode()
    )
    if (
        toml_repo is None
        or toml_commit is None
        or toml_rows.get(toml_key, b"").startswith(b"120000 ")
    ):
        return False
    parsed = tomllib.loads(
        raw_git(toml_repo, "cat-file", "blob", f"{toml_commit}:{toml_key.decode()}").decode(
            "utf-8"
        )
    )
    raw_stealth = parsed.get("stealth")
    cfg: dict[str, Any] = raw_stealth if isinstance(raw_stealth, dict) else {}
    enabled = cfg.get("enabled") is True
    return (enabled, enabled and cfg.get("ignore_native_cores") is True) == (
        stealth_cores_enabled(project_root),
        native_cores_ignored(project_root),
    )


def _in_core_scan_scope(rel: str) -> bool:
    return not rel.startswith(f"{BOOLEY_DIR_NAME}/") or rel.startswith(f"{BOOLEY_DIR_NAME}/cores/")


def _base_fusesoc_ignores(
    main_rows: Mapping[bytes, bytes], bd_rows: Mapping[bytes, bytes]
) -> set[str]:
    ignores = {
        rel
        for k in main_rows
        if (k == b"FUSESOC_IGNORE" or k.endswith(b"/FUSESOC_IGNORE"))
        and _in_core_scan_scope(rel := k.decode("utf-8"))
    }
    ignores.update(
        prefixed
        for k in bd_rows
        if (k == b"FUSESOC_IGNORE" or k.endswith(b"/FUSESOC_IGNORE"))
        and _in_core_scan_scope(prefixed := f"{BOOLEY_DIR_NAME}/{k.decode('utf-8')}")
    )
    return ignores


def _live_fusesoc_ignores(project_root: Path) -> set[str]:
    def _raise_walk_error(exc: OSError) -> None:
        raise exc

    found: set[str] = set()
    for root, skip_booley in ((project_root, True), (stealth_core_root(project_root), False)):
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(
            root, followlinks=False, onerror=_raise_walk_error
        ):
            current = Path(dirpath)
            dirnames[:] = [
                d
                for d in dirnames
                if d != ".git"
                and not (skip_booley and current == project_root and d == BOOLEY_DIR_NAME)
            ]
            if "FUSESOC_IGNORE" in filenames and (current / "FUSESOC_IGNORE").is_file():
                found.add((current / "FUSESOC_IGNORE").relative_to(project_root).as_posix())
    return found


def _prove_identical_stealth_classification(
    project_root: Path,
    full_sha: str,
    booley_commit: str | None,
    main_rows: Mapping[bytes, bytes],
    bd_repo: Path | None,
    bd_rows: Mapping[bytes, bytes],
    live_core_rels: Sequence[str],
    rtl_files: Sequence[str],
) -> Literal["identical", "unprovable"]:
    try:
        if not _stealth_settings_match(
            project_root, full_sha, booley_commit, main_rows, bd_repo, bd_rows
        ):
            return "unprovable"
        base_ignores = _base_fusesoc_ignores(main_rows, bd_rows)
        live_ignores = _live_fusesoc_ignores(project_root)
        baseline_links, base_cores = _collect_baseline_symlinks_and_cores(
            project_root, full_sha, booley_commit, main_rows, bd_repo, bd_rows
        )
        matched = (
            base_ignores == live_ignores
            and _live_symlinks_match_baseline(
                project_root, baseline_links, [*live_core_rels, *rtl_files]
            )
            and set(base_cores) == set(live_core_rels)
            and all((project_root / rel).read_bytes() == raw for rel, raw in base_cores.items())
        )
    except _STEALTH_ERRORS:
        return "unprovable"
    return "identical" if matched else "unprovable"


def _stealth_checkout_is_unprovable(
    project_root: Path,
    full_sha: str,
    booley_commit: str | None,
    main_rows: Mapping[bytes, bytes],
    bd_repo: Path | None,
    bd_rows: Mapping[bytes, bytes],
    checked: Sequence[str],
) -> bool:
    gitlinks = [
        name.decode("utf-8", "surrogateescape")
        for name, meta in main_rows.items()
        if meta.startswith(b"160000 ")
    ]
    if any(rel == g or rel.startswith(f"{g}/") for rel in checked for g in gitlinks):
        return True
    if _has_active_checkout_attrs(project_root, full_sha, main_rows, checked):
        return True
    if bd_repo is None or booley_commit is None:
        return False
    bd_checked = [
        rel.removeprefix(f"{BOOLEY_DIR_NAME}/")
        for rel in checked
        if rel.startswith(f"{BOOLEY_DIR_NAME}/")
    ]
    return _has_active_checkout_attrs(bd_repo, booley_commit, bd_rows, bd_checked)


def _stealth_self_compare_status(
    project_root: Path, full_sha: str, booley_commit: str | None
) -> Literal["different", "identical", "unprovable"]:
    try:
        cur_rtl = compute_source_fingerprint(project_root)["rtl"]
        live_cores = discover_cores(project_root)
        main_rows = tree_rows(project_root, full_sha)
        bd_repo = versioned_booley_dir(project_root) if booley_commit is not None else None
        bd_rows = tree_rows(bd_repo, booley_commit) if (bd_repo and booley_commit) else {}
        resolved_root = project_root.resolve()
        live_core_rels = [c.resolve().relative_to(resolved_root).as_posix() for c in live_cores]
        rtl_files: list[str] = list(cur_rtl["files"])
        if not live_cores or _stealth_checkout_is_unprovable(
            project_root,
            full_sha,
            booley_commit,
            main_rows,
            bd_repo,
            bd_rows,
            [*rtl_files, *live_core_rels],
        ):
            return "unprovable"
    except _STEALTH_ERRORS:
        return "unprovable"
    base_digest = _baseline_rtl_digest(
        project_root, full_sha, booley_commit, main_rows, bd_repo, bd_rows, rtl_files
    )
    if base_digest is None:
        return "unprovable"
    if base_digest != cur_rtl["digest"]:
        return "different"
    return _prove_identical_stealth_classification(
        project_root,
        full_sha,
        booley_commit,
        main_rows,
        bd_repo,
        bd_rows,
        live_core_rels,
        rtl_files,
    )


def _valid_table_payload(
    table: Mapping[str, Any],
    plan: TargetPairPlan,
    *,
    flow: str,
    payload_matches: Callable[[Mapping[str, Any], TargetPairPlan], bool],
) -> dict[str, Any] | None:
    results = table.get("results")
    if not isinstance(results, list) or not results:
        return None
    if not all(
        isinstance(item, Mapping)
        and isinstance(v := item.get("verdict"), str)
        and v in _REUSABLE_VERDICTS
        for item in results
    ):
        return None
    raw_payload = table.get("implementation_baseline")
    if raw_payload is None:
        return None
    payload = validate_implementation_baseline(raw_payload, expected_flow=flow)
    return payload if payload_matches(payload, plan) else None


def _extract_valid_payloads(
    document: Mapping[str, Any],
    pairs: Sequence[TargetPairPlan],
    *,
    flow: str,
    payload_matches: Callable[[Mapping[str, Any], TargetPairPlan], bool],
) -> dict[str, dict[str, Any]] | None:
    raw_tables = document.get("tables")
    if not isinstance(raw_tables, list) or not all(isinstance(t, Mapping) for t in raw_tables):
        return None
    by_key: dict[tuple[str, str], Mapping[str, Any]] = {}
    for table in raw_tables:
        identity, table_flow = table.get("identity"), table.get("flow")
        if (
            not isinstance(identity, str)
            or not identity
            or not isinstance(table_flow, str)
            or not table_flow
        ):
            return None
        key = (identity, table_flow)
        if key in by_key:
            return None
        by_key[key] = table
    validated: dict[str, dict[str, Any]] = {}
    for plan in pairs:
        table = by_key.get((plan.baseline.identity, flow))
        if table is None:
            return None
        payload = _valid_table_payload(table, plan, flow=flow, payload_matches=payload_matches)
        if payload is None:
            return None
        validated[plan.baseline.selector] = payload
    return validated


def _reconstruct_for_pairs(
    payloads: Mapping[str, Mapping[str, Any]],
    pairs: Sequence[TargetPairPlan],
    reconstruct_metrics: Callable[[Mapping[str, Any]], MetricsT | None],
) -> dict[str, MetricsT] | None:
    try:
        reconstructed: dict[str, MetricsT] = {}
        for selector, payload in payloads.items():
            metrics = reconstruct_metrics(payload)
            if metrics is None:
                return None
            reconstructed[selector] = metrics
        return {
            plan.candidate.selector: copy.deepcopy(reconstructed[plan.baseline.selector])
            for plan in pairs
        }
    except _FALLBACK_ERRORS:
        return None


def _resolve_stealth_warning(
    project_root: Path,
    full_sha: str,
    booley_commit: str | None,
    pairs: Sequence[TargetPairPlan],
    self_compare_verb: str,
) -> tuple[bool, str | None]:
    if not (
        stealth_core_root(project_root).is_dir()
        and all(plan.baseline.identity == plan.candidate.identity for plan in pairs)
    ):
        return True, None
    status = _stealth_self_compare_status(project_root, full_sha, booley_commit)
    if status == "unprovable":
        return False, None
    return True, self_compare_warning_text(self_compare_verb) if status == "identical" else None


def _validate_stored_payloads_and_toolchain(
    stored: Any,
    pairs: Sequence[TargetPairPlan],
    *,
    flow: str,
    flow_tools: frozenset[str],
    payload_matches: Callable[[Mapping[str, Any], TargetPairPlan], bool],
    dry_run: bool,
) -> dict[str, dict[str, Any]] | None:
    try:
        payloads = _extract_valid_payloads(
            stored.document, pairs, flow=flow, payload_matches=payload_matches
        )
        if payloads is None:
            logger.debug("Stored baseline reuse declined for %s: payload validation failed", flow)
            return None
        if not dry_run and not toolchain_matches(
            stored.document.get("toolchain"),
            collect_toolchain_fingerprint(),
            flow_tools=flow_tools,
        ):
            logger.debug("Stored baseline reuse declined for %s: toolchain mismatch", flow)
            return None
    except (*_FALLBACK_ERRORS, IdentityError) as exc:
        logger.debug("Stored baseline reuse declined for %s: %s", flow, exc)
        return None
    return payloads


@dataclass(frozen=True)
class _ReuseCtx(Generic[MetricsT]):
    flow: str
    project_root: Path
    baseline_ref: str
    request: Any
    request_type: type[Any]
    pairs: Sequence[TargetPairPlan]
    paired_project: PairedProjectBaseline
    flow_tools: frozenset[str]
    self_compare_verb: str
    reconstruct_metrics: Callable[[Mapping[str, Any]], MetricsT | None]
    payload_matches: Callable[[Mapping[str, Any], TargetPairPlan], bool]
    dry_run: bool


def _load_matching_stored_run(
    ctx: _ReuseCtx[Any], full_sha: str, booley_commit: str | None, keyed_key: Any
) -> tuple[str, dict[str, dict[str, Any]]] | None:
    try:
        stored = latest_completed_measurement(main_booley_dir_of(ctx.project_root), keyed_key)
    except (MeasurementStoreError, OSError, RuntimeError, ValueError) as exc:
        logger.warning("Stored Measurement Run lookup fell back to fresh baseline: %s", exc)
        return None
    if stored is None:
        logger.debug("Stored baseline reuse declined for %s: no completed run for key", ctx.flow)
        return None
    if not _baseline_export_matches_measurement(
        ctx.flow, ctx.project_root, full_sha, booley_commit
    ):
        logger.debug(
            "Stored baseline reuse declined for %s: export equivalence check failed", ctx.flow
        )
        return None
    payloads = _validate_stored_payloads_and_toolchain(
        stored,
        ctx.pairs,
        flow=ctx.flow,
        flow_tools=ctx.flow_tools,
        payload_matches=ctx.payload_matches,
        dry_run=ctx.dry_run,
    )
    return (stored.run_id, payloads) if payloads is not None else None


def _build_reused_baseline(
    ctx: _ReuseCtx[MetricsT],
    *,
    full_sha: str,
    short_sha: str,
    booley_commit: str | None,
    run_id: str,
    payloads: Mapping[str, Mapping[str, Any]],
) -> ReusedBaseline[MetricsT] | None:
    stealth_ok, warning = _resolve_stealth_warning(
        ctx.project_root, full_sha, booley_commit, ctx.pairs, ctx.self_compare_verb
    )
    metrics = (
        _reconstruct_for_pairs(payloads, ctx.pairs, ctx.reconstruct_metrics)
        if stealth_ok
        else None
    )
    if metrics is None:
        logger.debug(
            "Stored baseline reuse declined for %s (%s): stealth/metrics",
            ctx.flow,
            ctx.baseline_ref,
        )
        return None
    return ReusedBaseline(
        run_id=run_id,
        full_sha=full_sha,
        short_sha=short_sha,
        metrics_by_candidate=metrics,
        self_compare_warning=warning,
        toolchain_verified=not ctx.dry_run,
    )


def _resolve_reused_baseline_inner(ctx: _ReuseCtx[MetricsT]) -> ReusedBaseline[MetricsT] | None:
    if (
        not ctx.pairs
        or getattr(ctx.request, "no_cache", False)
        or has_cli_flow_overrides(ctx.request, ctx.request_type)
    ):
        logger.debug(
            "Stored baseline reuse skipped for %s (%s): CLI/cache", ctx.flow, ctx.baseline_ref
        )
        return None
    full_sha = resolve_baseline_commit(ctx.project_root, ctx.baseline_ref)
    short_sha = git_short_sha(full_sha, ctx.project_root)
    booley_commit = resolve_paired_booley_commit(
        ctx.project_root, ctx.paired_project, announce=False
    )
    keyed = resolve_measurement_key(ctx.project_root, full_sha, booley_commit=booley_commit)
    loaded = _load_matching_stored_run(ctx, full_sha, keyed.booley_commit, keyed.key)
    if loaded is None:
        return None
    run_id, payloads = loaded
    return _build_reused_baseline(
        ctx,
        full_sha=full_sha,
        short_sha=short_sha,
        booley_commit=keyed.booley_commit,
        run_id=run_id,
        payloads=payloads,
    )


def resolve_reused_baseline(
    *,
    flow: str,
    project_root: Path,
    baseline_ref: str,
    request: Any,
    request_type: type[Any],
    pairs: Sequence[TargetPairPlan],
    paired_project: PairedProjectBaseline,
    flow_tools: frozenset[str],
    self_compare_verb: str,
    reconstruct_metrics: Callable[[Mapping[str, Any]], MetricsT | None],
    payload_matches: Callable[[Mapping[str, Any], TargetPairPlan], bool],
    dry_run: bool = False,
) -> ReusedBaseline[MetricsT] | None:
    """Resolve a reusable stored Measurement Run for *baseline_ref*, or ``None`` to run fresh."""
    ctx = _ReuseCtx(
        flow=flow,
        project_root=project_root,
        baseline_ref=baseline_ref,
        request=request,
        request_type=request_type,
        pairs=pairs,
        paired_project=paired_project,
        flow_tools=flow_tools,
        self_compare_verb=self_compare_verb,
        reconstruct_metrics=reconstruct_metrics,
        payload_matches=payload_matches,
        dry_run=dry_run,
    )
    try:
        return _resolve_reused_baseline_inner(ctx)
    except (
        BaselineWorktreeError,
        RulesNotVersionedError,
        FileCommitError,
        MeasurementStoreError,
        IdentityError,
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OverflowError,
        RecursionError,
    ) as exc:
        logger.debug(
            "Stored baseline reuse fell back to fresh for %s (%s): %s", flow, baseline_ref, exc
        )
        return None
