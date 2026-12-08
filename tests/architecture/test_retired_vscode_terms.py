"""Guard retired VS Code and Dev Containers names out of source, data, and CI (#6100)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple

from booley.presentation import colors
from booley.runtime import sandbox_apply
from booley.runtime.session import session_runtime
from tests.source_checkout_support import source_checkout_files

_ROOT = Path(__file__).resolve().parents[2]
_SCAN_DIRS = ("src", "crates", ".github")
# Generated test-ID timing models whose keys include existing test names.
_GENERATED_TIMING_MODELS = frozenset(
    {".github/ci/linux-test-timings.json", ".github/ci/windows-test-timings.json"}
)
_VSCODE_TERMS = re.compile(
    r"vs[\s_-]*code|vsix|dev[\s_-]+containers?|devcontainers|reopen[\s_-]+in[\s_-]+container|rebuild[\s_-]+container",
    re.IGNORECASE,
)


class _AllowEntry(NamedTuple):
    count: int
    reason: str


_ALLOWLIST: dict[str, _AllowEntry] = {
    ".github/contracts/session-runtime.toml": _AllowEntry(
        2, "Image contract absent_paths verifying removed VSIX extensions are not bundled (#6097)."
    ),
    "src/booley/core/docker_cli.py": _AllowEntry(
        1,
        "Comment on DEVCONTAINER_FOLDER_LABEL naming the Dev Containers label used to detect leftover containers (#6099).",
    ),
    "src/booley/harness/booley.py": _AllowEntry(
        2, "Refusal message for `booley session prepare` blocking Reopen in Container (#6098)."
    ),
    "src/booley/harness/host_diagnostics.py": _AllowEntry(
        7, "Doctor host-side leftover Dev Containers container check (#6099)."
    ),
    "src/booley/presentation/colors.py": _AllowEntry(
        1, "Comment listing Windows terminals with ANSI support (WT, ConEmu, VSCode)."
    ),
    "src/booley/runtime/session/__init__.py": _AllowEntry(
        7, "Re-exports leftover Dev Containers detection helpers from session_admission (#6099)."
    ),
    "src/booley/runtime/session/session_admission.py": _AllowEntry(
        9, "Detects and refuses leftover Dev Containers containers (#6099)."
    ),
    "src/booley/runtime/session/session_refresh.py": _AllowEntry(
        1,
        "Calls refuse_devcontainers_containers to block refresh while leftover Dev Containers containers run (#6099).",
    ),
    "src/booley/runtime/session/session_runtime.py": _AllowEntry(
        10,
        "DevContainersContainerError and refuse_devcontainers_containers leftover-container refusal (#6099).",
    ),
}


def test_no_source_data_or_ci_names_retired_vscode_terms() -> None:
    for path, entry in _ALLOWLIST.items():
        assert entry.count > 0, f"allowlist entry for {path} must have count > 0"
        assert entry.reason.strip(), f"allowlist entry for {path} must state its reason"

    counts: dict[str, int] = {}
    for path in source_checkout_files(_ROOT, *_SCAN_DIRS):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(_ROOT).as_posix()
        if rel in _GENERATED_TIMING_MODELS:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        hits = len(_VSCODE_TERMS.findall(text))
        if hits:
            counts[rel] = hits

    assert counts == {path: entry.count for path, entry in _ALLOWLIST.items()}


def test_retired_vscode_symbols_are_removed() -> None:
    assert not hasattr(sandbox_apply, "Attachment")
    assert not hasattr(sandbox_apply, "REBUILD_CONTAINER")
    assert not hasattr(session_runtime, "sandbox_attachment")
    assert not hasattr(colors, "in_vscode")
