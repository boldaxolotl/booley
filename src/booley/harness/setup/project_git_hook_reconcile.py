"""Retire the Project Git hooks older Booley versions installed.

Only a hook whose bytes equal what those versions wrote for this checkout is removed;
every other hook stays and is named to the user, and the bundle stays while one of them
still mentions it. A hooks directory outside the Git directory may serve other
repositories, so nothing in it changes.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import stat
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.core.config_paths import resolve_toml
from booley.core.sandbox_detection import sandbox_doctor
from booley.harness.setup.common import InitContext, current, err, ok, skip, warn
from booley.runtime.git_environment import inherited_git_environment
from booley.runtime.sandbox_apply import shell_command

HOOK_NAMES = ("commit-msg", "pre-push")
BUNDLE_NAME = "project-git-hooks.pyz"

# LF-normalized SHA-256 of every file v0.2.0 through v0.2.15 copied into the Booley
# Directory's hooks/.
_LEGACY_MANAGED_HOOKS: dict[str, frozenset[str]] = {
    "boundary.py": frozenset({"1688d3a8e7540ad8afafc2e85ea80631590f5f58acb12a04da758dd85d24ef54"}),
    "checkout_role.py": frozenset(
        {
            "32ac9f4d78c55c4968bb2b3bfe8263ccb107f47b57ac1704dc329c2e6b7577c3",
            "7eabe42468584cc339e2f53868598ebe6c623e17fca1f8ead29fc5c57fd4e0dc",
        }
    ),
    "run_command.py": frozenset(
        {"e36d6bcdeb392b5737f10fb5b01af477a6339a03b6496c16af3c90051bf03985"}
    ),
    "commit_msg_utils.py": frozenset(
        {
            "4f46e0ed24ecd0156c5b3ea11342662525408cf91a4532361764c284fc47488a",
            "fdeb83f64d539e961f76672a8051fa44be78b86942a57e8aa8f098e49f6ccca0",
        }
    ),
    "validate_commit_msg.py": frozenset(
        {
            "2c412f28f1402461f9c85d48d1f3d624fd8b1377bd7be3650793f41ed38e589e",
            "dcc088eecae90a2c02263d54006d6c56c46487dfb771326b2b426553a290f06e",
        }
    ),
    "commit_msg_hook.py": frozenset(
        {
            "cfbfe248cc5539a24e11487f4c2ba98ca39dc08707d2fbf39a160e6817767803",
            "ee2746ddc92d3d9276d9dbd211b6db65bc2f605ffb8e1050577f28b038384f73",
        }
    ),
    "pre_push_hook.py": frozenset(
        {
            "81fedffab9dd9013f5d4b3e43659f461bc5f2f35d5049fae7dad59941e033a38",
            "a753d096aa9e3d7160cb3ef641e750021d08fe4ac735a6e273264f42b7ca25bf",
            "d945334f4f6d6cdd5032400f13afef0ea5f2cac0fee79dd57e9f97630b92419a",
            "eebce18f841ec141b6b631814511204745b2fb8061a2bea3b9992740ff6daf4e",
        }
    ),
}


@dataclass(frozen=True, slots=True)
class _Action:
    """One pending change; the planner emits them in apply order."""

    # remove-shim, restore-backup, remove-bundle, remove, rename, rmdir, or keep
    kind: str
    path: Path
    detail: str
    backup: Path | None = None


@dataclass(frozen=True, slots=True)
class _Manual:
    """Something Booley leaves in place for the user to resolve."""

    path: Path
    message: str
    fix: str


@dataclass(frozen=True, slots=True)
class HookRetirement:
    """What retiring the Project Git hooks changes, and what it leaves to the user."""

    actions: tuple[_Action, ...]
    manual: tuple[_Manual, ...]


def _shell_bundle_resolution(project_root: Path, bundle_path: Path) -> str:
    """Resolve a checkout-local bundle, including a secondary worktree."""
    root = project_root.resolve()
    physical = bundle_path.resolve()
    try:
        relative = physical.relative_to(root).as_posix()
    except ValueError:
        return f"BUNDLE={shlex.quote(str(bundle_path.resolve()))}\n"
    return (
        f'BUNDLE="$ROOT/{relative}"\n'
        'if [ ! -f "$BUNDLE" ]; then\n'
        '    COMMON=$(cd "$ROOT" && git rev-parse --path-format=absolute '
        "--git-common-dir 2>/dev/null) || COMMON=\n"
        '    case "$COMMON" in\n'
        "        '') ;;\n"
        f'        /*) BUNDLE="$(dirname "$COMMON")/{relative}" ;;\n'
        f'        [A-Za-z]:/*) BUNDLE="$(dirname "$COMMON")/{relative}" ;;\n'
        f'        *) BUNDLE="$(dirname "$ROOT/$COMMON")/{relative}" ;;\n'
        "    esac\n"
        "fi\n"
    )


def _build_hook_delegator_body(
    project_root: Path, bundle_path: Path, bundle_command: str, purpose: str, *, fail_open: bool
) -> str:
    """Rebuild one shell adapter exactly as older versions installed it."""
    owner_marker = "commit_msg_hook.py" if bundle_command == "commit-msg" else "pre_push_hook.py"
    missing_exit = 0 if fail_open else 1
    missing = (
        f"    echo 'booley {BUNDLE_NAME} {bundle_command}: bundle not found at' \"$BUNDLE\" >&2\n"
    )
    if fail_open:
        missing += (
            "    echo 'Skipping this local commit; run `booley init` to restore the bundle.' >&2\n"
        )
    else:
        missing += "    echo 'This guard cannot approve a push it could not check; the push is REFUSED.' >&2\n"
        missing += "    echo 'Restore it with `booley init`.' >&2\n"
    missing += f"    exit {missing_exit}\n"
    return (
        "#!/bin/sh\n"
        f"# Booley {purpose}.\n"
        f"# Managed bundle: {BUNDLE_NAME}; command: {bundle_command}; owner: {owner_marker}\n"
        f"ROOT=$(git rev-parse --show-toplevel) || {{ echo 'booley {BUNDLE_NAME} "
        f"{bundle_command}: repository root not found' >&2; exit {missing_exit}; }}\n"
        + _shell_bundle_resolution(project_root, bundle_path)
        + 'if [ ! -f "$BUNDLE" ]; then\n'
        + missing
        + "fi\n"
        + "# Probe the same isolated interpreter mode used for the real invocation.\n"
        + "PY=\n"
        + "for cand in python3 python; do\n"
        + "    if \"$cand\" -I -S -c '' >/dev/null 2>&1; then PY=$cand; break; fi\n"
        + "done\n"
        + "if [ -z \"$PY\" ] && py -3 -I -S -c '' >/dev/null 2>&1; then PY='py -3'; fi\n"
        + 'if [ -z "$PY" ]; then\n'
        + f"    echo 'booley {BUNDLE_NAME} {bundle_command}: no usable isolated Python found "
        + "(tried python3, python, py -3)' >&2\n"
        + "    exit 1\n"
        + "fi\n"
        + f'exec $PY -I -S "$BUNDLE" {bundle_command} "$@"\n'
    )


def _build_commit_msg_hook_body(project_root: Path, bundle_path: Path) -> str:
    """Rebuild the fail-open commit-msg adapter."""
    return _build_hook_delegator_body(
        project_root, bundle_path, "commit-msg", "commit-msg policy adapter", fail_open=True
    )


def _build_pre_push_hook_body(project_root: Path, bundle_path: Path) -> str:
    """Rebuild the fail-closed pre-push adapter."""
    return _build_hook_delegator_body(
        project_root, bundle_path, "pre-push", "pre-push leak-guard adapter", fail_open=False
    )


def _managed_bytecode(cache_dir: Path) -> list[Path]:
    """Return only bytecode for the seven retired source module names."""
    if not cache_dir.is_dir():
        return []
    stems = {Path(name).stem for name in _LEGACY_MANAGED_HOOKS}
    return sorted(
        path
        for path in cache_dir.iterdir()
        if path.is_file() and path.suffix == ".pyc" and path.name.split(".", 1)[0] in stems
    )


def _legacy_action(path: Path) -> _Action | None:
    """Decide what migration does with one retired hook file name."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    backup = path.with_name(f"{path.name}.pre-booley")
    if not stat.S_ISREG(mode):
        return _Action("keep", path, f"preserve unrecognized legacy path {path.name}")
    data = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    if hashlib.sha256(data).hexdigest() in _LEGACY_MANAGED_HOOKS[path.name]:
        return _Action("remove", path, f"remove legacy {path.name}")
    if not os.path.lexists(backup):
        return _Action("rename", path, f"rename divergent {path.name} to {backup.name}")
    return _Action("keep", path, f"keep divergent {path.name}: {backup.name} already exists")


def _legacy_actions(booley_dir: Path) -> list[_Action]:
    """Return pending retired-hook migration changes: legacy files, bytecode, cache dir."""
    hooks = booley_dir_parts.HOOKS.under(booley_dir)
    legacy = (_legacy_action(hooks / name) for name in _LEGACY_MANAGED_HOOKS)
    actions = [action for action in legacy if action is not None]
    cache = hooks / "__pycache__"
    bytecode = _managed_bytecode(cache)
    actions.extend(
        _Action("remove", path, f"remove managed bytecode {path.name}") for path in bytecode
    )
    if bytecode and set(cache.iterdir()) <= set(bytecode):
        actions.append(_Action("rmdir", cache, "remove empty hooks/__pycache__"))
    return actions


def _git_directories(project_root: Path) -> tuple[Path, Path] | None:
    """The Git common directory and effective hooks directory, or ``None`` outside Git."""
    result = subprocess.run(
        ["git", "-C", str(project_root), "rev-parse", "--git-common-dir", "--git-path", "hooks"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
        env=inherited_git_environment(),
    )
    lines = result.stdout.splitlines()
    if result.returncode != 0 or len(lines) != 2:
        return None
    common, hooks = ((project_root / line).resolve() for line in lines)
    return common, hooks


def _mentions_bundle(path: Path) -> bool:
    """Whether the hook at *path* (a link is read through) names the bundle."""
    return path.is_file() and BUNDLE_NAME.encode() in path.read_bytes()


def _is_shim(path: Path, shim: bytes) -> bool:
    return not path.is_symlink() and path.is_file() and path.read_bytes() == shim


def _backups(hooks_dir: Path, name: str) -> list[Path]:
    """The backups of *name* that older versions made before replacing a hook."""
    pattern = re.compile(rf"{re.escape(name)}\.pre-booley(\.[0-9]+)?")
    if not hooks_dir.is_dir():
        return []
    return sorted(path for path in hooks_dir.iterdir() if pattern.fullmatch(path.name))


def _shared_items(hook: Path, shim: bytes, backups: list[Path]) -> list[_Manual]:
    fix = "remove the Booley shim and restore your hook yourself; other repositories may use it"
    found = [hook] if _mentions_bundle(hook) or _is_shim(hook, shim) else []
    return [
        _Manual(path, f"{path.name} is in a hooks directory outside this repository", fix)
        for path in (*found, *backups)
    ]


def _backup_items(hook: Path, backups: list[Path]) -> list[_Manual]:
    fix = f"restore one of these to {hook.name} by hand, or delete them"
    return [
        _Manual(path, f"{path.name} is a hook Booley backed up and did not restore", fix)
        for path in backups
    ]


def _plan_hook(hook: Path, shim: bytes) -> tuple[list[_Action], list[_Manual]]:
    """Plan one hook name in a hooks directory this repository owns."""
    backups = _backups(hook.parent, hook.name)
    if not _is_shim(hook, shim):
        manual = _backup_items(hook, backups)
        if _mentions_bundle(hook):
            message = f"{hook.name} runs Booley's old bundle but is not Booley's own shim"
            fix = f"delete {hook} or remove its {BUNDLE_NAME} lines"
            manual.insert(0, _Manual(hook, message, fix))
        return [], manual
    only = backups[0] if len(backups) == 1 else None
    if only and not only.is_symlink() and only.is_file() and not _mentions_bundle(only):
        detail = f"replace Booley's {hook.name} shim with your {only.name}"
        return [_Action("restore-backup", hook, detail, only)], []
    action = _Action("remove-shim", hook, f"remove Booley's {hook.name} shim")
    return [action], _backup_items(hook, backups)


def _tracking_git(directory: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Inspect the owning repository without ambient repository overrides."""
    env = inherited_git_environment()
    env["LC_ALL"] = "C"
    return subprocess.run(
        ["git", "-C", str(directory), "--literal-pathspecs", *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
        env=env,
    )


def _untrack_command(bundle: Path) -> str | None:
    """The command that untracks the literal bundle, only when it is in an index."""
    project = bundle.parent.parent.resolve()
    ancestor = next(path for path in (project, *project.parents) if path.is_dir())
    owner_probe = _tracking_git(ancestor, "rev-parse", "--show-toplevel")
    if owner_probe.returncode:
        if (
            owner_probe.stderr.strip()
            == "fatal: not a git repository (or any of the parent directories): .git"
        ):
            return None
        raise RuntimeError(owner_probe.stderr.strip() or "Git owner discovery failed")
    if not owner_probe.stdout.strip():
        raise RuntimeError("Git owner discovery returned an empty repository root")
    owner = Path(owner_probe.stdout.strip()).resolve()
    # The index records the entry itself, so a symlinked bundle is not followed.
    relative = (bundle.parent.resolve() / bundle.name).relative_to(owner).as_posix()
    tracked = _tracking_git(owner, "ls-files", "--error-unmatch", "--", relative)
    if tracked.returncode == 1:
        return None
    if tracked.returncode:
        raise RuntimeError(tracked.stderr.strip() or "Git bundle index inspection failed")
    return shell_command(["git", "-C", str(owner), "rm", "--cached", "--", relative])


def _plan_bundle(bundle: Path, hook_in_use: bool) -> _Action | _Manual | None:
    """Remove the bundle only when it is untracked and no hook still mentions it."""
    if not os.path.lexists(bundle):
        return None
    try:
        command = _untrack_command(bundle)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        message = f"Could not inspect Git tracking of {BUNDLE_NAME}: {exc}"
        return _Manual(bundle, message, "inspect Git tracking, then delete the bundle yourself")
    if command:
        message = f"{BUNDLE_NAME} is tracked by Git"
        return _Manual(bundle, message, f"untrack it with: {command}, then commit its removal")
    if hook_in_use:
        message = f"{BUNDLE_NAME} is kept while a hook still runs it"
        return _Manual(bundle, message, "resolve those hooks, then run `booley init` again")
    return _Action("remove-bundle", bundle, f"remove {BUNDLE_NAME}")


def inspect_hook_retirement(project_root: Path) -> HookRetirement | None:
    """Plan the retirement without changing anything; ``None`` outside a Git work tree."""
    directories = _git_directories(project_root)
    if directories is None:
        return None
    common, hooks_dir = directories
    bundle = (
        BooleyPaths.from_ambient(project_root).path(booley_dir_parts.MANAGED_HOOK_BUNDLE)
        / BUNDLE_NAME
    )
    shims = (
        _build_commit_msg_hook_body(project_root, bundle),
        _build_pre_push_hook_body(project_root, bundle),
    )
    actions: list[_Action] = []
    manual: list[_Manual] = []
    hook_in_use = False
    for name, body in zip(HOOK_NAMES, shims, strict=True):
        hook, shim = hooks_dir / name, body.encode("utf-8")
        if hooks_dir.is_relative_to(common):
            hook_actions, hook_manual = _plan_hook(hook, shim)
        else:
            hook_actions, hook_manual = [], _shared_items(hook, shim, _backups(hooks_dir, name))
        hook_in_use |= not hook_actions and _mentions_bundle(hook)
        actions += hook_actions
        manual += hook_manual
    planned = _plan_bundle(bundle, hook_in_use)
    if isinstance(planned, _Action):
        actions.append(planned)
    elif planned is not None:
        manual.append(planned)
    return HookRetirement(tuple(actions), tuple(manual))


def _apply(action: _Action) -> None:
    """Carry out one planned change; a rerun resumes after any failure."""
    if action.kind == "restore-backup" and action.backup is not None:
        # One atomic replace: no moment leaves the hook slot without either file.
        action.backup.replace(action.path)
    elif action.kind in ("remove-shim", "remove"):
        action.path.unlink()
    elif action.kind == "remove-bundle":
        action.path.unlink()
        if not any(action.path.parent.iterdir()):
            action.path.parent.rmdir()
    elif action.kind == "rmdir":
        action.path.rmdir()
    elif action.kind == "rename":
        action.path.rename(action.path.with_name(f"{action.path.name}.pre-booley"))
        warn(f"renamed divergent legacy hook {action.path.name} to {action.path.name}.pre-booley")
    else:
        warn(action.detail)


def _without_tracked_rewrites(actions: list[_Action]) -> list[_Action]:
    """Leave legacy-hook changes, which can rewrite tracked content, for host init."""
    return [
        _Action("keep", action.path, f"left for host init: {action.detail}")
        if action.kind in {"remove", "rename", "rmdir"}
        else action
        for action in actions
    ]


def _report(ctx: InitContext, actions: list[_Action], manual: tuple[_Manual, ...]) -> None:
    """Apply (or preview) *actions* and record the outcome with every manual item."""
    left = [f"{item.message}: {item.fix}" for item in manual]
    if ctx.check_only:
        detail = "; ".join([*(action.detail for action in actions), *left])
        warn(detail)
        ctx.record("project_git_hooks", "warn", detail)
        return
    for action in actions:
        _apply(action)
    removed = any(action.kind != "keep" for action in actions)
    if removed:
        ok("removed Booley's Project Git hooks; your own hooks were preserved")
    for item in left:
        warn(item)
    if left:
        ctx.record("project_git_hooks", "warn", "; ".join(left))
    else:
        ctx.record("project_git_hooks", "ok", "removed" if removed else "left in place")


def _stealth_declared(project_root: Path) -> bool:
    """Whether the Main ``booley.toml`` still declares ``[stealth]``."""
    try:
        main_toml = resolve_toml(BooleyPaths.from_ambient(project_root).common_dir)
        data = tomllib.loads(main_toml.read_text(encoding="utf-8"))
    except (
        FileNotFoundError,
        OSError,
        UnicodeDecodeError,
        tomllib.TOMLDecodeError,
        ValueError,
        RuntimeError,
    ):
        return False
    return "stealth" in data


def step_project_git_hooks(ctx: InitContext) -> None:
    """Remove the Project Git hooks, their bundle, and the retired hook files."""
    ctx.step_banner("Project Git-hook retirement")
    if _stealth_declared(ctx.project_root):
        # `session refresh` runs despite the refusal; the guards stay until the user decides.
        detail = (
            f"Project Git hooks kept while booley.toml declares [stealth]; run {sandbox_doctor()}"
        )
        warn(detail)
        ctx.record("project_git_hooks", "warn", detail)
        return
    try:
        retirement = inspect_hook_retirement(ctx.project_root)
        if retirement is None:
            skip("Project Root is not a git repo — Project Git hooks skipped")
            ctx.record("project_git_hooks", "skip", "not a git repo")
            return
        legacy = _legacy_actions(BooleyPaths.from_ambient(ctx.project_root).checkout_dir)
        if ctx.preserve_tracked_content:
            legacy = _without_tracked_rewrites(legacy)
        actions = [*retirement.actions, *legacy]
        if not actions and not retirement.manual:
            current("no Booley Project Git hooks installed")
            ctx.record("project_git_hooks", "current", "current")
            return
        _report(ctx, actions, retirement.manual)
    except subprocess.TimeoutExpired:
        skip("could not resolve Git hooks path within 10 seconds")
        ctx.record("project_git_hooks", "skip", "Git hooks path resolution timed out")
    except (OSError, RuntimeError, ValueError) as exc:
        err(f"Project Git-hook retirement failed: {exc}")
        ctx.record("project_git_hooks", "err", str(exc))
