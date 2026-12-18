"""Keep the configuration reference aligned with recognized project tables."""

import re
from pathlib import Path

import pytest
from tests.config_docs_support import CONFIG_PAGES

from booley.audit.project_schema import KNOWN_BOOLEY_TOML_TABLES
from booley.config import agent as bc
from booley.config.agent import AgentSettings

USER_DOCS = Path(__file__).resolve().parents[2] / "docs/user"
CONFIG_REFERENCE = USER_DOCS / "CONFIG.md"


def _config_pages_text() -> str:
    return "\n".join((USER_DOCS / name).read_text(encoding="utf-8") for name in CONFIG_PAGES)


# Project [interactive] recognizes migration inputs only: policy and app are
# rejected, and no field supplies a current setting. Recognition stays intact;
# tests/harness/test_doctor.py proves each field's user-visible replacement.
# [feedback] and [worktree] are recognized so a leftover key gets one warning;
# neither has a current setting.
MIGRATION_ONLY_TABLES = {"feedback", "interactive", "worktree"}


@pytest.mark.parametrize("table", sorted(KNOWN_BOOLEY_TOML_TABLES - MIGRATION_ONLY_TABLES))
def test_config_reference_documents_known_booley_toml_table(table: str) -> None:
    reference = _config_pages_text()

    table_reference = rf"\[{re.escape(table)}(?:\.[^\]\n]+)?\]"
    assert re.search(table_reference, reference), (
        f"booley.toml [{table}] missing from the configuration pages"
    )


def test_config_reference_lists_specialist_model_keys_exactly() -> None:
    """CONFIG.md names every recognized `[models]` key."""
    reference = " ".join(CONFIG_REFERENCE.read_text(encoding="utf-8").split())
    sentence = re.search(r"The `\[models\]` keys are (.+?)\.", reference)
    assert sentence, "CONFIG.md must say 'The `[models]` keys are ...'"
    documented = re.findall(r"`([a-z_]+)`", sentence.group(1))
    assert sorted(documented) == sorted(bc.MODEL_KEYS)


def test_config_reference_documents_codex_effort_default_and_levels() -> None:
    """CONFIG.md documents codex_effort, its built-in default, and every supported level."""
    from booley.config.gateway import CODEX_EFFORT_LEVELS

    text = CONFIG_REFERENCE.read_text(encoding="utf-8")
    normalized = " ".join(text.split())
    default = AgentSettings(default_cli="codex").effort_for("codex")
    assert default is not None
    assert "`codex_effort`" in text
    assert f"default to `{default}` reasoning effort" in normalized
    for level in CODEX_EFFORT_LEVELS:
        assert f"`{level}`" in text, level


def test_default_model_table_matches_builtin_defaults() -> None:
    """The default-model table shows each Agent CLI's built-in Specialist model."""
    documented: dict[str, str] = {}
    for line in CONFIG_REFERENCE.read_text(encoding="utf-8").splitlines():
        cells = [cell.strip().strip("`") for cell in line.strip().strip("|").split("|")]
        if len(cells) == 3 and cells[0] == "Specialists":
            documented = {"claude": cells[1], "codex": cells[2]}
    assert documented, "CONFIG.md default-model table not found"
    for cli, model in documented.items():
        settings = AgentSettings(default_cli=cli)
        assert {settings.model_for_specialist(name) for name in bc.SPECIALISTS} == {model}, cli
