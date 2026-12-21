"""The export a review runs in goes with the read-only Simulation builds it holds (#8154)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from booley.harness import review_support


@pytest.mark.skipif(os.name == "nt", reason="Windows folders have no POSIX permission bits")
def test_an_exported_commit_goes_with_its_read_only_builds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def export(_project: Path, _commit: str, destination: Path) -> None:
        build = destination / ".booley/build/edalize/sim/slot/g/0123456789abcdef/build"
        build.mkdir(parents=True)
        (build / "Vtop").write_bytes(b"image")
        (build / "Vtop").chmod(0o444)
        for folder in (build, build.parent, build.parent.parent):
            folder.chmod(0o555)

    monkeypatch.setattr(review_support, "export_commit", export)
    monkeypatch.setattr(review_support, "_prepare_checkout", lambda *_args: None)

    with review_support.exported_commit(tmp_path, "HEAD", tmp_path, "run") as checkout:
        scratch = checkout.parent
        build = checkout / ".booley/build/edalize/sim/slot/g/0123456789abcdef/build"
        if os.access(build, os.W_OK):
            pytest.skip("this host does not enforce permission bits")
        assert (build / "Vtop").is_file()

    assert not scratch.exists()
