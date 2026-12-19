"""Cases from ``test_session_refresh.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import os

import pytest

from booley.runtime.session import session_refresh
from booley.runtime.session import session_runtime as sr
from tests.conftest import symlink_or_skip
from tests.harness.test_session_refresh import (
    _Host,
    _image,
    _images,
    docker,  # noqa: F401  (fixture)
    host,  # noqa: F401  (fixture)
)


@pytest.mark.parametrize(
    "kind",
    [
        "direct",
        pytest.param(
            "internal-symlink",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="directory symlink requires host privilege"
            ),
        ),
        pytest.param(
            "symlink-dotdot",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="directory symlink requires host privilege"
            ),
        ),
    ],
)
def test_refresh_refuses_external_booley_dir_before_image_work(
    host: _Host,  # noqa: F811 -- shared fixture keeps its required name
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    external = host.project.parent / "external-booley"
    external.mkdir()
    if kind == "direct":
        value = str(external)
    else:
        linked = host.project / "linked-data"
        symlink_or_skip(linked, external, target_is_directory=True)
        (external / "sub").mkdir()
        value = str(linked) if kind == "internal-symlink" else str(linked / "sub" / "..")
    monkeypatch.setenv("BOOLEY_DIR", value)
    images = _images(host, _image())

    with pytest.raises(sr.SessionError) as exc_info:
        session_refresh.refresh(host.project, images)

    message = str(exc_info.value)
    assert "BOOLEY_DIR" in message
    assert value in message
    assert "unset" in message and ".booley" in message
    images.inspect.assert_not_called()
    images.converge.assert_not_called()
    assert host.events == []
