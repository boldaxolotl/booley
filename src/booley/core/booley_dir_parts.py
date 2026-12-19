"""Classify every Booley Directory path as Common or Checkout Booley State (ADR 0082).

Common Booley State exists once per Project, in the Main Booley Directory.
Checkout Booley State exists once per checkout: it is versioned with the RTL or
tied to one checkout's sources. Everything else is Common. A Snapshot copies
only the versioned rows; :func:`iter_booley_dir` walks a real directory in
these terms.

Each row is one named :class:`BooleyDirPath` constant; callers resolve it with
``BooleyPaths.path`` (Common from the Main Booley Directory, Checkout from the
active checkout), or with ``BooleyDirPath.under`` in a Booley Directory the
caller already chose, instead of spelling the pattern again.

Classification follows from the top-level folder (ADR 0111): ``config/`` is
versioned, ``common/`` and ``t3-worktrees/`` are Common, ``build/`` is Build
Booley State, and ``.managed/`` and ``.git/`` keep their leftover classes,
alongside the two root files ``FUSESOC_IGNORE`` and ``.gitignore``.
:data:`MOVED_BOOLEY_DIR_PATHS` maps each path an older layout kept to the row
that replaced it; lookups classify an old path through its destination folder,
so old containers (``.runtime``, ``runtime``, ``tmp``) stay classified only
through it.

Stdlib-only.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from fnmatch import fnmatchcase
from pathlib import Path, PurePath
from types import MappingProxyType
from typing import TypeVar

from booley.core.path_links import is_link_or_junction


class BooleyDirPart(StrEnum):
    """Which part of Booley state a Booley Directory path belongs to."""

    COMMON = "common"  # One per Project, in the Main Booley Directory.
    CHECKOUT = "checkout"  # One per checkout.


class BooleyDirClass(StrEnum):
    """A Booley Directory path's class: its part, with Checkout split by what it is tied to."""

    VERSIONED = "versioned"  # Checkout, versioned with the RTL: copied into a Snapshot.
    SOURCE_TIED = "source-tied"  # Checkout, tied to one checkout's sources: never copied.
    COMMON = "common"  # One per Project, in the Main Booley Directory.

    @property
    def part(self) -> BooleyDirPart:
        """Return the part of Booley state this class belongs to."""
        return BooleyDirPart.COMMON if self is BooleyDirClass.COMMON else BooleyDirPart.CHECKOUT


class UnclassifiedBooleyPathError(ValueError):
    """A path is outside the Booley Directory or no table pattern covers it."""


_COMMON = BooleyDirClass.COMMON
_VERSIONED = BooleyDirClass.VERSIONED
_SOURCE_TIED = BooleyDirClass.SOURCE_TIED

_PathT = TypeVar("_PathT", bound=PurePath)


@dataclass(frozen=True, slots=True)
class BooleyDirPath:
    """One classified Booley Directory path: resolve it with ``BooleyPaths.path`` or ``under``."""

    pattern: str
    booley_class: BooleyDirClass

    @property
    def part(self) -> BooleyDirPart:
        """Return the part of Booley state this path belongs to."""
        return self.booley_class.part

    def under(self, booley_dir: _PathT) -> _PathT:
        """Return this path in *booley_dir*, without creating directories."""
        return booley_dir.joinpath(*self.pattern.rstrip("/").split("/"))


# Every Checkout row says whether it is versioned with the RTL (copied into a
# Snapshot) or tied to one checkout's sources (never copied). ADR 0082 appendix rows
# first, then paths other Booley modules write (see the runtime/, mcp/, doctor and
# setup writers).

# Checkout: versioned with the RTL. Booley Config lives below ``config/`` (ADR 0111).
CONFIG_FOLDER = BooleyDirPath("config/", _VERSIONED)
BOOLEY_TOML = BooleyDirPath("config/booley.toml", _VERSIONED)
TESTS_TOML = BooleyDirPath("config/tests.toml", _VERSIONED)
METRICS_TOML = BooleyDirPath("config/metrics.toml", _VERSIONED)
DOCTOR_WAIVERS_TOML = BooleyDirPath("config/doctor-waivers.toml", _VERSIONED)
CONFIGS_TOML = BooleyDirPath("config/configs.toml", _VERSIONED)
CORES = BooleyDirPath("config/cores/", _VERSIONED)
HOOKS = BooleyDirPath("config/hooks/", _VERSIONED)
GENERATORS = BooleyDirPath("config/generators/", _VERSIONED)
MCP_TOOLS = BooleyDirPath("config/mcp_tools/", _VERSIONED)
SELFTEST = BooleyDirPath("config/selftest/", _VERSIONED)
AGENTS_MD = BooleyDirPath("config/AGENTS.md", _VERSIONED)
FUSESOC_IGNORE = BooleyDirPath("FUSESOC_IGNORE", _VERSIONED)
# Checkout: tied to one checkout's sources. Build Booley State lives below ``build/``,
# which ignores itself through its own ``.gitignore`` (ADR 0111).
BUILD = BooleyDirPath("build/", _SOURCE_TIED)
DOCTOR_TMP = BooleyDirPath("build/doctor/", _SOURCE_TIED)
DOCTOR_CORE_RESOLVE = BooleyDirPath("build/core-resolve/", _SOURCE_TIED)
EDALIZE_BUILDS = BooleyDirPath("build/edalize/", _SOURCE_TIED)
PYTHON_ARTIFACTS = BooleyDirPath("build/python-artifacts/", _SOURCE_TIED)
FLOW_REPORTS = BooleyDirPath("build/flow-reports/", _SOURCE_TIED)
MCP_TOOL_REPORTS = BooleyDirPath("build/mcp-tool-reports/", _SOURCE_TIED)
SETUP_TMP = BooleyDirPath("build/setup/", _SOURCE_TIED)
# Checkout, written by other Booley modules: versioned.
PIPELINE_TOML = BooleyDirPath("config/pipeline.toml", _VERSIONED)
RETIRED_TOOLS = BooleyDirPath("config/tools/", _VERSIONED)
RTL_STYLE_GUIDE = BooleyDirPath("config/rtl_style_guide.md", _VERSIONED)
TB_STYLE_GUIDE = BooleyDirPath("config/tb_style_guide.md", _VERSIONED)
GITIGNORE = BooleyDirPath(".gitignore", _VERSIONED)
GITATTRIBUTES = BooleyDirPath("config/.gitattributes", _VERSIONED)
REVIEWS_TOML = BooleyDirPath("config/reviews.toml", _VERSIONED)  # Declared Reviews
# Git hook bundle (gitignored) that older versions left behind; a kept hook
# prefers the checkout's own copy, so a Snapshot keeps it.
MANAGED_HOOK_BUNDLE = BooleyDirPath(".managed/", _VERSIONED)
# Checkout, written by other Booley modules: tied to one checkout's sources.
# A ``.git`` that older releases left in a Booley Directory stays with its
# checkout, so a Snapshot never copies it.
LEFTOVER_GIT = BooleyDirPath(".git/", _SOURCE_TIED)
SYNTH_RUNTIME = BooleyDirPath("build/syn/", _SOURCE_TIED)
SIMULATION_RUN_LOCKS = BooleyDirPath("build/simulation-run-locks/", _SOURCE_TIED)
SIMULATION_RUNS = BooleyDirPath("build/sim-runs/", _SOURCE_TIED)
PRE_SIM = BooleyDirPath("build/pre-sim/", _SOURCE_TIED)
COMMIT_EXPORT_MARKER = BooleyDirPath("build/commit-export", _SOURCE_TIED)
FLOW_CONSOLE = BooleyDirPath("build/flow-console/", _SOURCE_TIED)
MUTATION_RUNTIME = BooleyDirPath("build/mutation/", _SOURCE_TIED)
PROMPTS = BooleyDirPath("build/prompts/", _SOURCE_TIED)
# bwave's session store: its sessions name this checkout's traces (#3483).
BWAVE_SESSIONS = BooleyDirPath("build/bwave/", _SOURCE_TIED)
# Sandbox server logs, written in whichever Booley Directory the Sandbox start
# resolves: kept per checkout and never copied.
DASHBOARD_LOG = BooleyDirPath("build/dashboard.log", _SOURCE_TIED)
T3_SERVE_LOG = BooleyDirPath("build/t3-serve.log", _SOURCE_TIED)
# Common: below ``common/``, which ignores itself through its own ``.gitignore`` (ADR
# 0111), except T3 Code's worktrees. ADR rows first.
COMMON_FOLDER = BooleyDirPath("common/", _COMMON)
JOB_SLOTS = BooleyDirPath("common/runtime/jobs/", _COMMON)
JOB_HANDLES = BooleyDirPath("common/runtime/job-handles/", _COMMON)
JOB_LOGS = BooleyDirPath("common/job_logs/", _COMMON)
DOCTOR_STAMP = BooleyDirPath("common/runtime/doctor_stamp.json", _COMMON)
DOCTOR_DEEP_STAMP = BooleyDirPath("common/runtime/doctor_deep_stamp.json", _COMMON)
UPGRADE_REVIEW = BooleyDirPath("common/runtime/upgrade_review.json", _COMMON)
COMPILER_CACHE = BooleyDirPath("common/.runtime/compiler-cache/", _COMMON)
RESULT_CACHE = BooleyDirPath("common/result-cache/", _COMMON)
MEASUREMENTS = BooleyDirPath("common/measurements/", _COMMON)
WORKTREES = BooleyDirPath("common/worktrees/", _COMMON)
T3_WORKTREES = BooleyDirPath("t3-worktrees/", _COMMON)
DIRECTORY_RELOCATION = BooleyDirPath("common/.directory-relocation.json", _COMMON)
SETUP_EVIDENCE = BooleyDirPath("common/setup-evidence/", _COMMON)
REVIEWER_EVIDENCE = BooleyDirPath("common/reviewer-evidence/", _COMMON)
REVIEWER_STATE = BooleyDirPath("common/reviewer-state/", _COMMON)
HANDOFFS = BooleyDirPath("common/handoffs/", _COMMON)
PROJECT_DOCKER = BooleyDirPath("common/docker/", _COMMON)
# Common, written by other Booley modules.
UPGRADE_REVIEW_LOCK = BooleyDirPath("common/runtime/upgrade_review.lock", _COMMON)
JOB_LOGS_RETENTION_LOCK = BooleyDirPath("common/runtime/job-logs-retention.lock", _COMMON)
REVIEW_RUNS = BooleyDirPath("common/reviews/", _COMMON)  # Review Runs
DOCTOR_STATE = BooleyDirPath("common/runtime/doctor/", _COMMON)
DEVELOPER_PROBE = BooleyDirPath("common/runtime/developer_probe.json", _COMMON)
SYNTH_PROBE = BooleyDirPath("common/runtime/synth_probe.json", _COMMON)
RESOURCE_HISTORY = BooleyDirPath("common/runtime/resources/", _COMMON)
EXECUTIONS = BooleyDirPath("common/.runtime/executions/", _COMMON)
RUNTIME_JOBS = BooleyDirPath("common/.runtime/jobs/", _COMMON)
SPECIALIST_SESSIONS = BooleyDirPath("common/.runtime/sessions/", _COMMON)
TRANSCRIPTS = BooleyDirPath("common/.runtime/transcripts/", _COMMON)
SETUP_REPORT = BooleyDirPath("common/SETUP-REPORT.md", _COMMON)
SETUP_PLAN = BooleyDirPath("common/SETUP-PLAN.md", _COMMON)
PARITY_REPORT = BooleyDirPath("common/PARITY-REPORT.md", _COMMON)
PARITY = BooleyDirPath("common/parity/", _COMMON)
PLANS = BooleyDirPath("common/plans/", _COMMON)
LOGS = BooleyDirPath("common/logs/", _COMMON)
HUMAN_LOGS = BooleyDirPath("common/human-logs/", _COMMON)  # Markdown copies of transcripts
# Job roots of retired per-session directories, still read for their Jobs.
LEGACY_SESSION_JOBS = BooleyDirPath("common/runtime/sessions/", _COMMON)

# Every row, once. The constants above are the only place a pattern is classified.
NAMED_BOOLEY_DIR_PATHS: tuple[BooleyDirPath, ...] = (
    CONFIG_FOLDER,
    BOOLEY_TOML,
    TESTS_TOML,
    METRICS_TOML,
    DOCTOR_WAIVERS_TOML,
    CONFIGS_TOML,
    CORES,
    HOOKS,
    GENERATORS,
    MCP_TOOLS,
    SELFTEST,
    AGENTS_MD,
    FUSESOC_IGNORE,
    BUILD,
    DOCTOR_TMP,
    DOCTOR_CORE_RESOLVE,
    EDALIZE_BUILDS,
    PYTHON_ARTIFACTS,
    FLOW_REPORTS,
    MCP_TOOL_REPORTS,
    SETUP_TMP,
    PIPELINE_TOML,
    RETIRED_TOOLS,
    RTL_STYLE_GUIDE,
    TB_STYLE_GUIDE,
    GITIGNORE,
    GITATTRIBUTES,
    REVIEWS_TOML,
    MANAGED_HOOK_BUNDLE,
    LEFTOVER_GIT,
    SYNTH_RUNTIME,
    SIMULATION_RUN_LOCKS,
    SIMULATION_RUNS,
    PRE_SIM,
    COMMIT_EXPORT_MARKER,
    FLOW_CONSOLE,
    MUTATION_RUNTIME,
    PROMPTS,
    BWAVE_SESSIONS,
    DASHBOARD_LOG,
    T3_SERVE_LOG,
    COMMON_FOLDER,
    JOB_SLOTS,
    JOB_HANDLES,
    JOB_LOGS,
    DOCTOR_STAMP,
    DOCTOR_DEEP_STAMP,
    UPGRADE_REVIEW,
    COMPILER_CACHE,
    RESULT_CACHE,
    MEASUREMENTS,
    WORKTREES,
    T3_WORKTREES,
    DIRECTORY_RELOCATION,
    SETUP_EVIDENCE,
    REVIEWER_EVIDENCE,
    REVIEWER_STATE,
    HANDOFFS,
    PROJECT_DOCKER,
    UPGRADE_REVIEW_LOCK,
    JOB_LOGS_RETENTION_LOCK,
    REVIEW_RUNS,
    DOCTOR_STATE,
    DEVELOPER_PROBE,
    SYNTH_PROBE,
    RESOURCE_HISTORY,
    EXECUTIONS,
    RUNTIME_JOBS,
    SPECIALIST_SESSIONS,
    TRANSCRIPTS,
    SETUP_REPORT,
    SETUP_PLAN,
    PARITY_REPORT,
    PARITY,
    PLANS,
    LOGS,
    HUMAN_LOGS,
    LEGACY_SESSION_JOBS,
)

# Booley Directory subtrees that are or hold linked worktrees. A checkout's files in
# them are not the Main Booley Directory's own.
LINKED_WORKTREE_DIRECTORIES: tuple[str, ...] = (WORKTREES.pattern, T3_WORKTREES.pattern)

_FOLDER_CLASSES: Mapping[str, BooleyDirClass] = MappingProxyType(
    {
        CONFIG_FOLDER.pattern.rstrip("/"): _VERSIONED,
        COMMON_FOLDER.pattern.rstrip("/"): _COMMON,
        T3_WORKTREES.pattern.rstrip("/"): _COMMON,
        BUILD.pattern.rstrip("/"): _SOURCE_TIED,
        MANAGED_HOOK_BUNDLE.pattern.rstrip("/"): _VERSIONED,
        LEFTOVER_GIT.pattern.rstrip("/"): _SOURCE_TIED,
    }
)
_ROOT_FILE_CLASSES: Mapping[str, BooleyDirClass] = MappingProxyType(
    {FUSESOC_IGNORE.pattern: _VERSIONED, GITIGNORE.pattern: _VERSIONED}
)

# Old→new path map (ADR 0111): each path an older layout kept, and the row that
# replaced it: Build rows (deleted by Doctor's steps), Common rows (moved), then
# Booley Config rows (moved with ``git mv`` when tracked). Lookups classify an old
# path as its row, so Build/Common leftovers stay out of Snapshots while old Config
# rows remain classified as VERSIONED and nothing is reported as unclassified.
MOVED_BOOLEY_DIR_PATHS: Mapping[str, BooleyDirPath] = MappingProxyType(
    {
        "tmp/doctor/": DOCTOR_TMP,
        "runtime/doctor/core-resolve/": DOCTOR_CORE_RESOLVE,
        ".runtime/edalize/": EDALIZE_BUILDS,
        ".runtime/python-artifacts/": PYTHON_ARTIFACTS,
        "flow-reports/": FLOW_REPORTS,
        ".runtime/flow-reports/": FLOW_REPORTS,
        "mcp-tool-reports/": MCP_TOOL_REPORTS,
        ".runtime/mcp-tool-reports/": MCP_TOOL_REPORTS,
        "tmp/setup/": SETUP_TMP,
        ".runtime/syn/": SYNTH_RUNTIME,
        ".runtime/simulation-run-locks/": SIMULATION_RUN_LOCKS,
        ".runtime/sim-runs/": SIMULATION_RUNS,
        ".runtime/pre-sim/": PRE_SIM,
        ".runtime/commit-export": COMMIT_EXPORT_MARKER,
        ".runtime/flow-console/": FLOW_CONSOLE,
        ".runtime/mutation/": MUTATION_RUNTIME,
        ".runtime/prompts/": PROMPTS,
        ".runtime/bwave/": BWAVE_SESSIONS,
        ".runtime/dashboard.log": DASHBOARD_LOG,
        ".runtime/t3-serve.log": T3_SERVE_LOG,
        "runtime/jobs/": JOB_SLOTS,
        "runtime/job-handles/": JOB_HANDLES,
        "job_logs/": JOB_LOGS,
        "runtime/doctor_stamp.json": DOCTOR_STAMP,
        "runtime/doctor_deep_stamp.json": DOCTOR_DEEP_STAMP,
        "runtime/upgrade_review.json": UPGRADE_REVIEW,
        ".runtime/compiler-cache/": COMPILER_CACHE,
        "result-cache/": RESULT_CACHE,
        "measurements/": MEASUREMENTS,
        "worktrees/": WORKTREES,
        ".directory-relocation.json": DIRECTORY_RELOCATION,
        "setup-evidence/": SETUP_EVIDENCE,
        "reviewer-evidence/": REVIEWER_EVIDENCE,
        "reviewer-state/": REVIEWER_STATE,
        "handoffs/": HANDOFFS,
        "docker/": PROJECT_DOCKER,
        "runtime/upgrade_review.lock": UPGRADE_REVIEW_LOCK,
        "reviews/": REVIEW_RUNS,
        "runtime/doctor/": DOCTOR_STATE,
        "runtime/developer_probe.json": DEVELOPER_PROBE,
        "runtime/synth_probe.json": SYNTH_PROBE,
        "runtime/resources/": RESOURCE_HISTORY,
        ".runtime/executions/": EXECUTIONS,
        ".runtime/jobs/": RUNTIME_JOBS,
        ".runtime/sessions/": SPECIALIST_SESSIONS,
        ".runtime/transcripts/": TRANSCRIPTS,
        "SETUP-REPORT.md": SETUP_REPORT,
        "SETUP-PLAN.md": SETUP_PLAN,
        "PARITY-REPORT.md": PARITY_REPORT,
        "parity/": PARITY,
        "plans/": PLANS,
        "logs/": LOGS,
        "human-logs/": HUMAN_LOGS,
        "runtime/sessions/": LEGACY_SESSION_JOBS,
        "booley.toml": BOOLEY_TOML,
        "tests.toml": TESTS_TOML,
        "metrics.toml": METRICS_TOML,
        "doctor-waivers.toml": DOCTOR_WAIVERS_TOML,
        "configs.toml": CONFIGS_TOML,
        "cores/": CORES,
        "hooks/": HOOKS,
        "generators/": GENERATORS,
        "mcp_tools/": MCP_TOOLS,
        "selftest/": SELFTEST,
        "AGENTS.md": AGENTS_MD,
        "pipeline.toml": PIPELINE_TOML,
        "tools/": RETIRED_TOOLS,
        "rtl_style_guide.md": RTL_STYLE_GUIDE,
        "tb_style_guide.md": TB_STYLE_GUIDE,
        ".gitattributes": GITATTRIBUTES,
        "reviews.toml": REVIEWS_TOML,
    }
)


def _moved_row(segments: tuple[str, ...]) -> tuple[int, BooleyDirPath | None]:
    """Return the deepest entry of :data:`MOVED_BOOLEY_DIR_PATHS` covering *segments*."""
    return max(
        (
            (depth, row)
            for old, row in MOVED_BOOLEY_DIR_PATHS.items()
            if (depth := _covering_depth(old, segments)) is not None
        ),
        key=lambda found: found[0],
        default=(0, None),
    )


def _covering_depth(pattern: str, parts: tuple[str, ...]) -> int | None:
    """Return the pattern's segment count when it covers *parts*, else ``None``."""
    segments = tuple(pattern.rstrip("/").split("/"))
    covers_subtree = pattern.endswith("/")
    if len(parts) < len(segments) or (not covers_subtree and len(parts) != len(segments)):
        return None
    if all(fnmatchcase(part, segment) for part, segment in zip(parts, segments, strict=False)):
        return len(segments)
    return None


def in_linked_worktree(relative: str | PurePath) -> bool:
    """Return whether *relative* (to the Booley Directory) is in a linked worktree subtree."""
    parts = PurePath(relative).parts
    return any(_covering_depth(row, parts) is not None for row in LINKED_WORKTREE_DIRECTORIES)


def current_relative_path(relative: _PathT) -> _PathT:
    """Return where the current layout keeps *relative*, a path an older layout may name.

    The deepest old path of :data:`MOVED_BOOLEY_DIR_PATHS` covering *relative* (to the
    Booley Directory) is replaced by its row's pattern; any other path comes back
    unchanged.
    """
    parts = relative.parts
    depth, row = _moved_row(parts)
    if row is None:
        return relative
    return row.under(type(relative)()).joinpath(*parts[depth:])


def booley_dir_part(relative: str | PurePath) -> BooleyDirPart:
    """Return the part of Booley state that owns *relative* (relative to the Booley Directory).

    Raises:
        UnclassifiedBooleyPathError: see :func:`booley_dir_class`.
    """
    return booley_dir_class(relative).part


def booley_dir_class(relative: str | PurePath) -> BooleyDirClass:
    """Return the class that owns *relative* (relative to the Booley Directory).

    Raises:
        UnclassifiedBooleyPathError: the path is anchored, escapes with ``..``, or no
            folder, root file, or moved path covers it.
    """
    path = PurePath(relative)
    if path.anchor or ".." in path.parts:
        raise UnclassifiedBooleyPathError(f"not relative to the Booley Directory: {relative}")
    best = _class_of(tuple(segment for segment in path.parts if segment != "."))
    if best is None:
        raise UnclassifiedBooleyPathError(f"unclassified Booley Directory path: {relative}")
    return best


def _direct_class(segments: tuple[str, ...]) -> BooleyDirClass | None:
    """Classify *segments* from its top-level folder, root file, or moved-path destination."""
    if not segments:
        return None
    if (folder_class := _FOLDER_CLASSES.get(segments[0])) is not None:
        return folder_class
    if len(segments) == 1 and (root_class := _ROOT_FILE_CLASSES.get(segments[0])) is not None:
        return root_class
    _depth, row = _moved_row(segments)
    if row is not None:
        return _FOLDER_CLASSES[row.pattern.split("/", 1)[0]]
    return None


def _class_of(segments: tuple[str, ...]) -> BooleyDirClass | None:
    """Return the class covering *segments*, an atomic-write temporary taking its target's."""
    best = _direct_class(segments)
    # An atomic write's temporary file (``.<name>.<pid>.tmp``) belongs to ``<name>``.
    for target in _temp_file_targets(segments[-1] if segments else ""):
        if best is not None:
            break
        best = _direct_class((*segments[:-1], target))
    return best


def _temp_file_targets(leaf: str) -> Iterator[str]:
    """Yield the names a ``.<name>.<suffix...>`` temporary file may be writing, longest first.

    ``<name>`` is tried bare (``booley.toml``) and dotted (``.gitignore``).
    """
    if not leaf.startswith("."):
        return
    candidate = leaf[1:]
    while "." in candidate:
        candidate = candidate.rsplit(".", 1)[0]
        yield candidate
        yield f".{candidate}"


def _splits_below(segments: tuple[str, ...], own: BooleyDirClass | None) -> bool:
    """Return whether a moved row below *segments* has a class other than *own*.

    Top-level folders carry one uniform class and never split. An unclassified
    directory (*own* is ``None``) is a container: any moved row below it splits it.
    """
    if not segments or segments[0] in _FOLDER_CLASSES:
        return False
    for pattern, row in MOVED_BOOLEY_DIR_PATHS.items():
        pattern_segments = pattern.rstrip("/").split("/")
        if len(pattern_segments) <= len(segments) or row.booley_class is own:
            continue
        if all(
            fnmatchcase(part, seg) for part, seg in zip(segments, pattern_segments, strict=False)
        ):
            return True
    return False


def is_booley_reserved_path(relative: str) -> bool:
    """Return whether *relative* is classified by Booley or splits a Booley path below it."""
    stripped = relative.strip("/")
    if not stripped:
        return False
    segments = tuple(stripped.split("/"))
    return _class_of(segments) is not None or _splits_below(segments, None)


def iter_booley_dir(root: Path) -> Iterator[tuple[str, BooleyDirClass | None]]:
    """Yield the top-most entries of a Booley Directory whose whole subtree has one class.

    Paths are ``/``-separated and relative to *root*; ``None`` marks an entry no
    folder, root file, or moved path covers. A real directory is entered only
    when a deeper moved row gives part of it another class (``runtime/doctor/``
    holds ``runtime/doctor/core-resolve/``) or when it is an unclassified
    container (``runtime/``); a classified subtree is never walked. Symlinks are
    leaves. Entries come in sorted order.

    Raises:
        OSError: *root* or a walked directory cannot be listed.
    """
    yield from _walk(root, ())


def _walk(directory: Path, prefix: tuple[str, ...]) -> Iterator[tuple[str, BooleyDirClass | None]]:
    with os.scandir(directory) as entries:
        children = sorted(entries, key=lambda entry: entry.name)
    for child in children:
        segments = (*prefix, child.name)
        own = _class_of(segments)
        if (
            child.is_dir(follow_symlinks=False)
            and not is_link_or_junction(child)
            and _splits_below(segments, own)
        ):
            yield from _walk(Path(child.path), segments)
        else:
            yield "/".join(segments), own
