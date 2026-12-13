"""Failure semantics for authoritative Sandbox Image provenance inputs."""

from pathlib import Path

import pytest

from booley.runtime.images import image_provenance


def test_missing_recipe_cannot_be_fingerprinted(tmp_path: Path) -> None:
    missing = tmp_path / "Dockerfile"

    with pytest.raises(image_provenance.ImageProvenanceError, match="Dockerfile"):
        image_provenance.resolve_recipe_fingerprint((missing,))
