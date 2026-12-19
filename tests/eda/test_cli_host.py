"""Cases from ``test_cli.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests import eda_grant_support
from tests.eda.test_cli import (
    _eda,
    _project,
    _source_checkout,
    docker,  # noqa: F401  autouse fixture
)

from booley.eda.provisioning import authority


@pytest.mark.parametrize("action", ["add", "revoke"])
@pytest.mark.parametrize("selection", ["root", "subdirectory", "relative", "symlink"])
def test_source_project_binding_refuses_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
    selection: str,
) -> None:
    source = _project(tmp_path / "source")
    (source / "nested").mkdir()
    eda_grant_support.register_license()
    if action == "revoke":
        eda_grant_support.add_grant(source, license_profile="registered")
    _source_checkout(source)
    monkeypatch.chdir(tmp_path)
    target = {
        "root": source,
        "subdirectory": source / "nested",
        "relative": Path("source"),
        "symlink": tmp_path / "alias",
    }[selection]
    if selection == "symlink":
        try:
            target.symlink_to(source, target_is_directory=True)
        except OSError:
            pytest.skip("symlinks unavailable")
    before = authority.load_state()
    options = ["--license-profile", "registered"] if action == "add" else []

    code, _, err = _eda(capsys, "grant", action, str(target), "--kind", "vivado", *options)

    assert code == 2
    assert "Source Checkout" in err
    assert authority.load_state() == before


@pytest.mark.parametrize("relative", [False, True])
def test_source_project_binding_revoke_symlink_parent(tmp_path, monkeypatch, capsys, relative):
    source = _project(tmp_path / "source")
    (source / ".booley").mkdir()
    nested = source / "nested"
    nested.mkdir()
    eda_grant_support.register_license()
    grant = eda_grant_support.add_grant(source, "vivado", license_profile="registered")
    _source_checkout(source)
    other = tmp_path / "other"
    other.mkdir()
    alias = other / "alias"
    try:
        alias.symlink_to(nested, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    monkeypatch.chdir(other)
    target = Path("alias") / ".." if relative else alias / ".."
    assert _eda(capsys, "grant", "revoke", str(target), "--kind", "vivado")[0] == 2
    assert authority.load_state().grants == (grant,)
