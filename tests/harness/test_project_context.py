"""The Project context resolver: one entry point selects each command's Project Root."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from booley.harness import booley as cli
from booley.runtime.runtime_context import RuntimeLocation
from tests.sandbox_venue_fake import place


def _git_checkout(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / ".git").mkdir()
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")


def _build_layout(layout: str, tmp_path: Path) -> Path:
    """Create *layout* below *tmp_path* and return the directory the command runs in."""
    root = tmp_path / "work"
    if layout == "plain":
        root.mkdir()
        return root
    _git_checkout(root)
    if layout in {"project", "source"}:
        (root / ".booley").mkdir()
    if layout == "source":
        (root / "pyproject.toml").write_text("[tool.booley]\nsource_checkout = true\n")
    return root


@pytest.mark.parametrize(
    ("argv", "layout", "expected", "features_apply"),
    [
        (["targets"], "project", "root", True),
        (["cheat"], "project", None, False),
        (["bootstrap"], "plain", "cwd", False),
        (["targets"], "git-only", "ProjectRequiredError", False),
        (["targets"], "source", "SourceCheckoutProjectError", False),
        (["session", "down", "--project", "{deleted}"], "plain", "deleted", False),
    ],
    ids=[
        "required",
        "optional",
        "independent",
        "no-project",
        "source-checkout",
        "deleted-project",
    ],
)
def test_one_resolver_selects_each_binding(
    argv, layout, expected, features_apply, tmp_path, monkeypatch
):
    """Every binding kind, and the two refusals, come out of one resolver call."""
    from booley.core.checkout_role import SourceCheckoutProjectError
    from booley.harness import project_context

    root = _build_layout(layout, tmp_path)
    monkeypatch.chdir(root)
    for variable in ("BOOLEY_DIR", "RTL_PROJECT_ROOT", "BOOLEY_CONTAINER"):
        monkeypatch.delenv(variable, raising=False)
    deleted = (tmp_path / "gone").resolve()
    if expected == "cwd":
        # Any discovery would raise here: an Independent command must not discover.
        monkeypatch.setenv("RTL_PROJECT_ROOT", str(tmp_path / "missing"))
    argv = [str(deleted) if word == "{deleted}" else word for word in argv]
    monkeypatch.setattr(sys, "argv", ["booley", *argv])
    place(monkeypatch, RuntimeLocation.HOST)
    args = cli._parse_cli()

    refusals = {
        "ProjectRequiredError": project_context.ProjectRequiredError,
        "SourceCheckoutProjectError": SourceCheckoutProjectError,
    }
    if expected in refusals:
        with pytest.raises(refusals[expected]):
            project_context.resolve_project_context(args.command, args)
        return
    context = project_context.resolve_project_context(args.command, args)
    expected_root = {"root": root, "cwd": root, "deleted": deleted, None: None}[expected]
    assert context.root == (expected_root.resolve() if expected_root else None)
    assert context.features_apply is features_apply
