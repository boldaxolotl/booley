"""Reconcile cleans up what an older Booley's projection publication left behind."""

from __future__ import annotations

import json
from pathlib import Path

from booley.fusesoc.core_projection import projected_core_path, reconcile_projected_cores


def test_reconcile_sweeps_the_temporary_of_a_killed_older_publication(tmp_path: Path) -> None:
    cores = tmp_path / ".booley" / "cores"
    cores.mkdir(parents=True)
    (tmp_path / ".booley" / "booley.toml").write_text(
        "[stealth]\nenabled = true\n", encoding="utf-8"
    )
    core = cores / "demo.core"
    core.write_text("CAPI=2:\nname: booley::demo:0\n", encoding="utf-8")
    leftover = tmp_path / f".{projected_core_path(tmp_path, core).name}.0123456789abcdef"
    leftover.write_text("partial", encoding="utf-8")
    state = tmp_path / ".booley" / "tmp" / "core-projection-publication"
    state.mkdir(parents=True)
    (state / "pending.json").write_text(
        json.dumps({"temporary": str(leftover), "content": "partial content", "created": None}),
        encoding="utf-8",
    )

    reconcile_projected_cores(tmp_path)

    assert not leftover.exists()
