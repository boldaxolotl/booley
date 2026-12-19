"""Cases from ``test_init_agent_selection.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import pytest

from tests.conftest import symlink_or_skip
from tests.harness.init_agent_support import project_config, seed_init, stub_host_images
from tests.harness.test_init_agent_selection import _empty_host  # noqa: F401  autouse fixture


@pytest.mark.parametrize("check_only", [False, True])
def test_agent_config_refuses_symlinked_booley_toml(tmp_path, monkeypatch, capsys, check_only):
    destination = tmp_path / "outside.toml"
    destination.write_bytes(b"# elsewhere\n")
    config = project_config(tmp_path)
    symlink_or_skip(config, destination)
    planted_target = config.readlink()
    stub_host_images(monkeypatch)

    seed_init(tmp_path, check_only=check_only, auth="api_key")

    assert destination.read_bytes() == b"# elsewhere\n"
    assert config.readlink() == planted_target
    captured = capsys.readouterr()
    assert "refusing symlinked" in captured.out + captured.err
