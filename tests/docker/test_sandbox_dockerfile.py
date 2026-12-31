"""Supply-chain and source-sync contracts for the shipped Booley sandbox image."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import sys
import tarfile
import tomllib
import zipfile
from collections.abc import Iterator
from pathlib import Path

import dockerfile_syntax
import pytest
from dockerfile_syntax import logical_instructions
from tests.path_tool_fake import PathToolFake
from tests.subprocess_budget import run_bounded_child

_DOCKER_DIR = Path("src/booley/data/docker")
_BASE_DOCKERFILE = _DOCKER_DIR / "Dockerfile.base"
_BASE_REQUIREMENTS = _DOCKER_DIR / "base-python-requirements.txt"
_BASE_REQUIREMENTS_IN_IMAGE = "/tmp/booley-build/base-python-requirements.txt"
_PIN_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_PIN_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)+")
_SANDBOX_DOCKERFILES = (
    "Dockerfile.base",
    "Dockerfile.riscv",
    "Dockerfile.substrate",
    "Dockerfile.wheel",
)


def _base_python_pins(contents: str) -> dict[str, str]:
    """Parse the base requirements file: blank, comment, or ``name==version`` lines.

    The Dockerfile ``sed`` extraction reads the same file with simple patterns,
    so only canonical lowercase names and exact numeric versions are accepted,
    one pin per package.
    """
    pins: dict[str, str] = {}
    for number, line in enumerate(contents.splitlines(), start=1):
        if not line.strip() or line.startswith("#"):
            continue
        name, separator, version = line.partition("==")
        if not separator or not _PIN_NAME.fullmatch(name) or not _PIN_VERSION.fullmatch(version):
            raise ValueError(f"requirements line {number}: expected 'name==version', got {line!r}")
        if name in pins:
            raise ValueError(f"requirements line {number}: duplicate pin {name!r}")
        pins[name] = version
    return pins


def test_base_python_installs_take_exact_pins_only_from_requirements_file() -> None:
    """No exact pin is written inline; every pinned package is installed via the file."""
    pins = _base_python_pins(_BASE_REQUIREMENTS.read_text(encoding="utf-8"))
    installed: set[str] = set()
    for instruction in logical_instructions(_BASE_DOCKERFILE.read_text(encoding="utf-8")):
        if instruction.keyword != "RUN" or not re.search(r"pip\s+install", instruction.value):
            continue
        if "--requirement /tmp/booley-build/project-dependencies.txt" in instruction.value:
            continue  # project dependency layer: pins come from pyproject.toml
        assert "==" not in instruction.value, instruction.value
        tokens = shlex.split(re.split(r"pip\s+install", instruction.value, maxsplit=1)[1])
        assert f"--constraint {_BASE_REQUIREMENTS_IN_IMAGE}" in instruction.value
        installed.update(token for token in tokens if re.fullmatch(r"[a-z][a-z0-9-]*", token))

    assert installed == set(pins)


def test_base_edalize_fusesoc_pins_match_project_metadata() -> None:
    pins = _base_python_pins(_BASE_REQUIREMENTS.read_text(encoding="utf-8"))
    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    exact = dict(
        match.groups()
        for requirement in project["project"]["dependencies"]
        if (match := re.fullmatch(r"([A-Za-z0-9_.-]+)==([^;\s]+)", requirement))
    )

    for name in ("edalize", "fusesoc"):
        assert name in pins, f"{name} missing from base-python-requirements.txt"
        assert pins[name] == exact.get(name), name


def test_base_pyslang_pin_matches_optional_dependency_group() -> None:
    """ADR 0088: the Sandbox image and the extras install one pyslang, never the host."""
    pins = _base_python_pins(_BASE_REQUIREMENTS.read_text(encoding="utf-8"))
    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]

    assert "pyslang" in pins
    assert project["optional-dependencies"]["hdl-parser"] == [f"pyslang=={pins['pyslang']}"]
    assert not any(item.startswith("pyslang") for item in project["dependencies"])


def test_supported_tools_doc_lists_base_cocotb_pins() -> None:
    pins = _base_python_pins(_BASE_REQUIREMENTS.read_text(encoding="utf-8"))
    doc = Path("docs/user/SUPPORTED-EDA-TOOLS.md").read_text(encoding="utf-8")
    row = next(line for line in doc.splitlines() if line.startswith("| cocotb |"))

    assert f"| cocotb | {pins['cocotb']}, with" in row
    for name in ("cocotbext-axi", "cocotbext-uart", "numpy"):
        assert f"`{name}` {pins[name]}" in row, name


def test_stable_base_labels_match_the_external_from_references() -> None:
    """The in-file LABEL copies of the external FROM references stay in lockstep."""
    base = _BASE_DOCKERFILE.read_text(encoding="utf-8")
    stages = {
        reference.stage: reference.image for reference in dockerfile_syntax.from_references(base)
    }
    labels = dict(
        re.findall(r"^\s*(?:LABEL\s+)?(io\.booley\.[\w.-]+-artifact)=(\S+?)\s*\\?$", base, re.M)
    )
    assert labels == {
        "io.booley.openroad.builder-artifact": stages[0],
        "io.booley.eda.builder-artifact": stages[1],
        "io.booley.openroad.runtime-parent-artifact": stages[2],
    }


def _base_env(name: str) -> int:
    """Return the integer value of a ``name=value`` ENV in the runtime base image."""
    instructions = logical_instructions(_BASE_DOCKERFILE.read_text(encoding="utf-8"))
    values = [
        i.value.removeprefix(f"{name}=")
        for i in instructions
        if i.keyword == "ENV" and i.value.startswith(f"{name}=")
    ]
    assert len(values) == 1, f"expected one ENV {name}, found {values}"
    return int(values[0])


def test_claude_code_mcp_limits_outlast_booley_wait_windows() -> None:
    """Issue #2627: Claude Code must not cut a Booley MCP call short.

    MCP_TOOL_TIMEOUT stops the 60s kill; CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS
    stops the 120s move to a background task. Both must outlast the longest
    server-side wait (inline wait and the booley_poll ``wait_seconds`` cap).
    """
    from booley.mcp import _job_dispatch, catalog
    from booley.runtime.session import incontainer_setup

    longest_wait_ms = 1000 * max(
        _job_dispatch.DEFAULT_JOB_INLINE_WAIT_SECONDS,
        catalog.DEFAULT_JOB_POLL_WAIT_SECONDS,
        _job_dispatch.POLL_WAIT_SECONDS_MAX,
    )
    # One 2h client cap everywhere: image ENVs and the registrar's per-server timeout.
    registrar_timeout_ms = incontainer_setup.desired_claude_entry()["timeout"]
    assert _base_env("MCP_TOOL_TIMEOUT") == registrar_timeout_ms
    assert _base_env("CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS") == registrar_timeout_ms
    assert registrar_timeout_ms > longest_wait_ms
    # Claude Code clamps both settings to a 32-bit signed timer ceiling.
    assert registrar_timeout_ms <= 2**31 - 1


_DOWNLOAD = re.compile(r"\b(?:curl|wget)\s+-")
_CHECKSUM = re.compile(r'echo "\$\{(\w+)\}  (\S+)" \| sha256sum -c -')


def _download_runs() -> Iterator[tuple[str, str, str]]:
    """Yield (Dockerfile name, its text, RUN body) for every RUN that downloads a file."""
    for name in _SANDBOX_DOCKERFILES:
        text = (_DOCKER_DIR / name).read_text(encoding="utf-8")
        for instruction in logical_instructions(text):
            if instruction.keyword == "RUN" and _DOWNLOAD.search(instruction.value):
                yield name, text, instruction.value


def _checksum_value(dockerfile: str, body: str, name: str) -> str:
    """Return the checksum ``name``: its ``ARG`` default or, for T3 Code, the manifest value."""
    if f'{name}="$(t3code_pin sha256)"' in body:
        manifest = json.loads(
            (_DOCKER_DIR / "agent-clis-package.json").read_text(encoding="utf-8")
        )
        return str(manifest["t3code"]["sha256"])
    return dockerfile_syntax.argument_default(dockerfile, name)


def test_sandbox_downloads_are_verified_before_use() -> None:
    """Each downloaded file meets its pinned checksum before any later command names it."""
    runs = list(_download_runs())
    assert runs
    for name, text, body in runs:
        assert "||" not in body, f"{name}: a failed check could be swallowed: {body}"
        segments = [segment.strip() for segment in body.split("&&")]
        for index, segment in enumerate(segments):
            if not _DOWNLOAD.search(segment):
                continue
            for flag in ("--retry 8", "--retry-delay 30", "--retry-all-errors"):
                assert flag in segment, f"{name}: download without {flag}: {segment[:60]}"
            paths = re.findall(r"\s(?:-o|--output)[\s=]+(\S+)", segment)
            assert paths, f"{name}: download without a named output file: {segment[:60]}"
            for path in paths:
                later = next((item for item in segments[index + 1 :] if path in item), "")
                check = _CHECKSUM.fullmatch(later)
                assert check is not None and check[2] == path, f"{name}: {path} used unchecked"
                digest = _checksum_value(text, body, check[1])
                assert re.fullmatch(r"[0-9a-f]{64}", digest), f"{name}: {check[1]}"
    for name in _SANDBOX_DOCKERFILES:
        text = (_DOCKER_DIR / name).read_text(encoding="utf-8")
        assert "| bash" not in text, name
        assert "@^" not in text, name


_APT = re.compile(r"\bapt-get\s+(?:update|install)\b")
_GIT_NETWORK = re.compile(r"\bgit\b(?:\s+-c\s+\S+)*\s+(?:fetch|submodule\s+update)\b")
_APT_RETRIES = "Acquire::Retries"


def _network_retry_gaps(text: str) -> list[str]:
    """Name each apt or git network call in a stage that lacks a retry setup before it."""
    gaps: list[str] = []
    apt_ready = helper_ready = False
    for instruction in logical_instructions(text):
        if instruction.keyword == "FROM":
            apt_ready = helper_ready = False
        if instruction.keyword != "RUN":
            continue
        for segment in (part.strip() for part in instruction.value.split("&&")):
            if _APT_RETRIES in segment and "printf" in segment:
                apt_ready = True
            if "/usr/local/bin/booley-retry" in segment:
                helper_ready = True
            if _APT.search(segment) and not apt_ready:
                gaps.append(f"line {instruction.line}: apt without {_APT_RETRIES}")
            if _GIT_NETWORK.search(segment) and not segment.startswith("booley-retry "):
                gaps.append(f"line {instruction.line}: git without booley-retry")
            if segment.startswith("booley-retry ") and not helper_ready:
                gaps.append(f"line {instruction.line}: booley-retry used before it is written")
    return gaps


def test_image_network_commands_retry_transient_failures() -> None:
    """Every apt and git network call in an image recipe retries a transient failure."""
    for path in sorted(_DOCKER_DIR.glob("Dockerfile*")):
        assert _network_retry_gaps(path.read_text(encoding="utf-8")) == [], path.name
    bare = "FROM a\nRUN apt-get update && git fetch origin x\n"
    assert len(_network_retry_gaps(bare)) == 2


def test_agent_cli_installs_are_locked_with_integrity_hashes() -> None:
    lock = json.loads((_DOCKER_DIR / "agent-clis-package-lock.json").read_text(encoding="utf-8"))
    manifest = json.loads((_DOCKER_DIR / "agent-clis-package.json").read_text(encoding="utf-8"))

    assert lock["packages"][""]["dependencies"] == manifest["dependencies"]
    unverified = [
        path
        for path, package in lock["packages"].items()
        if path
        and package.get("version")
        and not package.get("integrity", "").startswith("sha512-")
    ]
    assert unverified == []
    assert "npm ci --prefix /opt/agent-clis" in _BASE_DOCKERFILE.read_text(encoding="utf-8")


def _base_build_arg(dockerfile: str, name: str) -> str:
    """Return the default of the one ``ARG name=value`` declaration in the base recipe."""
    return dockerfile_syntax.argument_default(dockerfile, name)


@pytest.mark.skipif(
    os.name == "nt" or shutil.which("unzip") is None,
    reason="installing requires a POSIX shell, sha256sum and unzip",
)
@pytest.mark.parametrize("case", ["good", "checksum"])
def test_headless_chrome_install_verifies_its_pin(tmp_path: Path, case: str) -> None:
    """The shipped RUN installs the browser only from an archive with the pinned sha256."""
    instructions = logical_instructions(_BASE_DOCKERFILE.read_text(encoding="utf-8"))
    body = next(
        (
            item.value
            for item in instructions
            if item.keyword == "RUN" and "/tmp/chrome-headless-shell.zip" in item.value
        ),
        None,
    )
    assert body is not None, "Dockerfile.base never installs chrome-headless-shell"
    environment = os.environ.copy()
    for instruction in instructions:
        if instruction.keyword == "ARG" and "=" in instruction.value:
            key, value = instruction.value.split("=", 1)
            environment[key] = value
    version = environment["CHROME_HEADLESS_SHELL_VERSION"]
    fixture = tmp_path / "fixture.zip"
    entry = zipfile.ZipInfo("chrome-headless-shell-linux64/chrome-headless-shell")
    entry.external_attr = 0o755 << 16
    with zipfile.ZipFile(fixture, "w") as archive:
        archive.writestr(entry, f"#!/bin/sh\necho 'Google Chrome for Testing {version}'\n")
    digest = hashlib.sha256(fixture.read_bytes()).hexdigest()
    environment["CHROME_HEADLESS_SHELL_SHA256"] = "0" * 64 if case == "checksum" else digest
    environment["FIXTURE"] = str(fixture)
    root = tmp_path / "root"
    (root / "opt").mkdir(parents=True)
    (root / "usr/local/bin").mkdir(parents=True)
    environment["PATH"] = f"{root / 'usr/local/bin'}{os.pathsep}{environment['PATH']}"
    body = body.replace("/tmp/", f"{tmp_path}/").replace("/opt/", f"{root}/opt/")
    body = body.replace("/usr/local", str(root / "usr/local"))
    # Substitute the network download only; run the shipped verification commands.
    curl = 'curl() { for arg; do if [ "$arg" = "-o" ]; then shift; break; fi; shift; done; cp "$FIXTURE" "$1"; }; '
    result = run_bounded_child(["sh", "-c", curl + body], env=environment)
    browser = root / "opt/chrome-headless-shell/chrome-headless-shell"
    assert (result.returncode == 0) == (case == "good"), result.stderr
    assert browser.exists() == (case == "good")
    if case == "good":
        assert (root / "usr/local/bin/chrome-headless-shell").resolve() == browser.resolve()
        assert (browser.parent / "VERSION").read_text() == f"{version}\n"


# Files that may name a CLI version besides the manifest: its lockfile, provenance
# comments, and historical records.
_CLI_VERSION_ALLOWED = (
    "src/booley/data/docker/agent-clis-package.json",
    "src/booley/data/docker/agent-clis-package-lock.json",
    "src/booley/config/gateway.py",
    "src/booley/runtime/agents/_codex_backend.py",
    "docs/internals/GATEWAY.md",
    "CHANGELOG.md",
    "changelog.d/",  # entries become CHANGELOG.md text at release
    "docs/adr/",
    "docs/internals/validation/",
)


def _stray_files(pattern: str, *, manifest_matches: bool = True) -> list[str]:
    """Return tracked files outside the allowlist that match ``pattern``."""
    result = run_bounded_child(["git", "grep", "-l", "-E", pattern, "--", ".", ":!*Cargo.lock"])
    assert result.returncode in (0, 1), result.stderr
    found = result.stdout.splitlines()
    # The search must see the manifest itself, or an empty match proves nothing.
    assert manifest_matches == ("src/booley/data/docker/agent-clis-package.json" in found)
    return [path for path in found if not path.startswith(_CLI_VERSION_ALLOWED)]


def test_agent_cli_versions_are_written_only_in_their_manifest() -> None:
    """No tracked file outside the allowlist names a pinned CLI version.

    Cargo.lock is excluded: Rust crate versions can coincide with a CLI version
    and cannot hold a CLI pin. A short T3 Code version also occurs in unrelated
    files, so only lines that name T3 Code are searched for it.
    """
    manifest = json.loads((_DOCKER_DIR / "agent-clis-package.json").read_text(encoding="utf-8"))
    for name in ("@anthropic-ai/claude-code", "@openai/codex"):
        version = manifest["dependencies"][name]
        # Digit boundaries stop a version from matching inside a longer one.
        stray = _stray_files(rf"(^|[^0-9.]){re.escape(version)}([^0-9]|$)")
        assert stray == [], f"{name} {version} is written outside the manifest: {stray}"
    t3code = manifest["t3code"]
    assert _stray_files(t3code["sha256"]) == []
    # The manifest's own version line names no T3, so it is not among the hits.
    version_on_t3_line = rf"[Tt]3.*(^|[^0-9.]){re.escape(t3code['version'])}([^0-9]|$)"
    assert _stray_files(version_on_t3_line, manifest_matches=False) == []


@pytest.mark.skipif(os.name == "nt", reason="the build check needs a POSIX shell")
def test_agent_cli_build_check_compares_installed_clis_with_the_manifest(tmp_path: Path) -> None:
    """Run the shipped build check against a fixture manifest and stub CLIs."""
    manifest_path = "/opt/agent-clis/package.json"
    checks = [
        instruction.value
        for instruction in logical_instructions(_BASE_DOCKERFILE.read_text(encoding="utf-8"))
        if instruction.keyword == "RUN" and "agent_cli_pin" in instruction.value
    ]
    assert len(checks) == 1, "exactly one RUN must compare the installed CLIs with the manifest"

    manifest = tmp_path / "package.json"
    manifest.write_text(
        json.dumps(
            {"dependencies": {"@anthropic-ai/claude-code": "9.9.9", "@openai/codex": "8.8.8"}}
        ),
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").symlink_to(sys.executable)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}

    def exit_code(claude_version: str, codex_version: str) -> int:
        for name, output in (
            ("claude", f"{claude_version} (Claude Code)"),
            ("codex", f"codex-cli {codex_version}"),
        ):
            stub = bin_dir / name
            stub.write_text(f"#!/bin/sh\necho '{output}'\n", encoding="utf-8")
            stub.chmod(0o755)
        return run_bounded_child(
            ["sh", "-c", checks[0].replace(manifest_path, str(manifest))], env=env
        ).returncode

    assert exit_code("9.9.9", "8.8.8") == 0
    assert exit_code("9.9.8", "8.8.8") != 0, "claude mismatch must fail the build"
    assert exit_code("9.9.9", "8.8.7") != 0, "codex mismatch must fail the build"


_T3_STUB = """#!/bin/sh
echo "$NODE_USE_ENV_PROXY $*" >> "$T3_LOG"
case "$1" in
  --version) echo "t3 v9.9.9";;
  policy) test -z "$T3_REFUSE" || exit 77;;
esac
# {browser}
"""
_MINIFIED_BROWSER = "WK=`1.2.3.4`,bbe={linux64:{bytes:0x7df8ec9}}"
_SANDBOX_PATHS = re.compile(r"(?<![\w.:-])(?=/(?:tmp/|opt/|usr/local/|etc/t3code))")
_AGENT_CLI_PATHS = re.compile(r"(?<![\w.:-])(?=/(?:tmp/|opt/|usr/local(?:/|\b)|var/lib/|root/))")


def _write_t3code_fixture_tarball(tarball: Path, case: str) -> None:
    browser = _MINIFIED_BROWSER if case == "minified" else 'VERSION = "1.2.3.4"'
    files: dict[str, tuple[bytes, int]] = {
        "t3-9.9.9-linux-x64/t3": (_T3_STUB.format(browser=browser).encode(), 0o755),
        "t3-9.9.9-linux-x64/node_modules/@transcribe-cpp/index.js": (
            b"module.exports = {};\n",
            0o644,
        ),
        "t3-9.9.9-linux-x64/node_modules/@cursor/index.js": (b"module.exports = {};\n", 0o644),
        "t3-9.9.9-linux-x64/client/assets/demo.wasm": (b"\x00asm", 0o644),
        "t3-9.9.9-linux-x64/client/assets/demo.ttf": (b"font", 0o644),
    }
    if case != "missing-gnu":
        files["t3-9.9.9-linux-x64/node_modules/@ff-labs/fff-bin-linux-x64-gnu/libfff_c.so"] = (
            b"gnu-fff",
            0o644,
        )
    if case == "unexpected-musl":
        files["t3-9.9.9-linux-x64/node_modules/@ff-labs/fff-bin-linux-x64-musl/libfff_c.so"] = (
            b"musl-fff",
            0o644,
        )
    with tarfile.open(tarball, "w:gz") as archive:
        for name, (data, mode) in files.items():
            info = tarfile.TarInfo(name)
            info.mode = mode
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


@pytest.mark.skipif(os.name == "nt", reason="the build steps need a POSIX shell")
@pytest.mark.parametrize(
    "case", ["good", "minified", "checksum", "policy-refused", "missing-gnu", "unexpected-musl"]
)
def test_t3code_install_verifies_the_manifest_pin(tmp_path: Path, case: str) -> None:
    """Run the shipped install and policy steps against a fixture manifest and tarball."""
    runs = [
        instruction.value
        for instruction in logical_instructions(_BASE_DOCKERFILE.read_text(encoding="utf-8"))
        if instruction.keyword == "RUN"
    ]
    install = next((run for run in runs if "/tmp/t3code.tar.gz" in run), "")
    policy = next((run for run in runs if "t3 policy check" in run), "")
    assert install, "Dockerfile.base never installs T3 Code"
    assert policy, "Dockerfile.base never checks the T3 Code policy"
    tarball = tmp_path / "fixture.tar.gz"
    _write_t3code_fixture_tarball(tarball, case)
    digest = "0" * 64 if case == "checksum" else hashlib.sha256(tarball.read_bytes()).hexdigest()
    root = tmp_path / "root"
    manifest = root / "opt/agent-clis/package.json"
    policy_file = root / "etc/t3code/policy.json"
    bin_dir = root / "usr/local/bin"
    for path in (manifest.parent, policy_file.parent, bin_dir, root / "tmp"):
        path.mkdir(parents=True)
    manifest.write_text(json.dumps({"t3code": {"version": "9.9.9", "sha256": digest}}))
    policy_file.write_text("{}")
    (bin_dir / "python3").symlink_to(sys.executable)
    env = {
        **{key: value for key, value in os.environ.items() if key != "NODE_USE_ENV_PROXY"},
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "FIXTURE": str(tarball),
        "URL_LOG": str(tmp_path / "url"),
        "T3_LOG": str(tmp_path / "t3.log"),
        "T3_REFUSE": "1" if case == "policy-refused" else "",
    }
    # Substitute the network download only; run the shipped verification commands.
    curl = (
        'curl() { for a; do case "$a" in https://*) echo "$a" > "$URL_LOG";; esac; out="$a"; done;'
        ' cp "$FIXTURE" "$out"; }; '
    )

    def run(body: str) -> int:
        body = _SANDBOX_PATHS.sub(str(root), body)
        return run_bounded_child(["sh", "-c", curl + body], env=env).returncode

    installed = run(install) == 0
    checked = installed and run(policy) == 0
    assert (installed, checked) == {
        "good": (True, True),
        "minified": (True, True),
        "checksum": (False, False),
        "policy-refused": (True, False),
        "missing-gnu": (False, False),
        "unexpected-musl": (False, False),
    }[case]
    assert (root / "opt/t3code").exists() == (case != "checksum")
    if case in ("good", "minified"):
        url = (tmp_path / "url").read_text().strip()
        assert url.endswith("/v9.9.9/t3-9.9.9-linux-x64.tar.gz")
        assert f"1 policy check {policy_file}" in (tmp_path / "t3.log").read_text().splitlines()
        assert (root / "opt/t3code/preview-browser-version").read_text() == "1.2.3.4\n"
        assert not (root / "opt/t3code/node_modules/@ff-labs/fff-bin-linux-x64-musl").exists()
        assert (
            root / "opt/t3code/node_modules/@ff-labs/fff-bin-linux-x64-gnu/libfff_c.so"
        ).is_file()
        assert (root / "opt/t3code/node_modules/@transcribe-cpp/index.js").is_file()
        assert (root / "opt/t3code/node_modules/@cursor/index.js").is_file()
        assert (root / "opt/t3code/client/assets/demo.wasm").is_file()
        assert (root / "opt/t3code/client/assets/demo.ttf").is_file()


_NPM_STUB = """#!/bin/sh
if [ "$1" = "--version" ]; then
  echo "$NPM_VERSION"
  exit 0
fi
prefix=""; cache="$HOME/.npm"
while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) prefix="$2"; shift 2;;
    --cache) cache="$2"; shift 2;;
    *) shift;;
  esac
done
nm="$prefix/node_modules"
mkdir -p "$cache/_cacache" \
  "$nm/@anthropic-ai/claude-code-linux-x64" \
  "$nm/@anthropic-ai/claude-code/bin" \
  "$nm/@anthropic-ai/claude-code-linux-x64-musl" \
  "$nm/.bin" \
  "$nm/@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl/codex-resources/voice/bin" \
  "$nm/@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl/codex-path"
printf 'cached' > "$cache/_cacache/entry"
printf 'glibc' > "$nm/@anthropic-ai/claude-code-linux-x64/claude"
ln -s "../../claude-code-linux-x64/claude" "$nm/@anthropic-ai/claude-code/bin/claude.exe"
printf 'musl' > "$nm/@anthropic-ai/claude-code-linux-x64-musl/claude"
printf '#!/bin/sh\\n' > "$nm/.bin/claude"
printf '#!/bin/sh\\n' > "$nm/.bin/codex"
chmod 0755 "$nm/.bin/claude" "$nm/.bin/codex"
vendor="$nm/@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl"
printf '{}' > "$vendor/codex-resources/voice/config.json"
if [ "$CASE" != "missing-voice-host" ]; then
  printf 'voice' > "$vendor/codex-resources/voice/bin/codex-voice-host"
fi
if [ "$CASE" != "missing-rg" ]; then
  printf '#!/bin/sh\\n' > "$vendor/codex-path/rg"
  chmod 0755 "$vendor/codex-path/rg"
fi
"""


@pytest.mark.skipif(os.name == "nt", reason="the build steps need a POSIX shell")
@pytest.mark.parametrize("case", ["good", "missing-voice-host", "missing-rg"])
def test_agent_cli_install_prunes_codex_voice_host_and_keeps_rg(tmp_path: Path, case: str) -> None:
    """Run the shipped Node/Agent-CLI install layer against a stubbed npm tree."""
    runs = [
        instruction.value
        for instruction in logical_instructions(_BASE_DOCKERFILE.read_text(encoding="utf-8"))
        if instruction.keyword == "RUN"
    ]
    install = next((run for run in runs if "npm ci --prefix /opt/agent-clis" in run), "")
    assert install, "Dockerfile.base never installs agent CLIs"
    node_tar = tmp_path / "node.tar.xz"
    with tarfile.open(node_tar, "w:xz") as archive:
        _add_tar_file(archive, "node-v1.0.0-linux-x64/README.txt", "node", mode=0o644)
        _add_tar_file(
            archive, "node-v1.0.0-linux-x64/include/node/node.h", "/* h */\n", mode=0o644
        )
    root = tmp_path / "root"
    bin_dir = root / "usr/local/bin"
    for path in (
        bin_dir,
        root / "root",
        root / "tmp",
        root / "opt/agent-clis",
        root / "var/lib/apt/lists",
    ):
        path.mkdir(parents=True)
    for name, text in (
        ("npm", _NPM_STUB),
        ("bwrap", "#!/bin/sh\nexit 0\n"),
        ("apt-get", "#!/bin/sh\nexit 0\n"),
    ):
        stub = bin_dir / name
        stub.write_text(text, encoding="utf-8", newline="\n")
        stub.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(root / "root"),
        "NODE_VERSION": "1.0.0",
        "NPM_VERSION": "9.9.9",
        "NODE_SHA256": hashlib.sha256(node_tar.read_bytes()).hexdigest(),
        "FIXTURE": str(node_tar),
        "CASE": case,
    }
    stubs = 'curl() { for a; do out="$a"; done; cp "$FIXTURE" "$out"; }; '
    body = _AGENT_CLI_PATHS.sub(str(root), install)
    result = run_bounded_child(["sh", "-c", stubs + body], env=env)
    assert (result.returncode == 0) == (case == "good"), result.stderr
    vendor = (
        root
        / "opt/agent-clis/node_modules/@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl"
    )
    if case == "good":
        assert not (vendor / "codex-resources/voice/bin/codex-voice-host").exists()
        assert (vendor / "codex-resources/voice/config.json").is_file()
        rg = vendor / "codex-path/rg"
        assert rg.is_file() and os.access(rg, os.X_OK)
        assert not (
            root / "opt/agent-clis/node_modules/@anthropic-ai/claude-code-linux-x64-musl"
        ).exists()


def test_openroad_uses_verified_oci_artifact() -> None:
    dockerfile = _BASE_DOCKERFILE.read_text(encoding="utf-8")
    revision = dockerfile_syntax.argument_default(dockerfile, "OPENROAD_SOURCE_REF")

    assert re.fullmatch(r"[0-9a-f]{40}", revision)
    manifest = json.loads((_DOCKER_DIR / "openroad-source-manifest.json").read_text())
    assert manifest["revision"] == revision
    assert re.fullmatch(
        r"[0-9a-f]{64}",
        dockerfile_syntax.argument_default(dockerfile, "OPENROAD_SOURCE_SENTINEL_SHA256"),
    )
    assert any(
        instruction.keyword == "RUN"
        and '"${OPENROAD_SOURCE_SENTINEL_SHA256}"' in instruction.value
        and "| sha256sum" in instruction.value
        for instruction in logical_instructions(dockerfile)
    )


_OPENROAD_RETAINED = [
    "src/rsz/src/Resizer.tcl",
    "test/regression.bzl",
    "test/BUILD",
    "test/CMakeLists.txt",
    "test/helpers.tcl",
    "src/web/test/pnpm-lock.yaml",
    "src/dbSta/test/synthetic_linear.lib",
    "third-party/abc/src/base/test/test.c",
    "src/gpl/test/sample.tcl",
    "LICENSE",
    "src/sta/LICENSE",
]
_OPENROAD_EXCLUDED = [
    "build/bin/openroad",
    "install/bin/openroad",
    "test/sky130hd/fixture.lib",
    "test/upf_aes.defok",
    "test/aes_nangate45.v",
    "src/gpl/test/design.def",
    "src/sta/liberty/test/cell.lib",
]


def _stage_openroad_runtime(
    tmp_path: Path, src: Path, archive: Path, verify_run: str, rev: str, ver: str, case: str
) -> tuple[str, dict[str, str], Path, Path]:
    doc = tmp_path / "root/usr/local/share/doc/openroad"
    ubin, lbin = tmp_path / "root/usr/bin", tmp_path / "root/usr/local/bin"
    for d in (doc, ubin, lbin):
        d.mkdir(parents=True)
    shutil.copyfile(archive, doc / archive.name)
    shutil.copyfile(src / "LICENSE", doc / "LICENSE")
    shutil.copyfile(src / "src/sta/LICENSE", doc / "OpenSTA-LICENSE")
    shutil.copyfile(_DOCKER_DIR / "openroad-source-manifest.json", doc / "source-manifest.json")
    PathToolFake(ubin, "openroad").answer("-version", stdout=f"{ver}\n")
    PathToolFake(lbin, "yosys").answer("-p", "help read_slang")
    PathToolFake(lbin, "iverilog").answer("-V")
    PathToolFake(lbin, "verilator").answer("--version")
    PathToolFake(lbin, "ldd").answer(stdout="libc.so.6 => /lib/x86_64-linux-gnu/libc.so.6 (0x0)\n")
    (lbin / "python3").symlink_to(sys.executable)
    sha = hashlib.sha256((src / "src/rsz/src/Resizer.tcl").read_bytes()).hexdigest()
    cmd = (
        verify_run.replace("/opt/or-tools", str(tmp_path / "root/opt/or-tools"))
        .replace("/usr/bin/openroad", str(ubin / "openroad"))
        .replace("/usr/local/bin/", f"{lbin}/")
        .replace("/usr/local/share/doc/openroad", str(doc))
    )
    env = {
        **os.environ,
        "PATH": f"{lbin}{os.pathsep}{ubin}{os.pathsep}{os.environ['PATH']}",
        "OPENROAD_VERSION": "26Q4",
        "OPENROAD_SOURCE_REF": rev,
        "OPENROAD_BINARY_VERSION": ver,
        "OPENROAD_SOURCE_SENTINEL_SHA256": "0" * 64 if case == "bad-sentinel" else sha,
    }
    return cmd, env, doc, lbin


@pytest.mark.skipif(
    os.name == "nt" or shutil.which("xz") is None,
    reason="OpenROAD archive check requires a POSIX shell and xz",
)
@pytest.mark.parametrize("case", ["good", "bad-sentinel"])
def test_openroad_source_archive_excludes_fixtures_and_verifies_xz(
    tmp_path: Path, case: str
) -> None:
    df = _BASE_DOCKERFILE.read_text(encoding="utf-8")
    runs = [i.value for i in logical_instructions(df) if i.keyword == "RUN"]
    pack_run = next(r for r in runs if "openroad-source-listing.txt" in r)
    verify_run = next(r for r in runs if '"${OPENROAD_SOURCE_SENTINEL_SHA256}"' in r)
    rev = dockerfile_syntax.argument_default(df, "OPENROAD_SOURCE_REF")
    ver = dockerfile_syntax.argument_default(df, "OPENROAD_BINARY_VERSION")
    src = tmp_path / "OpenROAD"
    for rel in (*_OPENROAD_RETAINED, *_OPENROAD_EXCLUDED):
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"fixture:{rel}\n", encoding="utf-8", newline="\n")
    (src / "src/cut/test").mkdir(parents=True, exist_ok=True)
    (src / "src/cut/test/aes_nangate45.v").symlink_to("../../../test/aes_nangate45.v")
    (src / "src/dbSta/test/helpers.tcl").symlink_to("../../../test/helpers.tcl")
    pack_cmd = pack_run.replace("/tmp/", f"{tmp_path}/").replace(" /OpenROAD", f" {src}")
    pack_env = {**os.environ, "OPENROAD_SOURCE_REF": rev}
    assert run_bounded_child(["sh", "-c", pack_cmd], env=pack_env).returncode == 0
    archive = tmp_path / f"OpenROAD-{rev}.tar.xz"
    with tarfile.open(archive, "r:xz") as tar:
        names = {m.name for m in tar.getmembers()}
    assert {f"./{p}" for p in (*_OPENROAD_RETAINED, "src/dbSta/test/helpers.tcl")} <= names
    assert not ({f"./{p}" for p in (*_OPENROAD_EXCLUDED, "src/cut/test/aes_nangate45.v")} & names)
    cmd, env, doc, lbin = _stage_openroad_runtime(
        tmp_path, src, archive, verify_run, rev, ver, case
    )
    res = run_bounded_child(["sh", "-c", cmd], env=env)
    assert (res.returncode == 0) is (case == "good"), res.stderr
    assert (lbin / "openroad").is_symlink() is (case == "good")
    source_txt = doc / "BOOLEY-SOURCE.txt"
    assert source_txt.exists() is (case == "good")
    if case == "good":
        assert f"Corresponding Source: {doc / archive.name}" in source_txt.read_text("utf-8")


_GIT_FETCH_OR_CLONE = re.compile(r"\bgit\s+(?:-c\s+\S+\s+)?(?:fetch|clone)\b")


def test_source_builds_fetch_immutable_commits() -> None:
    """Every source build pins a full commit and checks the fetched HEAD against it."""
    fetches = 0
    for name in ("Dockerfile.base", "Dockerfile.riscv"):
        dockerfile = (_DOCKER_DIR / name).read_text(encoding="utf-8")
        refs = re.findall(r"^ARG ([A-Z0-9_]+_REF)=(\S*)$", dockerfile, re.MULTILINE)
        assert refs, name
        for ref, value in refs:
            assert re.fullmatch(r"[0-9a-f]{40}", value), f"{name}: {ref}={value}"
        for instruction in logical_instructions(dockerfile):
            body = instruction.value
            if instruction.keyword != "RUN" or not _GIT_FETCH_OR_CLONE.search(body):
                continue
            assert "--branch" not in body, f"{name}: {body}"
            fetched = set(re.findall(r'\bfetch\b[^&]*"\$\{(\w+_REF)\}"', body))
            assert fetched, f"{name}: a source fetch does not name a pinned *_REF: {body}"
            for ref in fetched:
                assert f'test "$(git rev-parse HEAD)" = "${{{ref}}}"' in body, f"{name}: {ref}"
            fetches += 1
    assert fetches


def test_spike_pin_is_listed_in_supported_tools() -> None:
    """The user-facing tool list names the exact Spike pin, so it moves with it."""
    riscv = (_DOCKER_DIR / "Dockerfile.riscv").read_text(encoding="utf-8")
    spike_ref = dockerfile_syntax.argument_default(riscv, "SPIKE_REF")
    supported_tools = Path("docs/user/SUPPORTED-EDA-TOOLS.md").read_text(encoding="utf-8")

    assert f"`{spike_ref}`" in supported_tools


def test_riscv_tooling_builds_on_the_runtime_base_ubuntu_digest() -> None:
    """ADR 0070: tooling binaries link against the Ubuntu the base runs on."""
    base_images = [
        reference.image
        for reference in dockerfile_syntax.from_references(
            _BASE_DOCKERFILE.read_text(encoding="utf-8")
        )
    ]
    riscv_images = [
        reference.image
        for reference in dockerfile_syntax.from_references(
            (_DOCKER_DIR / "Dockerfile.riscv").read_text(encoding="utf-8")
        )
    ]

    assert re.search(r"@sha256:[0-9a-f]{64}$", base_images[-1])
    assert riscv_images[0] == base_images[-1]


def test_no_workflow_overrides_a_riscv_tooling_build_argument() -> None:
    """A --build-arg on the riscv-tooling stage would change tooling without changing its key."""
    riscv = (_DOCKER_DIR / "Dockerfile.riscv").read_text(encoding="utf-8")
    tooling_stage = next(
        ref.stage
        for ref in dockerfile_syntax.from_references(riscv)
        if ref.alias == "riscv-tooling"
    )
    tooling_arguments = {
        arg.name
        for arg in dockerfile_syntax.build_arguments(riscv)
        if arg.stage in {None, tooling_stage} and arg.default is not None
    }
    assert tooling_arguments

    for path in [*Path(".github/workflows").glob("*.yml"), _DOCKER_DIR / "build-riscv.sh"]:
        text = path.read_text(encoding="utf-8")
        for argument in tooling_arguments:
            assert not re.search(rf"\b{argument}=", text), f"{path} overrides {argument}"


def test_verilator_identity_matches_the_dockerfile_pin() -> None:
    """The identity Booley checks at run time is the one the image builds."""
    from booley.flows.sim.verilator_identity import PINNED_VERILATOR

    base = _BASE_DOCKERFILE.read_text(encoding="utf-8")

    assert (PINNED_VERILATOR.tag, PINNED_VERILATOR.commit) == (
        _base_build_arg(base, "VERILATOR_VERSION"),
        _base_build_arg(base, "VERILATOR_REF"),
    )


@pytest.mark.skipif(os.name == "nt", reason="document install requires POSIX shell and sha256sum")
@pytest.mark.parametrize(
    "bad_hash",
    [
        None,
        "ISA_UNPRIVILEGED_PDF_SHA256",
        "ISA_UNPRIVILEGED_HTML_SHA256",
        "ISA_PRIVILEGED_PDF_SHA256",
        "ISA_PRIVILEGED_HTML_SHA256",
    ],
)
def test_riscv_document_install_rejects_wrong_checksums(
    tmp_path: Path, bad_hash: str | None
) -> None:
    instructions = logical_instructions((_DOCKER_DIR / "Dockerfile.riscv").read_text())
    environment = os.environ.copy()
    for instruction in instructions:
        if instruction.keyword == "ARG" and "=" in instruction.value:
            name, value = instruction.value.split("=", 1)
            environment[name] = (
                hashlib.sha256(b"fixture").hexdigest() if name.endswith("_SHA256") else value
            )
    if bad_hash:
        environment[bad_hash] = "0" * 64
    install = next(
        item.value
        for item in instructions
        if item.keyword == "RUN" and "Downloading ratified" in item.value
    ).replace("/opt/riscv-docs", str(tmp_path / "docs"))
    # Substitute network downloads only; execute the shipped checksum and index commands.
    curl = 'curl() { for arg; do if [ "$arg" = "-o" ]; then shift; break; fi; shift; done; printf fixture > "$1"; }; '
    result = run_bounded_child(["sh", "-c", curl + install], env=environment)
    assert (result.returncode != 0) == (bad_hash is not None), result.stderr
    assert (tmp_path / "docs" / "INDEX.md").exists() == (bad_hash is None)
    if bad_hash is None:
        index = (tmp_path / "docs" / "INDEX.md").read_text()
        for volume in ("unprivileged", "privileged"):
            assert f"riscv-isa-{volume}.pdf / .html" in index
        assert environment["ISA_MANUAL_RELEASE"] in index


def test_agent_policy_probe_derives_node_and_npm_from_the_packaged_recipe() -> None:
    """The in-image probe expects exactly the versions the packaged recipe pins."""
    spec = importlib.util.spec_from_file_location(
        "agent_policy_probe", Path("tests/docker/agent_policy_probe.py")
    )
    assert spec is not None and spec.loader is not None
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    base = _BASE_DOCKERFILE.read_text(encoding="utf-8")

    assert probe._recipe_versions() == (
        dockerfile_syntax.argument_default(base, "NODE_VERSION"),
        dockerfile_syntax.argument_default(base, "NPM_VERSION"),
    )


_REWRITE_PATHS = re.compile(
    r"(?<![\w.:-])(?=/(?:tmp(?:/|\b)|opt/|usr/local(?:/|\b)|etc/t3code|root/|var/lib/apt/lists))"
)
_CURL_STUB = (
    'curl() { for a; do if [ "$a" = "-o" ]; then shift; break; fi; shift; done; '
    'cp "$FIXTURE" "$1"; }; '
)


def _base_run_and_args(marker: str) -> tuple[str, dict[str, str]]:
    instructions = logical_instructions(_BASE_DOCKERFILE.read_text(encoding="utf-8"))
    args = {
        key: value
        for item in instructions
        if item.keyword == "ARG" and "=" in item.value
        for key, value in [item.value.split("=", 1)]
    }
    body = next(
        item.value for item in instructions if item.keyword == "RUN" and marker in item.value
    )
    return body, args


def _write_stub(directory: Path, name: str, script: str) -> None:
    path = directory / name
    path.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
    path.chmod(0o755)


def _add_tar_file(archive: tarfile.TarFile, name: str, content: str, mode: int = 0o755) -> None:
    data = content.encode("utf-8")
    info = tarfile.TarInfo(name)
    info.mode = mode
    info.size = len(data)
    archive.addfile(info, io.BytesIO(data))


@pytest.mark.skipif(os.name == "nt", reason="the build step needs a POSIX shell")
def test_node_and_agent_cli_install_prunes_npm_cache_and_node_headers(tmp_path: Path) -> None:
    body, args = _base_run_and_args("/tmp/node.tar.xz")
    root, stubs = tmp_path / "root", tmp_path / "stubs"
    for path in (root / "tmp", root / "root", root / "opt/agent-clis", root / "usr/local", stubs):
        path.mkdir(parents=True)
    tarball = tmp_path / "node.tar.xz"
    prefix = f"node-v{args['NODE_VERSION']}-linux-x64"
    with tarfile.open(tarball, "w:xz") as archive:
        _add_tar_file(archive, f"{prefix}/bin/node", "#!/bin/sh\necho v24\n")
        _add_tar_file(archive, f"{prefix}/bin/npm", _NPM_STUB)
        _add_tar_file(archive, f"{prefix}/include/node/node.h", "/* header */\n", mode=0o644)
    for tool in ("apt-get", "bwrap"):
        _write_stub(stubs, tool, "exit 0")
    env = {
        **os.environ,
        **args,
        "NODE_SHA256": hashlib.sha256(tarball.read_bytes()).hexdigest(),
        "FIXTURE": str(tarball),
        "HOME": str(root / "root"),
        "PATH": f"{root / 'usr/local/bin'}{os.pathsep}{stubs}{os.pathsep}{os.environ['PATH']}",
    }
    result = run_bounded_child(
        ["sh", "-c", _CURL_STUB + _REWRITE_PATHS.sub(str(root), body)], env=env
    )
    assert result.returncode == 0, result.stderr
    for absent in ("root/.npm", "tmp/npm-cache", "usr/local/include/node"):
        assert not (root / absent).exists(), absent
    assert not (
        root / "opt/agent-clis/node_modules/@anthropic-ai/claude-code-linux-x64-musl"
    ).exists()
    for cli in ("claude", "codex"):
        assert (root / "usr/local/bin" / cli).resolve().is_file(), cli


@pytest.mark.skipif(os.name == "nt", reason="the build step needs a POSIX shell")
def test_verilator_build_removes_debug_binaries_before_copy(tmp_path: Path) -> None:
    body, args = _base_run_and_args("Building Verilator")
    root, stubs, strip_log = tmp_path / "root", tmp_path / "stubs", tmp_path / "strip.log"
    for rel in ("tmp", "usr/local/bin", "usr/local/share/verilator/bin"):
        (root / rel).mkdir(parents=True)
    stubs.mkdir()
    _write_stub(stubs, "apt-get", "exit 0")
    _write_stub(stubs, "booley-retry", 'exec "$@"')
    _write_stub(
        stubs, "git", 'case "$1" in init) mkdir -p "$2";; rev-parse) echo "$VERILATOR_REF";; esac'
    )
    _write_stub(
        stubs, "autoconf", 'printf "#!/bin/sh\\nexit 0\\n" > ./configure && chmod +x ./configure'
    )
    _write_stub(
        stubs, "strip", 'for a; do case "$a" in -*) ;; *) echo "$a" >> "$STRIP_LOG";; esac; done'
    )
    make_install = (
        '[ "$1" = "install" ] || exit 0\n'
        "for t in verilator verilator_coverage; do\n"
        '  printf "#!/bin/sh\\necho Verilator %s\\n" "${VERILATOR_VERSION#v}" > "$R/usr/local/bin/$t"\n'
        '  chmod +x "$R/usr/local/bin/$t"\n'
        "done\n"
        "for b in verilator_bin verilator_bin_dbg verilator_coverage_bin verilator_coverage_bin_dbg; do\n"
        '  printf elf > "$R/usr/local/bin/$b"\n'
        "done\n"
        'for b in verilator_bin_dbg verilator_coverage_bin_dbg; do printf w > "$R/usr/local/share/verilator/bin/$b"; done'
    )
    _write_stub(stubs, "make", make_install)
    env = {
        **os.environ,
        **args,
        "R": str(root),
        "STRIP_LOG": str(strip_log),
        "PATH": f"{root / 'usr/local/bin'}{os.pathsep}{stubs}{os.pathsep}{os.environ['PATH']}",
    }
    result = run_bounded_child(["sh", "-c", _REWRITE_PATHS.sub(str(root), body)], env=env)
    assert result.returncode == 0, result.stderr
    stripped = {Path(line).name for line in strip_log.read_text(encoding="utf-8").splitlines()}
    assert {"verilator_bin", "verilator_coverage_bin"} <= stripped
    for base_dir in ("usr/local/bin", "usr/local/share/verilator/bin"):
        for dbg in ("verilator_bin_dbg", "verilator_coverage_bin_dbg"):
            assert not (root / base_dir / dbg).exists(), f"{base_dir}/{dbg}"


@pytest.mark.skipif(os.name == "nt", reason="the build step needs a POSIX shell")
def test_verible_install_ships_only_lint_and_format(tmp_path: Path) -> None:
    body, args = _base_run_and_args("/tmp/verible.tar.gz")
    root, stubs = tmp_path / "root", tmp_path / "stubs"
    for path in (root / "tmp", root / "usr/local/bin", stubs):
        path.mkdir(parents=True)
    tools = (
        "verible-patch-tool",
        "verible-verilog-diff",
        "verible-verilog-format",
        "verible-verilog-kythe-extractor",
        "verible-verilog-kythe-kzip-writer",
        "verible-verilog-lint",
        "verible-verilog-ls",
        "verible-verilog-obfuscate",
        "verible-verilog-preprocessor",
        "verible-verilog-project",
        "verible-verilog-syntax",
    )
    tarball = tmp_path / "verible.tar.gz"
    with tarfile.open(tarball, "w:gz") as archive:
        for tool in tools:
            _add_tar_file(
                archive,
                f"verible-{args['VERIBLE_VERSION']}/bin/{tool}",
                f"#!/bin/sh\necho {tool} {args['VERIBLE_VERSION']}\n",
            )
    _write_stub(stubs, "strip", "exit 0")
    env = {
        **os.environ,
        **args,
        "VERIBLE_SHA256": hashlib.sha256(tarball.read_bytes()).hexdigest(),
        "FIXTURE": str(tarball),
        "PATH": f"{root / 'usr/local/bin'}{os.pathsep}{stubs}{os.pathsep}{os.environ['PATH']}",
    }
    result = run_bounded_child(
        ["sh", "-c", _CURL_STUB + _REWRITE_PATHS.sub(str(root), body)], env=env
    )
    assert result.returncode == 0, result.stderr
    assert sorted(p.name for p in (root / "usr/local/bin").glob("verible*")) == [
        "verible-verilog-format",
        "verible-verilog-lint",
    ]


@pytest.mark.skipif(os.name == "nt", reason="the build step needs a POSIX shell")
@pytest.mark.parametrize(
    ("dockerfile_name", "marker", "tool", "job_flag", "ref_name"),
    [
        pytest.param("base", "Building Yosys", "cmake", "--parallel ", "YOSYS_REF", id="yosys"),
        pytest.param("base", "Building Icarus", "make", "-j", "ICARUS_REF", id="icarus"),
        pytest.param(
            "base", "${NEXTPNR_VERSION}", "cmake", "--parallel ", "NEXTPNR_REF", id="nextpnr"
        ),
        pytest.param("riscv", "Building Spike", "make", "-j", "SPIKE_REF", id="spike"),
        pytest.param("wheel", "cargo build", "cargo", "--jobs ", None, id="bwave"),
    ],
)
@pytest.mark.parametrize(
    ("cpus", "mem_kib", "jobs"),
    [
        pytest.param(4, 67108864, 4, id="few-cpus"),
        pytest.param(24, 16252928, 7, id="memory-bound"),
        pytest.param(8, 1572864, 1, id="floor"),
    ],
)
def test_source_compiles_bound_jobs_by_cpus_and_memory(
    tmp_path: Path,
    dockerfile_name: str,
    marker: str,
    tool: str,
    job_flag: str,
    ref_name: str | None,
    cpus: int,
    mem_kib: int,
    jobs: int,
) -> None:
    """Issue #7754: one job per CPU, at most one per 2 GiB of MemTotal, at least one."""
    dockerfile = (_DOCKER_DIR / f"Dockerfile.{dockerfile_name}").read_text(encoding="utf-8")
    body = next(
        i.value
        for i in logical_instructions(dockerfile)
        if i.keyword == "RUN" and marker in i.value
    )
    root, stubs, meminfo = tmp_path / "root", tmp_path / "stubs", tmp_path / "meminfo"
    (root / "tmp").mkdir(parents=True)
    stubs.mkdir()
    meminfo.write_bytes(f"MemTotal:       {mem_kib} kB\n".encode())
    _write_stub(stubs, "nproc", f"echo {cpus}")
    _write_stub(stubs, "apt-get", "exit 0")
    _write_stub(stubs, "booley-retry", 'exec "$@"')
    _write_stub(
        stubs,
        "git",
        'case "$1" in init) mkdir -p "$2"; : > "$2/autoconf.sh"; '
        'echo "#!/bin/sh" > "$2/configure"; chmod +x "$2/configure"; '
        'mkdir -p "$2/.github/workflows" "$2/libtrellis" "$2/icebox" "$2/icefuzz"; '
        ': > "$2/libtrellis/CMakeLists.txt"; : > "$2/icefuzz/timings_hx1k.txt"; '
        'printf "  %s_REVISION: $REF\\n" ICESTORM TRELLIS > "$2/.github/workflows/arch_ci.yml";; '
        'rev-parse) echo "$REF";; esac',
    )
    _write_stub(stubs, "make", "exit 0")  # IceStorm's database texts, unless make is the tool
    build = PathToolFake(stubs, tool)
    if tool == "cmake":
        build.answer("--target")  # nextpnr's databases, built one at a time
        if ref_name == "NEXTPNR_REF":
            build.answer("--build")  # Project Trellis, compiled first
        build.answer("--build", returncode=97)  # configure succeeds, the compile stops
        build.answer()
    else:
        build.answer(returncode=97)
    env = {**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}"}
    if ref_name:
        env[ref_name] = env["REF"] = dockerfile_syntax.argument_default(dockerfile, ref_name)
    script = _REWRITE_PATHS.sub(str(root), body).replace("/proc/meminfo", str(meminfo))

    result = run_bounded_child(["sh", "-c", script], env=env, check=False)

    assert result.returncode == 97, result.stderr
    compiles = [c.args for c in build.calls() if tool != "cmake" or "--build" in c.args]
    for args in compiles:
        assert "--target" in args or f" {job_flag}{jobs} " in f" {' '.join(args)} "
    if ref_name == "NEXTPNR_REF":  # up to about 4 GiB: serial, before the compile
        databases = ["nextpnr-ecp5-bba", "nextpnr-ice40-bba"]
        assert compiles[-2] == ["--build", "build", "--target", *databases]
    assert f"Using {jobs} compiler jobs" in result.stdout


def _setup_spike_build_stubs(
    tmp_path: Path, case: str, spike_ref: str
) -> tuple[dict[str, str], Path, Path]:
    stubs, opt = tmp_path / "stubs", tmp_path / "opt/riscv"
    strip_log, ldd_log = tmp_path / "strip.log", tmp_path / "ldd.log"
    stubs.mkdir(parents=True, exist_ok=True)
    libs = "libriscv.so libcustomext.so libdisasm.a libfesvr.a" + (
        "" if case == "missing-artifact" else " libsoftfloat.so"
    )
    ldd_out = "libriscv.so => not found" if case == "missing-lib" else "libc.so.6 => /lib/libc"
    spike_cmd = (
        "printf '#!/bin/sh\\nexit 1\\n' "
        if case == "broken-spike"
        else "printf '#!/bin/sh\\ntest \"${1:-}\" = --help && echo ok >&2\\n' "
    )
    dasm_cmd = (
        "printf '#!/bin/sh\\necho bad\\n' "
        if case == "broken-spike-dasm"
        else 'printf \'#!/bin/sh\\nIFS= read -r l\\ntest "$l" = "DASM(00000013)" && echo nop\\n\' '
    )
    scripts = {
        "booley-retry": 'exec "$@"',
        "git": 'case "$1" in init) mkdir -p "$2"; '
        'printf "#!/bin/sh\\nexit 0\\n" > "$2/configure"; chmod +x "$2/configure";; '
        f'rev-parse) echo "{spike_ref}";; esac',
        "make": f'test "$1" = install || exit 0\nmkdir -p "{opt}/bin" "{opt}/lib"\n'
        f'{spike_cmd}> "{opt}/bin/spike"\n{dasm_cmd}> "{opt}/bin/spike-dasm"\n'
        f'chmod +x "{opt}/bin/spike" "{opt}/bin/spike-dasm"\n'
        f'for b in xspike termios-xspike spike-log-parser; do : > "{opt}/bin/$b"; done\n'
        f'for l in {libs}; do : > "{opt}/lib/$l"; done',
        "strip": 'for a in "$@"; do case "$a" in -*) continue;; esac; '
        f'test -f "$a" || exit 1; printf "%s\\n" "$a" >> "{strip_log}"; done',
        "ldd": f'printf "%s\\n" "$1" >> "{ldd_log}"\necho "{ldd_out}"',
    }
    for name, body in scripts.items():
        _write_stub(stubs, name, body)
    env = {
        **os.environ,
        "SPIKE_REF": spike_ref,
        "PATH": f"{stubs}{os.pathsep}{opt / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
    }
    return env, strip_log, ldd_log


@pytest.mark.skipif(os.name == "nt", reason="Spike install requires POSIX shell")
@pytest.mark.parametrize(
    "case", ["good", "missing-lib", "missing-artifact", "broken-spike", "broken-spike-dasm"]
)
def test_riscv_spike_install_prunes_unused_artifacts_and_verifies_kept_binaries(
    tmp_path: Path, case: str
) -> None:
    dockerfile = (_DOCKER_DIR / "Dockerfile.riscv").read_text(encoding="utf-8")
    spike_ref = dockerfile_syntax.argument_default(dockerfile, "SPIKE_REF")
    install = next(
        i.value
        for i in logical_instructions(dockerfile)
        if i.keyword == "RUN" and "Building Spike" in i.value
    )
    opt, spike_dir = tmp_path / "opt/riscv", tmp_path / "spike"
    script = install.replace("/tmp/spike", str(spike_dir)).replace("/opt/riscv", str(opt))
    env, strip_log, ldd_log = _setup_spike_build_stubs(tmp_path, case, spike_ref)
    result = run_bounded_child(["sh", "-c", script], env=env, check=False)
    assert (result.returncode == 0) is (case == "good"), result.stderr
    if case != "good":
        return
    assert sorted(p.name for p in (opt / "bin").iterdir()) == ["spike", "spike-dasm"]
    assert list((opt / "lib").iterdir()) == []
    kept = {str(opt / "bin/spike"), str(opt / "bin/spike-dasm")}
    assert set(strip_log.read_text(encoding="utf-8").splitlines()) == kept
    assert set(ldd_log.read_text(encoding="utf-8").splitlines()) == kept
    assert not spike_dir.exists()


def _add_tar_bytes(tar: tarfile.TarFile, name: str, data: bytes, mode: int = 0o644) -> None:
    info = tarfile.TarInfo(f"xpack-riscv-none-elf-gcc/{name}")
    info.size = len(data)
    info.mode = mode
    tar.addfile(info, io.BytesIO(data))


_H = ("ar", "as", "ld", "ld.bfd", "nm", "objcopy", "objdump", "ranlib", "readelf", "strip")
_XPACK_PY_PRUNED = ("test", "idlelib", "tkinter", "ensurepip")


def _write_xpack_fixture(
    tarball: Path,
    gcc_version: str,
    *,
    omit_py_subdir: str | None = None,
    dangling_bin_link: str | None = None,
) -> None:
    libexec = f"libexec/gcc/riscv-none-elf/{gcc_version}"
    libgcc = f"lib/gcc/riscv-none-elf/{gcc_version}"
    bins = ("gcc", f"gcc-{gcc_version}", "c++", "g++", "gdb", "gdb-py3", "gfortran", "lto-dump")
    with tarfile.open(tarball, "w:gz") as tar:
        for name in bins:
            _add_tar_bytes(tar, f"bin/riscv-none-elf-{name}", b"#!/bin/sh\necho gcc\n", 0o755)
        for helper in _H:
            tag = "ld" if helper == "ld.bfd" else helper
            body = f"#!/bin/sh\n# {tag}\n".encode()
            _add_tar_bytes(tar, f"bin/riscv-none-elf-{helper}", body, 0o755)
            _add_tar_bytes(tar, f"riscv-none-elf/bin/{helper}", body, 0o755)
        if dangling_bin_link is not None:
            info = tarfile.TarInfo(f"xpack-riscv-none-elf-gcc/bin/{dangling_bin_link}")
            info.type = tarfile.SYMTYPE
            info.linkname = "missing-target"
            tar.addfile(info)
        for idx in range(32):
            sub = f"m{idx:02d}"
            for base, dup, diff in (
                ("libc.a", "libg.a", False),
                ("libc_nano.a", "libg_nano.a", idx >= 22),
            ):
                data = f"{base}-{idx}".encode()
                _add_tar_bytes(tar, f"riscv-none-elf/lib/{sub}/{base}", data)
                _add_tar_bytes(tar, f"riscv-none-elf/lib/{sub}/{dup}", b"diff" if diff else data)
            for rel in (
                f"riscv-none-elf/lib/{sub}/libgfortran.a",
                f"riscv-none-elf/lib/{sub}/libgfortran.spec",
                f"{libgcc}/{sub}/finclude/m.mod",
                f"{libgcc}/{sub}/libcaf_single.a",
            ):
                _add_tar_bytes(tar, rel, b"gf")
        for rel in (
            f"{libexec}/f951",
            f"{libexec}/plugin/gengtype",
            f"{libexec}/liblto_plugin.so",
            f"{libgcc}/include/ISO_Fortran_binding.h",
            f"{libgcc}/plugin/include/gcc-plugin.h",
            f"{libgcc}/plugin/gtype.state",
            f"{libgcc}/plugin/libcc1plugin.so",
            "lib/python3.13/os.pyc",
            *(
                f"lib/python3.13/{name}/x.py"
                for name in _XPACK_PY_PRUNED
                if name != omit_py_subdir
            ),
        ):
            _add_tar_bytes(tar, rel, b"payload")


def _xpack_expected_paths(gcc_version: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    libexec, libgcc = (
        f"libexec/gcc/riscv-none-elf/{gcc_version}",
        f"lib/gcc/riscv-none-elf/{gcc_version}",
    )
    triples = ("riscv-none-elf", "riscv32-unknown-elf", "riscv64-unknown-elf")
    absent = (
        *(f"bin/{t}-{tool}" for t in triples for tool in ("gfortran", "lto-dump")),
        f"{libexec}/f951",
        f"{libexec}/plugin/gengtype",
        f"{libgcc}/include/ISO_Fortran_binding.h",
        f"{libgcc}/plugin/include",
        f"{libgcc}/plugin/gtype.state",
        *(f"lib/python3.13/{name}" for name in _XPACK_PY_PRUNED),
    )
    kept = (
        "bin/riscv-none-elf-gdb",
        "bin/riscv-none-elf-gdb-py3",
        f"{libexec}/liblto_plugin.so",
        f"{libgcc}/plugin/libcc1plugin.so",
        "lib/python3.13/os.pyc",
    )
    return absent, kept


def _run_xpack_install(
    text: str, release: str, tarball: Path, opt_riscv: Path, dl_path: Path
) -> int:
    install = (
        next(
            item.value
            for item in logical_instructions(text)
            if item.keyword == "RUN" and "Installing xPack RISC-V GNU toolchain" in item.value
        )
        .replace("/opt/riscv", str(opt_riscv))
        .replace("/tmp/riscv-toolchain.tar.gz", str(dl_path))
    )
    env = {
        **os.environ,
        "XPACK_GCC_VERSION": release,
        "XPACK_GCC_SHA256": hashlib.sha256(tarball.read_bytes()).hexdigest(),
        "FIXTURE_TAR": str(tarball),
    }
    curl = 'curl() { for arg; do if [ "$arg" = "-o" ]; then shift; break; fi; shift; done; cp "$FIXTURE_TAR" "$1"; }; '
    return run_bounded_child(["sh", "-c", curl + install], env=env, check=False).returncode


@pytest.mark.skipif(os.name == "nt", reason="xPack install requires POSIX shell and tar")
def test_riscv_xpack_install_prunes_unused_components_and_hardlinks_nano(tmp_path: Path) -> None:
    text = (_DOCKER_DIR / "Dockerfile.riscv").read_text(encoding="utf-8")
    release = dockerfile_syntax.argument_default(text, "XPACK_GCC_VERSION")
    gcc_version = release.rsplit("-", 1)[0]
    tarball, opt_riscv = tmp_path / "xpack.tar.gz", tmp_path / "opt-riscv"
    _write_xpack_fixture(tarball, gcc_version)
    assert _run_xpack_install(text, release, tarball, opt_riscv, tmp_path / "dl.tar.gz") == 0
    absent, kept = _xpack_expected_paths(gcc_version)
    for rel in absent:
        assert not (opt_riscv / rel).exists() and not (opt_riscv / rel).is_symlink(), rel
    assert all((opt_riscv / rel).exists() for rel in kept)
    assert not [p for p in (opt_riscv / "bin").iterdir() if p.is_symlink() and not p.exists()]
    for idx in range(32):
        sub = opt_riscv / "riscv-none-elf/lib" / f"m{idx:02d}"
        gcc_sub = opt_riscv / f"lib/gcc/riscv-none-elf/{gcc_version}/m{idx:02d}"
        assert not (sub / "libgfortran.a").exists() and not (sub / "libgfortran.spec").exists()
        assert not (gcc_sub / "finclude").exists() and not (gcc_sub / "libcaf_single.a").exists()
        assert ((sub / "libc_nano.a").stat().st_ino == (sub / "libg_nano.a").stat().st_ino) is (
            idx < 22
        ), idx


@pytest.mark.skipif(os.name == "nt", reason="xPack install requires POSIX shell and tar")
def test_riscv_xpack_install_aborts_on_missing_python_subdir_or_dangling_symlink(
    tmp_path: Path,
) -> None:
    text = (_DOCKER_DIR / "Dockerfile.riscv").read_text(encoding="utf-8")
    release = dockerfile_syntax.argument_default(text, "XPACK_GCC_VERSION")
    gcc_version = release.rsplit("-", 1)[0]
    for label, kwargs in (
        ("missing-py", {"omit_py_subdir": "ensurepip"}),
        ("dangling-bin", {"dangling_bin_link": "aaa-broken"}),
    ):
        case = tmp_path / label
        case.mkdir()
        tarball = case / "xpack.tar.gz"
        _write_xpack_fixture(tarball, gcc_version, **kwargs)
        assert _run_xpack_install(text, release, tarball, case / "opt", case / "dl.tar.gz") != 0


def test_sandbox_dockerfiles_declare_schema_v1_labels() -> None:
    """Each shipped Dockerfile declares schema-1 ARGs/LABELs in its final stage after the last RUN."""
    for name, has_parent in (
        ("Dockerfile.base", False),
        ("Dockerfile.substrate", True),
        ("Dockerfile.riscv", True),
        ("Dockerfile.wheel", True),
    ):
        text = (_DOCKER_DIR / name).read_text(encoding="utf-8")
        final_stage = dockerfile_syntax.from_references(text)[-1].stage
        final_arg_objs = {
            arg.name: arg
            for arg in dockerfile_syntax.build_arguments(text)
            if arg.stage == final_stage
        }
        final_args = {name_: arg.default for name_, arg in final_arg_objs.items()}
        assert final_args.get("BOOLEY_IMAGE_SCHEMA") == "unknown", name
        assert final_args.get("BOOLEY_IMAGE_INPUT_HASH") == "unknown", name
        assert ("BOOLEY_IMAGE_PARENT_ID" in final_args) is has_parent, name
        if has_parent:
            assert final_args["BOOLEY_IMAGE_PARENT_ID"] == "unknown", name
        instructions = logical_instructions(text)
        last_run = max(item.last_line for item in instructions if item.keyword == "RUN")
        for arg_name in (
            ("BOOLEY_IMAGE_SCHEMA", "BOOLEY_IMAGE_INPUT_HASH", "BOOLEY_IMAGE_PARENT_ID")
            if has_parent
            else ("BOOLEY_IMAGE_SCHEMA", "BOOLEY_IMAGE_INPUT_HASH")
        ):
            assert final_arg_objs[arg_name].line > last_run, (name, arg_name)
        tail_labels = " ".join(
            item.value for item in instructions if item.keyword == "LABEL" and item.line > last_run
        )
        assert "io.booley.image.schema=${BOOLEY_IMAGE_SCHEMA}" in tail_labels, name
        assert "io.booley.image.input-hash=${BOOLEY_IMAGE_INPUT_HASH}" in tail_labels, name
        assert ("io.booley.image.parent-id=" in tail_labels) is has_parent, name
        if has_parent:
            assert "io.booley.image.parent-id=${BOOLEY_IMAGE_PARENT_ID}" in tail_labels, name
        if name == "Dockerfile.wheel":
            assert final_args.get("BOOLEY_WHEEL_SOURCE_FINGERPRINT") == "unknown"
            all_labels = " ".join(item.value for item in instructions if item.keyword == "LABEL")
            assert (
                "io.booley.wheel.source-fingerprint=${BOOLEY_WHEEL_SOURCE_FINGERPRINT}"
                in all_labels
            )
            assert "io.booley.wheel.sha256=${BOOLEY_WHEEL_SHA256}" in all_labels
        if name == "Dockerfile.riscv":
            tooling_stage = next(
                ref.stage
                for ref in dockerfile_syntax.from_references(text)
                if ref.alias == "riscv-tooling"
            )
            tooling_names = {
                arg.name
                for arg in dockerfile_syntax.build_arguments(text)
                if arg.stage == tooling_stage
            }
            assert not any(arg.startswith("BOOLEY_IMAGE_") for arg in tooling_names)
