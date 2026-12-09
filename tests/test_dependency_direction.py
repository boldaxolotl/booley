"""Static boundary check for the session-issuance facade."""

from __future__ import annotations

from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_PACKAGE = _ROOT / "src/booley"


def test_session_issuance_is_one_deep_boundary_for_independent_callers() -> None:
    """Deleting the facade breaks three callers with distinct policy needs."""
    consumers = {
        "harness/setup/interactive.py": (
            "from booley.runtime import session",
            {"preview_issuance", "issue"},
        ),
        "runtime/session/inspection.py": (
            "session_issuance",
            {"validate_issued", "requested_license"},
        ),
        "runtime/session/session_runtime.py": ("session_issuance", {"validate_issued", "labels"}),
    }
    for relative, (import_token, capabilities) in consumers.items():
        source = (_PACKAGE / relative).read_text(encoding="utf-8")
        assert import_token in source
        assert all(f".{capability}(" in source for capability in capabilities)

    eda_provider = (_PACKAGE / "eda/provisioning/session_requirements.py").read_text(
        encoding="utf-8"
    )
    runtime_authority = {"def issue(", "def validate_issued(", "def invalidate_project("}
    assert all(symbol not in eda_provider for symbol in runtime_authority)
