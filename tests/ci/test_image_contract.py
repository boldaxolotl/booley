from __future__ import annotations

import gzip
import hashlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tarfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

import dockerfile_syntax
import pytest
from tests.path_tool_fake import PathToolFake
from tests.subprocess_budget import run_bounded_child
from tests.time_budget import hang_guard_s, scaled

DOCKER_DIR = Path(__file__).parents[2] / "src/booley/data/docker"
SCRIPT = Path(__file__).parents[2] / ".github/scripts/image_contract.py"
CONTRACT = Path(__file__).parents[2] / ".github/contracts/session-runtime.toml"
SPEC = importlib.util.spec_from_file_location("image_contract", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
image_contract = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(image_contract)


def test_repository_contract_distinguishes_standard_and_riscv_capabilities() -> None:
    standard = image_contract.load_contract(CONTRACT, "standard")
    riscv = image_contract.load_contract(CONTRACT, "riscv")

    assert "gcc" in standard["required_commands"]
    assert "rustc" not in standard["required_commands"]
    assert "/usr/local/cargo" in standard["absent_paths"]
    assert "riscv-none-elf-gcc" not in standard["required_commands"]
    assert "riscv-none-elf-gcc" in riscv["required_commands"]
    assert "riscv32-unknown-elf-g++" in riscv["required_commands"]
    assert "riscv64-unknown-elf-g++" in riscv["required_commands"]
    for command in ("pdftotext", "pdftoppm"):
        for contract in (standard, riscv):
            assert contract["required_commands"].count(command) == 1, command
    assert len(riscv["probes"]) > len(standard["probes"])

    multilib_probe = next(
        probe for probe in riscv["probes"] if probe["name"] == "RISC-V multilib C and C++ links"
    )
    for architecture in (
        "rv32i ilp32",
        "rv32im ilp32",
        "rv32imc ilp32",
        "rv32e ilp32e",
        "rv32imaf ilp32f",
        "rv32imafd ilp32d",
        "rv64gc lp64d",
    ):
        assert architecture in multilib_probe["command"]
    assert "riscv32-unknown-elf riscv64-unknown-elf" in multilib_probe["command"]


def test_native_bwave_is_the_bwave_on_path() -> None:
    standard = image_contract.load_contract(CONTRACT, "standard")
    wheel = (DOCKER_DIR / "Dockerfile.wheel").read_text(encoding="utf-8")

    assert any("/usr/local/bin/bwave" in group for group in standard["hard_link_groups"])
    assert "ENV BOOLEY_BWAVE_BIN=/usr/local/bin/bwave\n" in wheel
    for name in ("Dockerfile.substrate", "Dockerfile.base"):
        assert "booley.bwave.cli" not in (DOCKER_DIR / name).read_text(encoding="utf-8")


_PRUNED_SPIKE_PATHS = (
    *(f"/opt/riscv/bin/{b}" for b in ("xspike", "termios-xspike", "spike-log-parser")),
    *(
        f"/opt/riscv/lib/{lib}"
        for lib in (
            "libriscv.so",
            "libcustomext.so",
            "libdisasm.a",
            "libfesvr.a",
            "libsoftfloat.so",
        )
    ),
)


def test_repository_contract_preserves_slimmed_image_payload() -> None:
    standard = image_contract.load_contract(CONTRACT, "standard")
    riscv = image_contract.load_contract(CONTRACT, "riscv")

    assert "/OpenROAD" in standard["absent_paths"]
    assert (
        "/opt/agent-clis/node_modules/@anthropic-ai/claude-code-linux-x64-musl"
        in standard["absent_paths"]
    )
    for path in (
        "/usr/local/bin/iverilog",
        "/usr/local/bin/nextpnr-ecp5",
        "/usr/local/bin/nextpnr-ice40",
        "/usr/local/bin/verilator_bin",
        "/usr/local/bin/verilator_coverage_bin",
        "/usr/local/bin/verible-verilog-lint",
    ):
        assert path in standard["stripped_elf"]
    for binary in ("spike", "spike-dasm"):
        assert binary in riscv["required_commands"]
        assert f"/opt/riscv/bin/{binary}" in riscv["required_paths"]
        assert f"/opt/riscv/bin/{binary}" in riscv["stripped_elf"]
    for binary in ("xspike", "termios-xspike", "spike-log-parser"):
        assert binary not in riscv["required_commands"]
    for path in _PRUNED_SPIKE_PATHS:
        assert path in riscv["absent_paths"]
        assert path not in riscv["required_paths"]
        assert path not in riscv["stripped_elf"]
    assert any(probe["name"] == "xPack duplicate files share storage" for probe in riscv["probes"])
    spike_probe = next(
        probe
        for probe in riscv["probes"]
        if probe["name"] == "Spike arithmetic reference and extlib loading"
    )
    assert "SPIKE_EXTLIB_MARKER" in spike_probe["command"]
    assert "--extlib=" in spike_probe["command"]
    assert "li t1, 61" in spike_probe["command"]
    for contract in (standard, riscv):
        assert {"nextpnr-ecp5", "nextpnr-ice40"} <= set(contract["required_commands"])
    # The image carries no activity hook, and no agent policy runs one (ADR 0093).
    retired_hook = "session_activity_hook"
    for contract in (standard, riscv):
        assert f"/usr/local/libexec/booley/{retired_hook}.py" in contract["absent_paths"]
        assert f"/usr/local/libexec/booley/{retired_hook}.py" not in contract["required_paths"]
        for pruned in (
            "/opt/agent-clis/node_modules/@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl/codex-resources/voice/bin/codex-voice-host",
            "/opt/t3code/node_modules/@ff-labs/fff-bin-linux-x64-musl",
        ):
            assert pruned in contract["absent_paths"], pruned
        for kept in (
            "/opt/agent-clis/node_modules/@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl/codex-path/rg",
            "/opt/t3code/node_modules/@ff-labs/fff-bin-linux-x64-gnu/libfff_c.so",
            "/opt/t3code/node_modules/@transcribe-cpp",
            "/opt/t3code/node_modules/@cursor",
        ):
            assert kept in contract["required_paths"], kept
        assert any(
            probe["name"] == "T3 Code and Codex retained helpers" for probe in contract["probes"]
        )
        assert "/opt/or-tools" in contract["absent_paths"]
        assert not any(path.startswith("/opt/or-tools") for path in contract["required_paths"])
    for policy in ("claude-managed-settings.json", "codex-requirements.toml", "Dockerfile.base"):
        assert retired_hook not in (DOCKER_DIR / policy).read_text(encoding="utf-8"), policy


def test_openroad_source_archive_contract_matches_runtime_base() -> None:
    dockerfile = (DOCKER_DIR / "Dockerfile.base").read_text(encoding="utf-8")
    revision = dockerfile_syntax.argument_default(dockerfile, "OPENROAD_SOURCE_REF")
    xz_archive = f"/usr/local/share/doc/openroad/OpenROAD-{revision}.tar.xz"
    gz_archive = f"/usr/local/share/doc/openroad/OpenROAD-{revision}.tar.gz"
    for flavor in ("standard", "riscv"):
        contract = image_contract.load_contract(CONTRACT, flavor)
        assert xz_archive in contract["required_paths"]
        assert gz_archive in contract["absent_paths"]
        assert "/usr/bin/openroad" not in contract["stripped_elf"]
    notices = (Path(__file__).parents[2] / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert xz_archive in notices
    assert gz_archive not in notices


def _stage_openroad_probe(tmp_path: Path, rev: str, case: str) -> tuple[Path, Path, Path]:
    doc, bin_dir = tmp_path / "openroad", tmp_path / "bin"
    doc.mkdir()
    bin_dir.mkdir()
    archive = doc / f"OpenROAD-{rev}.tar.xz"
    entries = [
        ("./src/rsz/src/Resizer.tcl", b"bad\n" if case == "bad-sentinel" else b"good\n"),
        ("./test/BUILD", b""),
        ("./LICENSE", b""),
        ("./src/sta/LICENSE", b""),
    ]
    if case != "missing-regression-bzl":
        entries.append(("./test/regression.bzl", b""))
    with tarfile.open(archive, "w:gz" if case == "gzip-archive" else "w:xz") as tar:
        for member, data in entries:
            info = tarfile.TarInfo(member)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    (doc / "BOOLEY-SOURCE.txt").write_text(f"Corresponding Source: {archive}\n", encoding="utf-8")
    (doc / "LICENSE").write_text("BSD\n", encoding="utf-8")
    (doc / "OpenSTA-LICENSE").write_text("GPL\n", encoding="utf-8")
    shutil.copyfile(DOCKER_DIR / "openroad-source-manifest.json", doc / "source-manifest.json")
    fake_bin = tmp_path / "openroad-bin"
    (bin_dir / "python3").symlink_to(sys.executable)
    status = "stripped" if case == "stripped-binary" else "not stripped"
    PathToolFake(bin_dir, "file").answer("-b", str(fake_bin), stdout=f"ELF 64-bit, {status}\n")
    return doc, bin_dir, fake_bin


@pytest.mark.skipif(
    shutil.which("xz") is None, reason="OpenROAD archive probe requires Linux bash and xz"
)
@pytest.mark.parametrize(
    "case", ["valid", "bad-sentinel", "missing-regression-bzl", "stripped-binary", "gzip-archive"]
)
def test_openroad_contract_probe_enforces_xz_archive_and_unstripped_binary(
    tmp_path: Path, case: str
) -> None:
    probes = [
        p
        for f in ("standard", "riscv")
        for p in image_contract.load_contract(CONTRACT, f)["probes"]
        if p["name"] == "OpenROAD Corresponding Source archive and unstripped binary"
    ]
    assert len(probes) == 2 and probes[0] == probes[1], "missing shared OpenROAD probe"
    df = (DOCKER_DIR / "Dockerfile.base").read_text(encoding="utf-8")
    rev = dockerfile_syntax.argument_default(df, "OPENROAD_SOURCE_REF")
    sha = dockerfile_syntax.argument_default(df, "OPENROAD_SOURCE_SENTINEL_SHA256")
    doc, bin_dir, fake_bin = _stage_openroad_probe(tmp_path, rev, case)
    cmd = (
        probes[0]["command"]
        .replace("/usr/local/share/doc/openroad", str(doc))
        .replace("/usr/bin/openroad", str(fake_bin))
        .replace(sha, hashlib.sha256(b"good\n").hexdigest())
    )
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    res = run_bounded_child(["bash", "-euo", "pipefail", "-c", cmd], env=env, check=False)
    assert (res.returncode == 0) is (case == "valid"), res.stderr


def test_retired_editor_extensions_are_absent_from_the_image() -> None:
    retired = (
        "/usr/local/libexec/booley/live-server-0.4.20.vsix",
        "/usr/local/libexec/booley/veriloghdl-1.29.1.vsix",
        "/usr/local/share/booley/licenses",
    )
    for flavor in ("standard", "riscv"):
        contract = image_contract.load_contract(CONTRACT, flavor)
        for path in retired:
            assert path in contract["absent_paths"], path
            assert not any(kept.startswith(path) for kept in contract["required_paths"]), path
    # Supply chain: the build pulls in no editor extension.
    dockerfile = (DOCKER_DIR / "Dockerfile.base").read_text(encoding="utf-8")
    assert "open-vsx.org" not in dockerfile
    assert ".vsix" not in dockerfile


def test_riscv_gcc_link_matches_the_tooling_pin() -> None:
    dockerfile = (DOCKER_DIR / "Dockerfile.riscv").read_text(encoding="utf-8")
    release = dockerfile_syntax.argument_default(dockerfile, "XPACK_GCC_VERSION")
    gcc_version = release.rsplit("-", 1)[0]
    probes = image_contract.load_contract(CONTRACT, "riscv")["probes"]
    commands = "\n".join(probe["command"] for probe in probes)
    assert f"/opt/riscv/bin/riscv-none-elf-gcc-{gcc_version}\n" in commands + "\n"


_PROBE = 'schema = 1\n[common]\n[[common.probe]]\nname = "probe"\ncommand = "true"\n'


@pytest.mark.parametrize(
    ("contract", "message"),
    [
        (
            'schema = 1\n[common]\nhard_link_groups = [["/one"]]\n[standard]\n',
            "at least two paths",
        ),
        ("schema = true\n[common]\n[standard]\n", "runtime contract schema"),
        *(
            (f"{_PROBE}timeout_seconds = {json.dumps(value)}\n[standard]\n", "timeout_seconds")
            for value in (True, 0, -1, "5")
        ),
    ],
    ids=["one-path-group", "boolean-schema", "bool-timeout", "zero-timeout", "negative", "string"],
)
def test_contract_rejects_invalid_definitions(tmp_path: Path, contract: str, message: str) -> None:
    path = tmp_path / "contract.toml"
    path.write_text(contract, encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        image_contract.load_contract(path, "standard")


@pytest.mark.parametrize("command", ["stat", "date", "sort", "cp"])
def test_coreutils_contract_rejects_non_gnu_default(tmp_path: Path, command: str) -> None:
    contract = image_contract.load_contract(CONTRACT, "standard")
    probe = next(
        probe
        for probe in contract["probes"]
        if probe["name"] == "GNU coreutils defaults and shell compatibility"
    )
    # An explicit environment excludes inherited BASH_ENV and other startup hooks.
    default_path = f"/usr/local/bin{os.pathsep}{os.defpath}"
    environment = {"PATH": default_path, "HOME": str(tmp_path), "LANG": "C", "LC_ALL": "C"}
    identity = run_bounded_child(["stat", "--version"], env=environment, check=False)
    if "GNU coreutils" not in identity.stdout:
        pytest.skip("GNU coreutils host prerequisite unavailable; run in the Sandbox Image")
    marker = f"non-GNU replacement: {command}"
    for replace_command in (False, True):
        if replace_command:
            replacement = tmp_path / command
            replacement.write_text(
                f"#!/bin/sh\nprintf '%s\\n' '{marker}' >&2\n"
                "printf '%s\\n' 'uutils coreutils 0.8.0'\n",
                encoding="utf-8",
            )
            replacement.chmod(0o755)
            environment["PATH"] = f"{tmp_path}{os.pathsep}{default_path}"
        result = run_bounded_child(
            ["bash", "-euo", "pipefail", "-c", probe["command"]], env=environment, check=False
        )
        if replace_command:
            assert result.returncode != 0, result.stdout
            assert marker in result.stderr, result.stderr
        else:
            assert result.returncode == 0, result.stderr


# --- exported-layer hard-link audit (issue #828) ---------------------------------

ON_PATH = "usr/local/bin/bwave"
PACKAGE = "usr/lib/python3/dist-packages/booley/data/bin/bwave"
GROUP = [[f"/{ON_PATH}", f"/{PACKAGE}"]]

# An entry is (name, kind, linkname); kind is file, hardlink or symlink.
Entry = tuple[str, str, str]
FILE_ON_PATH: Entry = (ON_PATH, "file", "")
FILE_PACKAGE: Entry = (PACKAGE, "file", "")
LINK_PACKAGE: Entry = (PACKAGE, "hardlink", ON_PATH)


def _layer_tar(entries: list[Entry], compression: str) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, kind, linkname in entries:
            info = tarfile.TarInfo(f"./{name}" if kind != "symlink" else name)
            if kind == "file":
                data = b"payload"
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            else:
                info.type = tarfile.LNKTYPE if kind == "hardlink" else tarfile.SYMTYPE
                info.linkname = linkname
                tar.addfile(info)
    raw = buffer.getvalue()
    if compression == "gzip":
        return gzip.compress(raw)
    if compression == "zstd":
        from compression import zstd

        return zstd.compress(raw)
    return raw


def _archive(layers: list[tuple[list[Entry], str]], *, legacy: bool = False) -> io.BytesIO:
    """A `docker save` stream: layers are (entries, compression) lowest first."""
    outer = io.BytesIO()
    names: list[str] = []
    with tarfile.open(fileobj=outer, mode="w") as tar:

        def add(name: str, data: bytes) -> None:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))

        for index, (entries, compression) in enumerate(layers):
            name = f"{index}/layer.tar" if legacy else f"blobs/sha256/{index:064x}"
            add(name, _layer_tar(entries, compression))
            names.append(name)
        if legacy:
            # Legacy docker-archive dedupe: a manifest layer that is a symlink.
            alias = tarfile.TarInfo("alias/layer.tar")
            alias.type = tarfile.SYMTYPE
            alias.linkname = "../0/layer.tar"
            tar.addfile(alias)
            names[0] = "alias/layer.tar"
        add("blobs/sha256/" + "f" * 64, b'{"config": "not a layer"}')
        add("manifest.json", json.dumps([{"Config": "cfg", "Layers": names}]).encode())
    outer.seek(0)
    return outer


def _tar_of(members: dict[str, bytes]) -> io.BytesIO:
    outer = io.BytesIO()
    with tarfile.open(fileobj=outer, mode="w") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    outer.seek(0)
    return outer


def _blob_archive(name: str, blob: bytes) -> io.BytesIO:
    """A `docker save` stream whose only layer is *blob* under *name*."""
    manifest = json.dumps([{"Layers": [name]}]).encode()
    return _tar_of({name: blob, "manifest.json": manifest})


_LINKED: list[tuple[list[Entry], str]] = [([FILE_ON_PATH, LINK_PACKAGE], "gzip")]
_SPLIT = "carried by 2 exported layers (expected 1)"
_NOT_ONE_SET = "not one tar hard-link set"


def _layered(*layers: tuple[list[Entry], str], legacy: bool = False) -> Callable[[], io.BytesIO]:
    return lambda: _archive(list(layers), legacy=legacy)


def _row(case: str, archive: Callable[[], io.BytesIO], *errors: str) -> object:
    return pytest.param(archive, list(errors), id=case)


_AUDIT_CASES = [
    _row("containerd-split", _layered(([FILE_ON_PATH], "gzip"), ([FILE_PACKAGE], "gzip")), _SPLIT),
    _row(
        "classic-copy-up-split",
        _layered(([FILE_ON_PATH], "plain"), ([FILE_ON_PATH, LINK_PACKAGE], "plain")),
        _SPLIT,
    ),
    _row(
        "hardlink-to-other-file",
        _layered(([FILE_ON_PATH, (PACKAGE, "hardlink", "usr/bin/other")], "gzip")),
        "not one tar hard-link set in exported layer 0",
    ),
    _row(
        "symlink-at-path",
        _layered(([FILE_ON_PATH, (PACKAGE, "symlink", ON_PATH)], "gzip")),
        _NOT_ONE_SET,
    ),
    _row("two-files", _layered(([FILE_ON_PATH, FILE_PACKAGE], "gzip")), _NOT_ONE_SET),
    _row(
        "missing-everywhere",
        _layered(([("etc/os-release", "file", "")], "gzip")),
        "carried by 0 exported layers (expected 1)",
    ),
    _row(
        "unreadable-layer",
        lambda: _blob_archive("blobs/sha256/aa", b"this is not a tar archive" * 50),
        "exported layer is unreadable: blobs/sha256/aa",
    ),
    _row("legacy-symlinked-layer", _layered((_LINKED[0][0], "plain"), legacy=True)),
    pytest.param(
        _layered((_LINKED[0][0], "zstd")),
        [],
        id="zstd-decodes",
        marks=pytest.mark.skipif(sys.version_info < (3, 14), reason="zstd needs compression.zstd"),
    ),
    _row(
        "no-manifest-entry",
        lambda: _tar_of({"manifest.json": b"[]"}),
        "exported archive must describe exactly one image (manifest.json has 0)",
    ),
]


@pytest.mark.parametrize(("archive", "expected"), _AUDIT_CASES)
def test_layer_audit_verdicts(archive: Callable[[], io.BytesIO], expected: list[str]) -> None:
    _, errors = image_contract.audit_layer_links(archive(), GROUP)

    assert len(errors) == len(expected), errors
    assert all(want in error for want, error in zip(expected, errors, strict=True)), errors


def test_layer_audit_accepts_group_carried_by_one_layer() -> None:
    archive = _archive([([("etc/os-release", "file", "")], "plain"), *_LINKED])

    rows, errors = image_contract.audit_layer_links(archive, GROUP)

    assert errors == []
    assert {row["type"] for row in rows} == {"file", "hardlink"}
    assert {row["layer"] for row in rows} == {rows[0]["layer"]}


def test_layer_audit_names_zstd_when_it_cannot_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    # boundary: interpreter; it has compression.zstd and no input of the audit removes it
    monkeypatch.setattr(image_contract, "_zstd", None)
    layer = b"\x28\xb5\x2f\xfd" + b"\0" * 64

    _, errors = image_contract.audit_layer_links(_blob_archive("blobs/sha256/bb", layer), GROUP)

    assert errors == [
        "exported layer blobs/sha256/bb is zstd-compressed; auditing it needs Python >= 3.14"
    ]


# `validate` drives a fake `docker` found on PATH; a bare name does not reach a .cmd on Windows.
_PASSING = {"errors": [], "hard_links": [], "absent_paths": [], "probes": []}
# Runs the container's ``python3 -c`` argument on the contract fed on stdin.
_RUN_PROBE = f"""import subprocess, sys
done = subprocess.run(
    [sys.executable, "-c", args[args.index("-c") + 1]],
    input=text, capture_output=True, text=True, timeout={hang_guard_s()},
)
stdout, stderr, returncode = done.stdout, done.stderr, done.returncode
"""


def _identity(name: str, layers: list[str]) -> str:
    document = {"Id": f"sha256:{name}", "Os": "linux", "Architecture": "amd64"}
    document["Config"] = {"User": "agent", "WorkingDir": "/work"}
    document["RootFS"] = {"Layers": layers}
    return json.dumps([document])


def _save_answer(tmp_path: Path, archive: io.BytesIO, then: str = "") -> str:
    """A ``docker save`` script streaming *archive*, then running *then*."""
    fixture = tmp_path / "save.tar"
    fixture.write_bytes(archive.getvalue())
    return (
        "import os, sys, time\n"
        f"sys.stdout.buffer.write(open({str(fixture)!r}, 'rb').read())\n"
        f"sys.stdout.flush()\n{then}"
    )


def _docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    save: str,
    probe: dict[str, object] | str = _PASSING,
    layers: tuple[str, ...] = ("one", "two", "three"),
) -> PathToolFake:
    """A ``docker`` on PATH. A dict *probe* is the ``run`` report; a str is its script."""
    docker = PathToolFake.install(tmp_path / "bin", "docker", monkeypatch)
    docker.answer("image", "inspect", "base", stdout=_identity("base", ["one", "two"]))
    docker.answer("image", "inspect", stdout=_identity("img", list(layers)))
    if isinstance(probe, str):
        docker.answer("run", reads_input=True, script=probe)
    else:
        docker.answer("run", stdout=json.dumps(probe))
    docker.answer("save", script=save)
    return docker


def _contract(tmp_path: Path, groups: list[list[str]], extra: str = "") -> Path:
    path = tmp_path / "contract.toml"
    path.write_text(
        f"schema = 1\n[common]\nhard_link_groups = {json.dumps(groups)}\n{extra}[standard]\n",
        encoding="utf-8",
    )
    return path


def test_validate_records_probe_absence_hard_links_and_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    first.write_text("same bytes", encoding="utf-8")
    os.link(first, second)
    absent, missing = tmp_path / "absent", tmp_path / "missing"
    groups = [[str(first), str(second)], [str(missing), str(first)]]
    extra = (
        f'required_commands = ["sh"]\nabsent_paths = {json.dumps([str(absent)])}\n'
        '[[common.probe]]\nname = "shell"\ncommand = "test 2 -eq 2"\n'
    )
    _docker(tmp_path, monkeypatch, save=_save_answer(tmp_path, _archive([])), probe=_RUN_PROBE)

    evidence = image_contract.validate(
        "img", "standard", _contract(tmp_path, groups, extra), "base"
    )

    report = evidence["assertions"]
    assert [group["same_inode"] for group in report["hard_links"]] == [True, False]
    assert report["absent_paths"] == [{"path": str(absent), "absent": True}]
    assert report["probes"][0]["returncode"] == 0
    assert any("hard-link path is unavailable" in error for error in report["errors"])
    assert all(str(missing) in error for error in report["errors"])  # only that group
    assert evidence["layers"]["prefix_match"] is True
    assert evidence["layers"]["additional_layer_count"] == 1


def test_validate_keeps_probe_and_layer_failures_in_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    split = _archive([([FILE_ON_PATH], "gzip"), ([FILE_PACKAGE], "gzip")])
    _docker(
        tmp_path,
        monkeypatch,
        save=_save_answer(tmp_path, split),
        probe=_PASSING | {"errors": ["missing command"]},
        layers=("one", "different", "three"),
    )

    evidence = image_contract.validate("img", "standard", _contract(tmp_path, GROUP), "base")

    missing, split_error, prefix = evidence["errors"]
    assert missing == "missing command"
    assert split_error.startswith("hard-link group is carried by 2 exported layers")
    assert prefix == "derived image RootFS layers do not prefix-match its base image"
    assert len(evidence["layer_links"]) == 2


def _non_daemon_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t is not threading.main_thread() and not t.daemon]


def test_validate_audits_docker_save_promptly_and_leaves_no_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _docker(tmp_path, monkeypatch, save=_save_answer(tmp_path, _archive(_LINKED)))
    contract = _contract(tmp_path, GROUP)
    before = _non_daemon_threads()

    started = time.monotonic()
    evidence = image_contract.validate("img", "standard", contract, None)

    assert evidence["errors"] == []
    assert evidence["layer_links"]
    assert time.monotonic() - started < scaled(10)
    assert _non_daemon_threads() == before


@pytest.mark.parametrize("failure", ["exit", "hung", "closed-output"])
def test_validate_fails_on_a_failed_docker_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    if failure == "exit":
        save = "import sys\nsys.stderr.write('no such image')\nreturncode = 3\n"
        message = "no such image"
    elif failure == "hung":
        save, message = "import time\ntime.sleep(60)\n", "deadline"
        # boundary: clock; no test can wait 900 s and no input of validate sets the bound
        monkeypatch.setattr(image_contract, "_DOCKER_SAVE_DEADLINE_SECONDS", scaled(1))
    else:
        save = _save_answer(tmp_path, _archive(_LINKED), "os.close(1)\ntime.sleep(60)\n")
        message = "did not exit"
        # boundary: clock; no test can wait 60 s and no input of validate sets the bound
        monkeypatch.setattr(image_contract, "_DOCKER_SAVE_EXIT_GRACE_SECONDS", scaled(1))
    _docker(tmp_path, monkeypatch, save=save)
    contract = _contract(tmp_path, GROUP)

    started = time.monotonic()
    with pytest.raises(RuntimeError, match=message):
        image_contract.validate("img", "standard", contract, None)

    assert time.monotonic() - started < scaled(30)


def test_validate_reaps_docker_save_when_the_parser_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pidfile = tmp_path / "pid"
    save = (
        "import os, sys, time\n"
        f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
        "sys.stdout.write('x' * 4096)\nsys.stdout.flush()\ntime.sleep(60)\n"
    )
    _docker(tmp_path, monkeypatch, save=save)

    with pytest.raises(tarfile.TarError):
        image_contract.validate("img", "standard", _contract(tmp_path, GROUP), None)

    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)


_HELPER_SOURCE = Path(__file__).parents[2] / "src/booley/data/docker/base_package_inventory.py"
_INVENTORY_PATH = "/usr/local/share/booley/base-package-inventory.json"
_HELPER_PATH = "/usr/local/libexec/booley/base_package_inventory.py"


def _valid_inventory() -> bytes:
    return (
        json.dumps(
            {
                "schema": 1,
                "scope": "runtime-base",
                "python": {"version": "3.13.15", "pip_version": "26.2.1"},
                "packages": [{"name": "bash", "version": "5.2", "architecture": "amd64"}],
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode()


@pytest.mark.parametrize("flavor", ["standard", "riscv"])
@pytest.mark.parametrize(
    ("contents", "passes"),
    [(_valid_inventory(), True), (None, False), (b'{"schema": 1}', False), (b"{", False)],
    ids=["valid", "missing", "malformed", "truncated"],
)
def test_package_inventory_probe_changes_contract_status(
    tmp_path: Path, flavor: str, contents: bytes | None, passes: bool
) -> None:
    contract = image_contract.load_contract(CONTRACT, flavor)
    assert {_INVENTORY_PATH, _HELPER_PATH} <= set(contract["required_paths"])
    probe = next(
        probe for probe in contract["probes"] if probe["name"] == "runtime-base package inventory"
    )
    fixture = tmp_path / "base-package-inventory.json"
    if contents is not None:
        fixture.write_bytes(contents)
    command = (
        probe["command"]
        .replace(_INVENTORY_PATH, str(fixture))
        .replace(_HELPER_PATH, str(_HELPER_SOURCE))
        .replace("python -I", f"{sys.executable} -I")
    )

    result = run_bounded_child(["bash", "-euo", "pipefail", "-c", command], check=False)

    assert (result.returncode == 0) is passes, result.stderr


@pytest.mark.parametrize(
    "missing", [None, "launcher", "rg", "transcribe", "cursor", "wasm", "font"]
)
def test_retained_helpers_probe_enforces_assets(tmp_path: Path, missing: str | None) -> None:
    contract = image_contract.load_contract(CONTRACT, "standard")
    probe = next(
        probe
        for probe in contract["probes"]
        if probe["name"] == "T3 Code and Codex retained helpers"
    )
    root = tmp_path / "root"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    t3_stub = bin_dir / "t3"
    t3_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8", newline="\n")
    t3_stub.chmod(0o755)
    assets = {
        "launcher": (
            root / "usr/local/libexec/booley/t3code_codex_launcher.py",
            "#!/bin/sh\nexit 0\n",
            0o755,
        ),
        "rg": (
            root
            / "opt/agent-clis/node_modules/@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl/codex-path/rg",
            "#!/bin/sh\nexit 0\n",
            0o755,
        ),
        "transcribe": (root / "opt/t3code/node_modules/@transcribe-cpp/index.js", "", 0o644),
        "cursor": (root / "opt/t3code/node_modules/@cursor/index.js", "", 0o644),
        "wasm": (root / "opt/t3code/client/assets/demo.wasm", "", 0o644),
        "font": (root / "opt/t3code/client/assets/demo.woff2", "", 0o644),
    }
    for key, (path, text, mode) in assets.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        if key != missing:
            path.write_text(text, encoding="utf-8", newline="\n")
            path.chmod(mode)
    command = (
        probe["command"]
        .replace("/opt/", f"{root}/opt/")
        .replace("/usr/local/libexec/booley/", f"{root}/usr/local/libexec/booley/")
    )
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    result = run_bounded_child(["bash", "-euo", "pipefail", "-c", command], env=env, check=False)
    assert (result.returncode == 0) is (missing is None), result.stderr


_RUNTIME_LOADER_BINARIES = (
    "/usr/bin/openroad",
    "/usr/local/bin/yosys",
    "/usr/local/bin/iverilog",
    "/usr/local/bin/vvp",
    "/usr/local/bin/verilator_bin",
    "/usr/local/bin/nextpnr-ecp5",
    "/usr/local/bin/nextpnr-ice40",
    "/opt/chrome-headless-shell/chrome-headless-shell",
)
_REQUIRED_RUNTIME_PACKAGES = (
    "libdbus-1-3",
    "libfontconfig1",
    "libgbm1",
    "libice6",
    "libpixman-1-0",
    "libsm6",
    "libx11-6",
    "libx11-xcb1",
    "libxcb1",
    "libxcb-cursor0",
    "libxcb-icccm4",
    "libxcb-image0",
    "libxcb-keysyms1",
    "libxcb-randr0",
    "libxcb-render0",
    "libxcb-render-util0",
    "libxcb-shape0",
    "libxcb-shm0",
    "libxcb-sync1",
    "libxcb-util1",
    "libxcb-xfixes0",
    "libxcb-xkb1",
    "libxkbcommon0",
    "libxkbcommon-x11-0",
)


def _prepare_runtime_loader_probe(
    tmp_path: Path, command: str, case: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, PathToolFake, list[str]]:
    root = tmp_path / "root"
    stub_paths: list[str] = []
    for binary in _RUNTIME_LOADER_BINARIES:
        stub = root / binary.lstrip("/")
        stub.parent.mkdir(parents=True, exist_ok=True)
        stub.write_bytes(b"#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
        stub_paths.append(str(stub))
        command = command.replace(binary, str(stub))
    packages: list[str] = list(_REQUIRED_RUNTIME_PACKAGES)
    if case == "unused-package":
        packages.append("libqt5core5t64")
    elif case == "missing-required-package":
        packages.remove("libgbm1")
    fixture = tmp_path / "base-package-inventory.json"
    fixture.write_bytes(
        json.dumps(
            {
                "schema": 1,
                "scope": "runtime-base",
                "python": {"version": "3.14.0", "pip_version": "26.0"},
                "packages": [
                    {"name": name, "version": "1", "architecture": "amd64"} for name in packages
                ],
            }
        ).encode("utf-8")
    )
    ldd = PathToolFake.install(tmp_path / "bin", "ldd", monkeypatch)
    if case == "missing-shared-lib":
        ldd.answer(
            stub_paths[-1],
            stdout=(
                "libgbm.so.1 => not found\nlibc.so.6 => /lib/x86_64-linux-gnu/libc.so.6 (0x0)\n"
            ),
        )
    ldd.answer(stdout="libc.so.6 => /lib/x86_64-linux-gnu/libc.so.6 (0x0)\n")
    command = command.replace(_INVENTORY_PATH, str(fixture)).replace(
        "python3 -I", f"{sys.executable} -I"
    )
    return command, ldd, stub_paths


@pytest.mark.parametrize("flavor", ["standard", "riscv"])
@pytest.mark.parametrize(
    "case", ["clean", "unused-package", "missing-required-package", "missing-shared-lib"]
)
def test_runtime_loader_and_pruned_packages_probe_enforces_ldd_and_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flavor: str, case: str
) -> None:
    contract = image_contract.load_contract(CONTRACT, flavor)
    probe = next(
        (
            p
            for p in contract["probes"]
            if p["name"] == "runtime dynamic loader and pruned packages"
        ),
        None,
    )
    assert probe is not None, "missing runtime dynamic loader and pruned packages probe"

    command, ldd, stub_paths = _prepare_runtime_loader_probe(
        tmp_path, probe["command"], case, monkeypatch
    )
    result = run_bounded_child(["bash", "-euo", "pipefail", "-c", command], check=False)

    expected_error = {
        "unused-package": "unused runtime packages still installed",
        "missing-required-package": "required runtime packages missing",
        "missing-shared-lib": "libgbm.so.1 => not found",
    }.get(case)
    if expected_error is None:
        assert result.returncode == 0, result.stderr
        assert [call.args for call in ldd.calls()] == [[path] for path in stub_paths]
    else:
        assert result.returncode != 0
        assert expected_error in result.stderr


def test_images_install_same_verible_source_under_both_flow_module_names():
    docker = SCRIPT.parents[2] / "src/booley/data/docker"
    text = (docker / "Dockerfile.substrate").read_text(encoding="utf-8")
    assert "COPY src/booley/data/edalize/verible.py /tmp/booley-build/verible.py" in text
    assert 'shutil.copyfile(src, dst / "verible.py")' in text
    assert 'shutil.copyfile(src, dst / "veriblelint.py")' in text


def test_image_sanity_imports_both_verible_flow_modules():
    docker = SCRIPT.parents[2] / "src/booley/data/docker"
    text = (docker / "Dockerfile.wheel").read_text(encoding="utf-8")
    assert "edalize.tools.verible, edalize.tools.veriblelint" in text


def test_riscv_runtime_contract_requires_both_offline_isa_volumes() -> None:
    from booley.audit.eda_environment import RISCV_DOC_FILES

    riscv = image_contract.load_contract(CONTRACT, "riscv")
    docs = {path for path in riscv["required_paths"] if path.startswith("/opt/riscv-docs/")}
    assert docs == {f"/opt/riscv-docs/{name}" for name in RISCV_DOC_FILES}
    for volume in ("unprivileged", "privileged"):
        for extension in ("pdf", "html"):
            assert f"/opt/riscv-docs/riscv-isa-{volume}.{extension}" in docs


_PRUNED_VERIBLE = (
    "verible-patch-tool",
    "verible-verilog-diff",
    "verible-verilog-kythe-extractor",
    "verible-verilog-kythe-kzip-writer",
    "verible-verilog-ls",
    "verible-verilog-obfuscate",
    "verible-verilog-preprocessor",
    "verible-verilog-project",
    "verible-verilog-syntax",
)
_PRUNED_VERILATOR_DBG = ("verilator_bin_dbg", "verilator_coverage_bin_dbg")
_PRUNED_BASE_PATHS = (
    "/root/.npm",
    "/usr/local/include/node",
    *(f"/usr/local/bin/{tool}" for tool in (*_PRUNED_VERIBLE, *_PRUNED_VERILATOR_DBG)),
    *(f"/usr/local/share/verilator/bin/{tool}" for tool in _PRUNED_VERILATOR_DBG),
)


def test_repository_contract_prunes_base_cache_headers_dbg_and_unused_verible() -> None:
    for flavor in ("standard", "riscv"):
        contract = image_contract.load_contract(CONTRACT, flavor)
        assert set(_PRUNED_BASE_PATHS) <= set(contract["absent_paths"]), flavor
        for tool in (*_PRUNED_VERIBLE, *_PRUNED_VERILATOR_DBG):
            assert tool not in contract["required_commands"], (flavor, tool)
            assert f"/usr/local/bin/{tool}" not in contract["stripped_elf"], (flavor, tool)
        for kept in ("verilator_coverage_bin", "verible-verilog-lint", "verible-verilog-format"):
            assert kept in contract["required_commands"], (flavor, kept)
            assert f"/usr/local/bin/{kept}" in contract["stripped_elf"], (flavor, kept)
        probes = {probe["name"]: probe["command"] for probe in contract["probes"]}
        eda = probes["EDA command diagnostics"]
        assert "verilator_coverage --version" in eda
        assert "verible-verilog-format\\nverible-verilog-lint" in eda
        assert "verible-verilog-format --version" in eda
        agent = probes["agent client offline diagnostics"]
        assert "node --version" in agent and "npm --version" in agent


def test_validate_rejects_absent_path_in_intermediate_layer_and_marks_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    unreadable = locked / ".npm"
    exact_file = tmp_path / "verilator_bin_dbg"
    unreadable_rel = str(unreadable).lstrip("/")
    exact_rel = str(exact_file).lstrip("/")
    archive = _archive(
        [
            (
                [
                    (f"{unreadable_rel}/_cacache/entry", "file", ""),
                    (exact_rel, "file", ""),
                    (f"{unreadable_rel}rc", "file", ""),
                ],
                "gzip",
            ),
            (
                [
                    (f"{unreadable_rel}/.wh..wh..opq", "file", ""),
                    (f"{str(locked).lstrip('/')}/.wh..npm", "file", ""),
                ],
                "gzip",
            ),
        ]
    )
    extra = f"absent_paths = {json.dumps([str(unreadable), str(exact_file)])}\n"
    _docker(tmp_path, monkeypatch, save=_save_answer(tmp_path, archive), probe=_RUN_PROBE)
    locked.chmod(0o000)
    try:
        evidence = image_contract.validate("img", "standard", _contract(tmp_path, [], extra), None)
    finally:
        locked.chmod(0o700)

    absent_rows = {row["path"]: row for row in evidence["assertions"]["absent_paths"]}
    assert absent_rows[str(unreadable)] == {
        "path": str(unreadable),
        "absent": None,
        "unreadable": True,
    }
    assert absent_rows[str(exact_file)] == {"path": str(exact_file), "absent": True}
    assert evidence["errors"] == [
        f"forbidden payload is present in exported layer 0: {path}"
        for path in sorted((str(unreadable), str(exact_file)))
    ]


def _setup_spike_probe_env(tmp_path: Path, case: str) -> dict[str, str]:
    rbin, rlib, stubs = tmp_path / "opt/riscv/bin", tmp_path / "opt/riscv/lib", tmp_path / "stubs"
    for d in (rbin, rlib, stubs):
        d.mkdir(parents=True, exist_ok=True)
    ok_dasm = "IFS= read -r l\ntest \"$l\" = 'DASM(00000013)' && echo nop"
    bad_file = 'case "$2" in *spike-dasm) echo "not stripped";; *) echo "stripped";; esac'
    files = {
        rbin / "spike": "exit 1" if case == "broken-spike" else 'test "${1:-}" = --help',
        rbin / "spike-dasm": "echo bad" if case == "broken-spike-dasm" else ok_dasm,
        stubs / "file": bad_file if case == "unstripped-spike-dasm" else 'echo "ELF, stripped"',
        stubs / "ldd": 'echo "libriscv.so => not found"' if case == "unresolved-ldd" else "true",
    }
    for path, body in files.items():
        path.write_bytes(f"#!/bin/sh\n{body}\n".encode())
        path.chmod(0o755)
    leftovers = {"leftover-xspike": rbin / "xspike", "leftover-lib": rlib / "libriscv.so"}
    if case in leftovers:
        leftovers[case].write_bytes(b"stub")
    return {**os.environ, "PATH": os.pathsep.join((str(stubs), str(rbin), os.environ["PATH"]))}


@pytest.mark.parametrize(
    "case",
    (
        "conforming",
        "leftover-xspike",
        "leftover-lib",
        "unstripped-spike-dasm",
        "unresolved-ldd",
        "broken-spike",
        "broken-spike-dasm",
    ),
)
def test_riscv_spike_probe_enforces_pruning_stripping_ldd_and_cli_smoke(
    tmp_path: Path, case: str
) -> None:
    riscv = image_contract.load_contract(CONTRACT, "riscv")
    probe = next(
        (p for p in riscv["probes"] if p["name"] == "Spike payload pruned and binaries verified"),
        None,
    )
    assert probe is not None, "missing Spike payload pruned and binaries verified probe"
    cmd = probe["command"].replace("/opt/riscv", str(tmp_path / "opt/riscv"))
    result = run_bounded_child(
        ["bash", "-euo", "pipefail", "-c", cmd], env=_setup_spike_probe_env(tmp_path, case)
    )
    assert (result.returncode == 0) is (case == "conforming"), result.stderr


def _make_riscv_contract_tree(root: Path, gcc_version: str) -> None:
    bin_dir, target_bin = root / "bin", root / "riscv-none-elf/bin"
    bin_dir.mkdir(parents=True)
    target_bin.mkdir(parents=True)
    for left, right in (("c++", "g++"), ("gcc", f"gcc-{gcc_version}"), ("ld", "ld.bfd")):
        orig = bin_dir / f"riscv-none-elf-{left}"
        orig.write_bytes(left.encode())
        os.link(orig, bin_dir / f"riscv-none-elf-{right}")
    h = ("ar", "as", "ld", "ld.bfd", "nm", "objcopy", "objdump", "ranlib", "readelf", "strip")
    for helper in h:
        orig = bin_dir / f"riscv-none-elf-{helper}"
        if not orig.exists():
            orig.write_bytes(helper.encode())
        os.link(orig, target_bin / helper)
    (bin_dir / "riscv32-unknown-elf-gcc").symlink_to(bin_dir / "riscv-none-elf-gcc")
    for idx in range(32):
        sub = root / "riscv-none-elf/lib" / f"m{idx:02d}"
        sub.mkdir(parents=True)
        (sub / "libc.a").write_bytes(f"c-{idx}".encode())
        os.link(sub / "libc.a", sub / "libg.a")
        (sub / "libc_nano.a").write_bytes(f"n-{idx}".encode())
        if idx < 22:
            os.link(sub / "libc_nano.a", sub / "libg_nano.a")
        else:
            (sub / "libg_nano.a").write_bytes(f"diff-{idx}".encode())
    for rel in (
        "lib/python3.13",
        f"lib/gcc/riscv-none-elf/{gcc_version}/plugin",
        f"libexec/gcc/riscv-none-elf/{gcc_version}",
    ):
        (root / rel).mkdir(parents=True)
    (root / "lib/python3.13/os.pyc").write_bytes(b"pyc")


def _run_probe(command: str, env: dict[str, str] | None = None) -> int:
    return run_bounded_child(
        ["bash", "-euo", "pipefail", "-c", command], env=env, check=False
    ).returncode


def test_riscv_xpack_contract_probes_enforce_pruning_symlinks_and_nano_links(
    tmp_path: Path,
) -> None:
    standard = image_contract.load_contract(CONTRACT, "standard")
    riscv = image_contract.load_contract(CONTRACT, "riscv")
    probes = {probe["name"]: probe["command"] for probe in riscv["probes"]}
    prune_name = "xPack unused components pruned and bin symlinks resolve"
    assert prune_name in probes, f"missing probe: {prune_name}"
    df = (DOCKER_DIR / "Dockerfile.riscv").read_text(encoding="utf-8")
    ver = dockerfile_syntax.argument_default(df, "XPACK_GCC_VERSION").rsplit("-", 1)[0]
    root = tmp_path / "opt-riscv"
    _make_riscv_contract_tree(root, ver)
    dup_cmd = probes["xPack duplicate files share storage"].replace("/opt/riscv", str(root))
    prune_cmd = probes[prune_name].replace("/opt/riscv", str(root))
    assert _run_probe(dup_cmd) == 0 and _run_probe(prune_cmd) == 0
    nano_dup = root / "riscv-none-elf/lib/m00/libg_nano.a"
    nano_dup.unlink()
    nano_dup.write_bytes((root / "riscv-none-elf/lib/m00/libc_nano.a").read_bytes())
    assert _run_probe(dup_cmd) != 0
    bad_entries = (
        root / "bin/riscv-none-elf-lto-dump",
        root / "lib/python3.13/test/x.py",
        root / f"libexec/gcc/riscv-none-elf/{ver}/f951",
        root / f"lib/gcc/riscv-none-elf/{ver}/plugin/include/x.h",
        root / f"libexec/gcc/riscv-none-elf/{ver}/plugin/gengtype",
    )
    for bad in bad_entries:
        created_parent = not bad.parent.exists()
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_bytes(b"bad")
        assert _run_probe(prune_cmd) != 0, bad
        bad.unlink()
        if created_parent:
            bad.parent.rmdir()
    dangling = root / "bin/riscv32-unknown-elf-broken"
    dangling.symlink_to(root / "bin/missing")
    assert _run_probe(prune_cmd) != 0
    dangling.unlink()
    riscv_groups = [g for g in riscv["hard_link_groups"] if g not in standard["hard_link_groups"]]
    assert riscv_groups and all(
        len(g) == 2
        and Path(g[0]).name == "libc_nano.a"
        and Path(g[1]).name == "libg_nano.a"
        and Path(g[0]).parent == Path(g[1]).parent
        for g in riscv_groups
    )


def test_riscv_multilib_probe_exercises_nano_lto_and_gdb_across_triples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    riscv = image_contract.load_contract(CONTRACT, "riscv")
    probe = next(
        p["command"] for p in riscv["probes"] if p["name"] == "RISC-V multilib C and C++ links"
    )
    stub_bin = tmp_path / "bin"
    triples = ("riscv-none-elf", "riscv32-unknown-elf", "riscv64-unknown-elf")
    gdb_tools = ("riscv-none-elf-gdb", "riscv-none-elf-gdb-py3")
    fakes: dict[str, PathToolFake] = {}
    for name in (*(f"{t}-{c}" for t in triples for c in ("gcc", "g++")), *gdb_tools):
        fake = PathToolFake.install(stub_bin, name, monkeypatch)
        if name == "riscv-none-elf-gcc":
            fake.answer("-print-multi-lib", stdout="".join(f"{i}\n" for i in range(1, 33)))
        fake.answer(output=b"" if name not in gdb_tools else None)
        fakes[name] = fake
    assert _run_probe(probe) == 0
    for triple in triples:
        for compiler in ("gcc", "g++"):
            assert any(
                "--specs=nano.specs" in call.args and "-flto" in call.args
                for call in fakes[f"{triple}-{compiler}"].calls()
            ), f"missing nano+lto call for {triple}-{compiler}"
    assert any(
        "-g" in call.args and "--specs=nano.specs" in call.args
        for call in fakes["riscv-none-elf-gcc"].calls()
    )
    assert fakes["riscv-none-elf-gdb"].calls()
    assert fakes["riscv-none-elf-gdb-py3"].calls()
    fakes["riscv-none-elf-gdb-py3"].rules = []
    fakes["riscv-none-elf-gdb-py3"].answer(returncode=1)
    assert _run_probe(probe) != 0
