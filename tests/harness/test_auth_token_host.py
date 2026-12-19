"""Cases from ``test_auth_token.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import os
from unittest.mock import Mock

import pytest

from booley.harness import auth_cmd
from booley.runtime import auth_token
from tests.harness.test_auth_token import (
    _TOKEN,
    _auth_stdin,
    _foreign_owner,
    auth_project,  # noqa: F401  (fixture)
    home,  # noqa: F401  (fixture)
)


@pytest.mark.parametrize("kind", ["directory", "foreign", "absent", "symlink"])
def test_auth_conditional_eda_lock_admission(auth_project, monkeypatch, kind):  # noqa: F811 -- shared fixture keeps its required name
    from booley.eda.provisioning import authority

    if kind == "foreign" and os.name == "nt":
        pytest.skip("POSIX ownership admission")
    (auth_project / ".booley" / "config" / "booley.toml").write_text(
        '[flows.fpga]\nenabled=true\n[eda.vivado]\nprovisioning="image"\n'
    )
    token = auth_token.store_token(_TOKEN)
    previous = token.read_bytes()
    authority.ensure_state_dir()
    lock = authority.state_dir() / "authority.lock"
    if kind == "symlink":
        target = lock.with_name("unchanged")
        target.write_text("untouched")
        lock.symlink_to(target)
        before = lock.lstat()
    elif kind == "directory":
        lock.mkdir()
    elif kind == "foreign":
        lock.write_text("unchanged")
        _foreign_owner(monkeypatch, lock)
    # Storage admission is under test; the reseed past it is stubbed (TestAuthReseed runs it).
    monkeypatch.setattr(auth_cmd, "_reseed_spec", Mock(return_value=True))
    rc = _auth_stdin(monkeypatch, auth_project)
    if kind == "absent":
        assert rc == 0
        assert not lock.exists()
    else:
        assert rc == 2
        assert token.read_bytes() == previous
        if kind == "foreign":
            assert lock.read_text() == "unchanged"
        elif kind == "symlink":
            assert lock.lstat() == before
            assert target.read_text() == "untouched"


class TestAuthStorageAdmission:
    def test_rewrite_keeps_bound_inode(self, home):  # noqa: F811 -- shared fixture keeps its required name
        path = auth_token.store_token(_TOKEN)
        inode = path.stat().st_ino
        path.chmod(0o644)
        auth_token.store_token(_TOKEN + "-new")
        assert path.stat().st_ino == inode
        assert path.read_text().strip() == _TOKEN + "-new"
        if os.name != "nt":
            assert path.stat().st_mode & 0o777 == 0o600

    @pytest.mark.parametrize("kind", ["symlink", "directory", "foreign"])
    def test_unsafe_token_target_preserves_existing_bytes(self, home, monkeypatch, kind):  # noqa: F811 -- shared fixture keeps its required name
        path = auth_token.store_token(_TOKEN)
        previous = path.read_bytes()
        if kind == "symlink":
            target = path.with_name("target")
            path.rename(target)
            path.symlink_to(target)
        elif kind == "directory":
            path.unlink()
            path.mkdir()
            target = path / "unmodified"
            target.write_bytes(previous)
        else:
            if os.name == "nt":
                pytest.skip("POSIX owner admission")
            target = path
            _foreign_owner(monkeypatch, path)
        with pytest.raises(auth_token.CredentialStoreError):
            auth_token.store_token(_TOKEN + "-new")
        assert target.read_bytes() == previous
