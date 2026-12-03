"""Remove recognized legacy Sandbox identities from the mounted Project Root."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

from booley.core.sandbox_layout import BOOLEY_DIR_TARGET
from booley.runtime.incontainer_git_identity import (
    GitIdentity,
    GitIdentityError,
    _worktree_config_path,
    load_git_identity,
)


def _config(checkout: Path, target: Path, *args: str) -> subprocess.CompletedProcess[str]:
    # Read direct file contents; neither command-scope settings nor includes
    # may turn a human file into a recognized agent identity.
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_CONFIG_")
    }
    try:
        return subprocess.run(
            ["git", "-C", str(checkout), "config", "--file", str(target), "--no-includes", *args],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitIdentityError(f"cannot inspect legacy worktree identity: {exc}") from exc


def _values(checkout: Path, target: Path, key: str) -> list[str]:
    result = _config(checkout, target, "--get-all", key)
    if result.returncode not in (0, 1):
        raise GitIdentityError(f"cannot read legacy worktree config: {result.stderr.strip()}")
    return result.stdout.splitlines() if result.returncode == 0 else []


def _remove_pair(checkout: Path, staged: Path) -> None:
    nested_lock = staged.with_name(staged.name + ".lock")
    if nested_lock.exists() or nested_lock.is_symlink():
        raise GitIdentityError(
            f"cannot stage legacy identity cleanup: existing lock {nested_lock}"
        )
    try:
        for key in ("user.name", "user.email"):
            result = _config(checkout, staged, "--unset-all", key)
            if result.returncode != 0:
                raise GitIdentityError(
                    f"cannot stage legacy identity cleanup: {result.stderr.strip()}"
                )
    finally:
        # The outer Git lock excludes other writers to this private staging file.
        # A killed Git subprocess can leave its own nested staging lock behind.
        nested_lock.unlink(missing_ok=True)


def cleanup_git_identity(checkout: Path, identity: GitIdentity) -> None:
    """Atomically remove one complete recognized pair, preserving other Git settings."""
    target = _worktree_config_path(checkout)
    lock = target.with_name(target.name + ".lock")
    if not target.exists() and not target.is_symlink():
        return
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError as exc:
        raise GitIdentityError(f"cannot acquire Git config lock {lock}: {exc}") from exc
    published = False
    try:
        with os.fdopen(descriptor, "wb") as stream:
            mode = target.lstat().st_mode
            if not stat.S_ISREG(mode):
                raise GitIdentityError(f"legacy worktree config is not a regular file: {target}")
            names = _values(checkout, target, "user.name")
            emails = _values(checkout, target, "user.email")
            recognized = {(identity.name, identity.email), ("Dev", "dev@localhost")}
            if len(names) != 1 or len(emails) != 1 or (names[0], emails[0]) not in recognized:
                return
            with target.open("rb") as source:
                shutil.copyfileobj(source, stream)
            os.fchmod(stream.fileno(), stat.S_IMODE(mode))
        _remove_pair(checkout, lock)
        lock.replace(target)
        published = True
    except OSError as exc:
        raise GitIdentityError(f"cannot clean legacy worktree identity: {exc}") from exc
    finally:
        if not published:
            lock.unlink(missing_ok=True)


def main() -> None:
    """Clean the designated Interactive Project Root, never a Ticket apply path."""
    from booley.runtime.incontainer_setup import invalidate_seeded_sandbox_login_markers

    invalidate_seeded_sandbox_login_markers()
    booley_dir = Path(os.environ.get("BOOLEY_DIR", BOOLEY_DIR_TARGET))
    checkout = Path(os.environ.get("BOOLEY_GIT_CHECKOUT", Path.cwd()))
    cleanup_git_identity(checkout, load_git_identity(booley_dir))


if __name__ == "__main__":
    main()
