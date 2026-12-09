"""Cases from ``test_docker_image.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import pytest

from booley.runtime.images import build_execution
from booley.runtime.images.image_lifecycle import ImageLifecycleError
from booley.runtime.images.image_provenance import LABEL_ARTIFACT_ROLE
from tests.harness.setup.test_docker_image import (
    _checkout_template,  # noqa: F401  (fixture)
    _failure,
    _host_build,
    _host_pull,
    docker,  # noqa: F401  (fixture)
    source_checkout,  # noqa: F401  (fixture)
    wheel,  # noqa: F401  (fixture)
)


@pytest.mark.parametrize(
    ("override", "warning"),
    [
        pytest.param(None, "", id="default"),
        pytest.param("1", "", id="override"),
        pytest.param("never", "invalid BOOLEY_IMAGE_PULL_TIMEOUT='never'", id="invalid"),
    ],
)
def test_registry_pull_timeout(tmp_path, monkeypatch, capsys, docker, override, warning) -> None:  # noqa: F811 -- shared fixture keeps its required name
    monkeypatch.delenv("BOOLEY_IMAGE_PULL_TIMEOUT", raising=False)
    if override is not None:
        monkeypatch.setenv("BOOLEY_IMAGE_PULL_TIMEOUT", override)
    if override != "1":  # the override case keeps the real default, so ignoring it hangs
        monkeypatch.setattr(  # boundary: the pull deadline; a 7200 s wait is out of reach
            build_execution, "DEFAULT_IMAGE_PULL_TIMEOUT_S", 1
        )
    docker.pause_after("pull")

    failure = _failure(lambda: _host_pull(monkeypatch, tmp_path))
    docker.resume()

    output = capsys.readouterr().out
    assert failure is not None
    assert "could not pull" in failure
    assert "pull timed out after 1 seconds" in output
    assert "override with BOOLEY_IMAGE_PULL_TIMEOUT" in output
    assert warning in output


@pytest.mark.parametrize(
    ("output", "shown", "force"),
    [
        # A raw 0x81 is neither UTF-8 nor cp1252; the locale codec once killed a long rebuild.
        pytest.param(
            ">>> Building \u2713 \udc81 from source\n",
            ">>> Building \u2713 \ufffd from source",
            False,
            id="byte-outside-cp1252",
        ),
        pytest.param(">>> ok\n", ">>> ok", True, id="forced-keeps-layer-cache"),
    ],
)
def test_local_build_streams_docker_output_as_utf8(
    source_checkout,  # noqa: F811 -- shared fixture keeps its required name
    monkeypatch,
    capsys,
    docker,  # noqa: F811 -- shared fixture keeps its required name
    output,
    shown,
    force,
) -> None:
    # An unclosed output pipe fails the test too: ``filterwarnings`` makes it an error.
    # The answered build leaves no image behind, so the lifecycle stops after streaming it.
    docker.answer("build", f"{LABEL_ARTIFACT_ROLE}=wheel-overlay", stdout=output)

    with pytest.raises(ImageLifecycleError, match="produced no image"):
        _host_build(monkeypatch, source_checkout, force=force, verbose=True)

    assert shown in capsys.readouterr().out
    builds = [call for call in docker.calls if call[0] == "build"]
    assert len(builds) == 3
    assert not any("--no-cache" in call for call in builds)
