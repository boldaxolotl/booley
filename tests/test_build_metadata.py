from __future__ import annotations

import sys
import types

import pytest

import booley
from booley import __version__
from booley.runtime import build_metadata
from booley.runtime.version_attribution import VersionAttribution, VersionOrigin


@pytest.fixture(autouse=True)
def _installed_distribution(monkeypatch):
    monkeypatch.setattr(
        booley,
        "version_attribution",
        VersionAttribution(
            version=__version__, origin=VersionOrigin.DISTRIBUTION, distribution_name="booley-rtl"
        ),
    )


def _bake_wheel_revision(monkeypatch, commit):
    """Install the wheel-build revision stamp as the importable ``booley._build_commit``."""
    # private: the wheel build generates this stamp module untracked; no public seam creates it.
    stamp = types.ModuleType("booley._build_commit")
    stamp.COMMIT = commit
    monkeypatch.setitem(sys.modules, "booley._build_commit", stamp)


def test_status_line_uses_baked_image_metadata(monkeypatch):
    _bake_wheel_revision(monkeypatch, "")
    monkeypatch.setenv("BOOLEY_VERSION", __version__)
    monkeypatch.setenv("BOOLEY_SOURCE_REVISION", "abc123")
    monkeypatch.setenv("BOOLEY_SOURCE_UPDATED_AT", "2026-08-09T22:15:00+04:00")
    monkeypatch.setenv("BOOLEY_IMAGE_BUILT_AT", "2026-08-10T07:30:00Z")
    monkeypatch.setenv("BOOLEY_LOCAL_TIMEZONE", "+04:00")

    line = build_metadata.format_status_line()

    assert line == f"Booley: {__version__} (abc123); last updated 22:15 · 09 AUG 2026."


def test_status_line_marks_metadata_from_old_images_unknown(monkeypatch):
    _bake_wheel_revision(monkeypatch, "legacy123")
    monkeypatch.delenv("BOOLEY_VERSION", raising=False)
    monkeypatch.delenv("BOOLEY_SOURCE_REVISION", raising=False)
    monkeypatch.delenv("BOOLEY_SOURCE_UPDATED_AT", raising=False)

    line = build_metadata.format_status_line()

    assert "(legacy123)" in line
    assert line.endswith("last updated unknown.")


def test_updated_package_does_not_claim_old_image_source_metadata(monkeypatch):
    _bake_wheel_revision(monkeypatch, "")
    monkeypatch.setenv("BOOLEY_VERSION", "different-version")
    monkeypatch.setenv("BOOLEY_SOURCE_REVISION", "old123")
    monkeypatch.setenv("BOOLEY_SOURCE_UPDATED_AT", "2026-01-01T00:00:00Z")
    monkeypatch.setenv("BOOLEY_LOCAL_TIMEZONE", "+04:00")

    line = build_metadata.format_status_line()

    assert "old123" not in line
    assert "last updated unknown" in line


def test_payload_fingerprint_describes_imported_wheel_not_old_image(monkeypatch):
    monkeypatch.setattr(build_metadata, "embedded_payload_fingerprint", lambda: "wheel-payload")
    monkeypatch.setenv("BOOLEY_VERSION", "different-version")
    monkeypatch.setenv("BOOLEY_PAYLOAD_FINGERPRINT", "old-image-payload")

    assert build_metadata.current_build_metadata().payload_fingerprint == "wheel-payload"


def test_source_without_git_does_not_borrow_wheel_or_image_revision(tmp_path, monkeypatch):
    monkeypatch.setattr(
        booley,
        "version_attribution",
        VersionAttribution(version="9.9.9", origin=VersionOrigin.SOURCE, source_root=tmp_path),
    )
    monkeypatch.setattr(booley, "__version__", "9.9.9")
    _bake_wheel_revision(monkeypatch, "wheel123")
    monkeypatch.setenv("BOOLEY_VERSION", "9.9.9")
    monkeypatch.setenv("BOOLEY_SOURCE_REVISION", "image123")
    monkeypatch.setenv("BOOLEY_SOURCE_UPDATED_AT", "2026-01-01T00:00:00Z")

    metadata = build_metadata.current_build_metadata()

    assert metadata.version == "9.9.9"
    assert metadata.revision == ""
    assert metadata.source_updated_at == ""


def test_transient_git_metadata_failure_is_not_cached(tmp_path, monkeypatch):
    import subprocess

    repo = tmp_path / "checkout"
    (repo / ".git").mkdir(parents=True)
    attribution = VersionAttribution(
        version="9.9.9", origin=VersionOrigin.SOURCE, source_root=repo
    )
    monkeypatch.setattr(booley, "version_attribution", attribution)
    monkeypatch.setattr(booley, "__version__", "9.9.9")

    # Empty .git dir simulates a failed Git lookup: must not be cached.
    first = build_metadata.current_build_metadata()
    assert (first.revision, first.source_updated_at) == ("", "")

    # Initialize a real Git commit in the same root; the next call must recover.
    (repo / ".git").rmdir()
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    subprocess.run(["git", "-C", str(repo), "init", "--quiet"], check=True)
    (repo / "f.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "f.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), *identity, "commit", "--quiet", "--no-gpg-sign", "-m", "init"],
        check=True,
    )

    second = build_metadata.current_build_metadata()
    third = build_metadata.current_build_metadata()

    assert second.revision != ""
    assert second.source_updated_at != ""
    assert third == second
