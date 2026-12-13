from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from booley.core.booley_dir import BooleyPaths
from booley.flows.sim import coverage_flow_context


def test_context_uses_checkout_local_legacy_config_over_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "checkout"
    local = root / ".booley"
    override = tmp_path / "override"
    (local / "config").mkdir(parents=True, exist_ok=True)
    override.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    (local / "config" / "pipeline.toml").write_text(
        '[coverage.waivers]\nanchor = "rtl_repository"\ndirectory = "approved-waivers"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("BOOLEY_DIR", str(override))
    assert BooleyPaths.from_ambient().checkout_dir == override
    monkeypatch.setattr(coverage_flow_context, "load_test_configuration_field", lambda *_args: {})

    context = coverage_flow_context.coverage_project_context(root)

    assert context.project_data_repository == local / "config"
    assert context.waiver_config is not None
    assert context.waiver_config.anchor == "rtl_repository"
    assert context.waiver_config.directory == "approved-waivers"
