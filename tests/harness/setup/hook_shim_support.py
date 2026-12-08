"""The Project Git hooks older Booley versions installed, as their literal bytes.

The shims under ``data/`` are what v0.4.0 through v0.5.1 wrote for a Project whose Booley
Directory is ``.booley/``, so a change to the recognizer cannot silently stop matching them.
"""

from __future__ import annotations

from pathlib import Path

from booley.harness.setup.project_git_hook_reconcile import BUNDLE_NAME

SHIMS = Path(__file__).parent / "data" / "project-git-hook-shims"


def shim(name: str) -> bytes:
    """The bytes of the *name* shim, whatever newline style the checkout used."""
    return (SHIMS / name).read_bytes().replace(b"\r\n", b"\n")


def write_hook(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    path.chmod(0o755)


def install_old_hooks(root: Path, *, hooks_dir: Path | None = None) -> Path:
    """Install both shims in *root*; return the hooks directory.

    The bundle is a stand-in script that exits 0, so a shim that finds it lets a push
    through and a shim that does not refuses the push.
    """
    hooks = hooks_dir or root / ".git" / "hooks"
    for name in ("commit-msg", "pre-push"):
        write_hook(hooks / name, shim(name))
    bundle = root / ".booley" / ".managed" / BUNDLE_NAME
    bundle.parent.mkdir(parents=True, exist_ok=True)
    bundle.write_bytes(b"raise SystemExit(0)\n")
    return hooks
