"""One call of the Project repository owner, for the tests of its rules."""

from __future__ import annotations

from pathlib import Path

from booley.audit.diagnostic_results import DiagnosticReport


def inspect_repository(root: Path, booley_dir: Path | None = None) -> DiagnosticReport:
    """The owner's report on *root*; its ``.booley`` is also the Main Booley Directory."""
    from booley.runtime import project_repository_inspection as owner

    selected = booley_dir or root / ".booley"
    return owner.inspect_project_repository(
        owner.ProjectRepositoryRequest(root, selected, selected)
    )
