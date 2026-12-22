"""Worktree-removal steps from ``test_doctor.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import os

import pytest

from booley.core.host_shell import quote_arg
from booley.harness import layout_preconditions
from booley.runtime.worktrees import WorktreeEntry
from tests.harness.test_doctor import _follow_layout_steps, _layout_finding, _layout_project


def test_worktree_commands_quote_a_path_with_a_space(tmp_path, monkeypatch):
    """The printed Git commands work for a Project in a folder whose name holds a space."""
    root = _layout_project(tmp_path, monkeypatch, "worktrees/w1", folder="my project")
    sealed = root / ".booley" / "worktrees" / "w1" / "sealed"
    sealed.mkdir()
    (sealed / "sim.bin").write_bytes(b"kept build\n")
    with (root / ".git" / "info" / "exclude").open("a", encoding="utf-8", newline="\n") as out:
        out.write("sealed/\n")
    if os.name != "nt":  # A kept Simulation Record build is sealed read-only.
        (sealed / "sim.bin").chmod(0o444)
        sealed.chmod(0o555)

    fix = _layout_finding(root).fix

    assert "git worktree unlock '" in fix and "my project" in fix
    _follow_layout_steps(fix, root)
    assert _layout_finding(root) is None


_CHMOD_PHRASE = (
    "`chmod -R u+w {target}` (if it holds a read-only build a Simulation Record kept), then "
)


@pytest.mark.parametrize("host", ["posix", "nt"])
def test_only_posix_makes_a_present_worktree_writable_before_removal(tmp_path, monkeypatch, host):
    """A present worktree's removal step is preceded by `chmod` on POSIX; a gone one never is."""
    booley_dir = tmp_path / ".booley"
    kept, gone = booley_dir / "worktrees" / "kept", booley_dir / "worktrees" / "gone"
    kept.mkdir(parents=True)
    with monkeypatch.context() as patched:
        patched.setattr(os, "name", host)
        kept_step, gone_step = layout_preconditions.worktree_steps(
            [WorktreeEntry(kept), WorktreeEntry(gone)], booley_dir, moved=False
        )
        quoted_kept, quoted_gone = quote_arg(str(kept)), quote_arg(str(gone))
    chmod = _CHMOD_PHRASE.format(target=quoted_kept)
    if host == "posix":
        assert f"remove it with {chmod}`git worktree remove {quoted_kept}`" in kept_step
    else:
        assert "chmod" not in kept_step
        assert f"remove it with `git worktree remove {quoted_kept}`" in kept_step
    assert gone_step == (
        f"`{gone}` is a registered Git worktree whose folder is gone: "
        f"`git worktree remove {quoted_gone}` "
        "(do not prune: that drops every missing registration)."
    )
