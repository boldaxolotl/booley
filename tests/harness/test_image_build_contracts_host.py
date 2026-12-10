"""Cases from ``test_image_build_contracts.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.runtime.images import image_build_contracts as contracts
from tests.harness.test_image_build_contracts import _source_tree


def test_source_contract_rejects_missing_and_symlinked_inputs(tmp_path: Path) -> None:
    root = _source_tree(tmp_path)
    (root / "crates" / "bwave" / "Cargo.lock").unlink()
    with pytest.raises(ValueError, match="missing or unsafe"):
        contracts.standard_substrate_contract(root)

    target = root / "lock-target"
    target.write_text("lock\n", encoding="utf-8")
    (root / "crates" / "bwave" / "Cargo.lock").symlink_to(target)
    with pytest.raises(ValueError, match="missing or unsafe"):
        contracts.standard_substrate_contract(root)
