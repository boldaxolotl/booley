"""Retired-configuration refusal keeps ``[jobs]`` admission checks after dropping ``[goals]``."""

from __future__ import annotations

from pathlib import Path

import pytest


def test_goals_section_is_no_longer_refused_while_jobs_helpers_stay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.config import retired
    from booley.core import booley_dir as booley_dir_module

    for removed in (
        "has_goals_section",
        "goals_section_spans",
        "goals_section_action",
        "goals_section_location",
        "goals_section_fix",
    ):
        assert not hasattr(retired, removed), f"{removed} still exists"

    assert retired.TABLE_HEADER.match("[jobs]") is not None
    assert retired.normalized_name(' "jobs" . max_heavy ') == "jobs.max_heavy"
    assert retired.opens_multiline_string('a = """x""" # """') is None
    assert retired.opens_multiline_string("a = 'it''s' # c") is None
    assert retired.opens_multiline_string('a = "x') is None
    assert retired.opens_multiline_string("a = '''x") == "'''"

    booley_dir = tmp_path / "project" / ".booley"
    booley_dir.mkdir(parents=True)
    monkeypatch.setenv("BOOLEY_DIR", str(booley_dir))
    booley_dir_module.reset_cache()
    try:
        (booley_dir / "booley.toml").write_bytes(b"[goals]\nquiet_after = 60\n")
        retired.refuse_retired_config(booley_dir.parent)

        (booley_dir / "booley.toml").write_bytes(b"[jobs]\nmax_heavy = 2\n")
        with pytest.raises(retired.RetiredConfigError, match="max_heavy"):
            retired.refuse_retired_config(booley_dir.parent)
    finally:
        monkeypatch.delenv("BOOLEY_DIR", raising=False)
        booley_dir_module.reset_cache()
