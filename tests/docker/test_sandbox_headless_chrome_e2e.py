"""Sandbox e2e: the image's headless Chrome renders a local page as the Sandbox user (#3875),
and is the browser T3 Code's preview panel finds (#5906).

Runs under the real session flags (``--cap-drop ALL``, ``no-new-privileges``),
with the network off. Skips when Docker, the image, or the browser is missing,
so a stale local image never fails a run; CI's image contract fails first on a
missing browser. ``BOOLEY_CHROME_E2E_IMAGE`` names another image to test.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
from tests.docker.isolation.container_names import next_ci_container_name
from tests.subprocess_budget import run_bounded_child

from booley.core.resources import package_data_dir
from booley.dev_support import dockerfile_syntax
from booley.runtime.sandbox_spec import SandboxSpec

_IMAGE = os.environ.get("BOOLEY_CHROME_E2E_IMAGE", "booley-sandbox")
_CHROME = "/opt/chrome-headless-shell/chrome-headless-shell"
# The Sandbox's hardening flags, with no network.
_DEFAULTS = SandboxSpec(image=_IMAGE)
_HARDENING_FLAGS = (
    "--init",
    "--network",
    "none",
    *(arg for cap in _DEFAULTS.cap_drop for arg in ("--cap-drop", cap)),
    *(arg for option in _DEFAULTS.security_opt for arg in ("--security-opt", option)),
    "--pids-limit",
    str(_DEFAULTS.pids_limit),
)
_SCRIPT = f"""set -eu
test "$(id -u)" -ne 0
test "${{T3CODE_SERVER_BROWSER_SANDBOX:-}}" = 0 || {{ echo "T3CODE_SERVER_BROWSER_SANDBOX is not 0" >&2; exit 1; }}
page="$(mktemp -d)/page.html"
printf '%s' '<p id="m">static</p><script>document.getElementById("m").textContent="rendered"</script>' > "$page"
{_CHROME} --no-sandbox --dump-dom "file://$page"
"""


# Link as Sandbox start does, then look where T3 Code looks: tools/<browser>/<platform>/<version>.
_PREVIEW_SCRIPT = """set -eu
base="$(mktemp -d)"
python3 -c 'import sys, pathlib; from booley.runtime.session.incontainer_setup import link_t3_preview_browser as link; link(pathlib.Path(sys.argv[1]))' "$base"
version="$(cat /opt/t3code/preview-browser-version)"
echo "$version"
readlink -e "$base/tools/chrome-headless-shell/linux64/$version/chrome-headless-shell"
"""


def _image_command(*, mount_source: bool = False) -> list[str]:
    """``docker run`` of the image with the Sandbox's flags; skips without it or its browser."""
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("docker not available")
    extra: list[str] = []
    if mount_source:
        source = Path(__file__).resolve().parents[2] / "src"
        extra = [
            "--mount",
            f"type=bind,source={source},target=/opt/booley-test-src,readonly",
            "-e",
            "PYTHONPATH=/opt/booley-test-src",
        ]

    def command() -> list[str]:
        name = next_ci_container_name()
        return [
            docker,
            "run",
            "--rm",
            *(["--name", name] if name else []),
            *_HARDENING_FLAGS,
            *extra,
            _IMAGE,
        ]

    probe = run_bounded_child([*command(), "test", "-x", _CHROME])
    if probe.returncode != 0:
        pytest.skip(f"{_IMAGE} is missing or predates headless Chrome; rebuild it")
    return command()


def test_sandbox_user_renders_a_local_page_headless() -> None:
    run = run_bounded_child([*_image_command(), "bash", "-c", _SCRIPT])

    assert run.returncode == 0, run.stderr
    assert '<p id="m">rendered</p>' in run.stdout


def test_t3_code_finds_the_images_browser_where_it_looks() -> None:
    run = run_bounded_child([*_image_command(mount_source=True), "bash", "-c", _PREVIEW_SCRIPT])

    assert run.returncode == 0, run.stderr
    dockerfile = package_data_dir() / "docker" / "Dockerfile.base"
    pin = dockerfile_syntax.argument_default(
        dockerfile.read_text(encoding="utf-8"), "CHROME_HEADLESS_SHELL_VERSION"
    )
    version, found = run.stdout.split()
    assert (version, found) == (pin, _CHROME)
