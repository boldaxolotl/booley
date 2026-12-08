"""Contracts for the RISC-V tooling-stage key (ADR 0070)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from tests.fake_docker_executable import (
    FakeDocker,
    install_fake_docker,
    registry_image,
    registry_replies,
)

_ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(_ROOT / ".github/scripts"))

import riscv_tooling
from riscv_tooling import (
    DEFAULT_CONTRACT,
    DEFAULT_DOCKERFILE,
    ToolingRegistryError,
    ToolingStageError,
    main,
    published_image,
    stage_text,
    tag,
    tooling_checks,
    tooling_key,
    verify_promotion,
)

from booley.runtime.images.docker_base_contract import RemoteImage
from booley.runtime.images.image_provenance import resolve_recipe_fingerprint

_DIGEST = "sha256:" + "a" * 64
_TOOLING = f"""FROM docker.io/library/ubuntu:26.04@{_DIGEST} AS riscv-tooling
# Toolchain pin.
ARG TOOL_VERSION=1.0
RUN echo "${{TOOL_VERSION}}" \\
    # comment inside a continuation stays inside the instruction
    && mkdir -p /opt/riscv
"""
_FINAL = """
# ---------------------------------------------------------------------------
# Final stage.
FROM booley-standard-substrate
USER root
COPY --from=riscv-tooling /opt/riscv /opt/riscv
USER agent
"""


def _dockerfile(tmp_path: Path, contents: str) -> Path:
    path = tmp_path / "Dockerfile.riscv"
    # newline="" keeps LF on Windows; the shipped Dockerfile is eol=lf.
    path.write_text(contents, encoding="utf-8", newline="")
    return path


def test_stage_text_is_exact_stage_bytes_without_trailing_boundary_comments(
    tmp_path: Path,
) -> None:
    path = _dockerfile(tmp_path, "# Header.\n\n" + _TOOLING + _FINAL)

    assert stage_text(path) == _TOOLING.encode("utf-8")


def test_stage_may_be_the_last_stage(tmp_path: Path) -> None:
    path = _dockerfile(tmp_path, _TOOLING)

    assert stage_text(path) == _TOOLING.encode("utf-8")


@pytest.mark.parametrize(
    "edit",
    [
        ("ARG TOOL_VERSION=1.0", "ARG TOOL_VERSION=1.1"),
        ("# Toolchain pin.", "# Toolchain pin, reworded."),
        ("mkdir -p", "mkdir  -p"),
        ("AS riscv-tooling\n", "AS riscv-tooling\n\n"),
        ("a" * 64, "b" * 64),
    ],
    ids=["arg", "comment", "whitespace", "blank-line", "ubuntu-digest"],
)
def test_any_stage_edit_changes_the_key(tmp_path: Path, edit: tuple[str, str]) -> None:
    original = tooling_key(_dockerfile(tmp_path, _TOOLING + _FINAL))
    edited = _TOOLING.replace(*edit, 1)
    assert edited != _TOOLING

    assert tooling_key(_dockerfile(tmp_path, edited + _FINAL)) != original


@pytest.mark.parametrize(
    "contents",
    [
        "# Changed header.\n" + _TOOLING + _FINAL,
        _TOOLING + _FINAL.replace("# Final stage.", "# Final stage, reworded."),
        _TOOLING + _FINAL.replace("USER agent", "USER agent\nWORKDIR /work"),
    ],
    ids=["header-comment", "boundary-comment", "final-stage"],
)
def test_edits_outside_the_stage_keep_the_key(tmp_path: Path, contents: str) -> None:
    original = tooling_key(_dockerfile(tmp_path, _TOOLING + _FINAL))

    assert tooling_key(_dockerfile(tmp_path, contents)) == original


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        (_FINAL, "found 0"),
        (_TOOLING + _TOOLING + _FINAL, "found 2"),
        ("ARG UBUNTU=26.04\n" + _TOOLING + _FINAL, "global ARG"),
        (_TOOLING.replace(f"@{_DIGEST}", ""), "@sha256 digest"),
        (_TOOLING + "COPY patches/ /tmp/\n" + _FINAL, "COPY is not allowed"),
        (_TOOLING + "ADD https://example.invalid/x /tmp/x\n", "ADD is not allowed"),
        (_TOOLING + "RUN --mount=type=bind,target=/src true\n", "RUN --mount"),
        (_TOOLING + "RUN echo \\\n", "unterminated continuation"),
        ("# Only comments.\n", "no FROM"),
    ],
    ids=[
        "missing",
        "duplicate",
        "global-arg",
        "undigested",
        "copy",
        "add",
        "mount",
        "unterminated",
        "empty",
    ],
)
def test_unkeyable_stage_fails_closed(tmp_path: Path, contents: str, message: str) -> None:
    with pytest.raises(ToolingStageError, match=message):
        tooling_key(_dockerfile(tmp_path, contents))


def test_key_binds_schema_and_platform(tmp_path: Path) -> None:
    path = _dockerfile(tmp_path, _TOOLING + _FINAL)

    assert (
        tooling_key(path)
        == hashlib.sha256(
            b"riscv-tooling-v1\0linux/amd64\0" + _TOOLING.encode("utf-8")
        ).hexdigest()
    )


def test_tag_rejects_malformed_keys() -> None:
    assert tag("0" * 64) == "riscv-tooling-" + "0" * 64
    with pytest.raises(ToolingStageError, match="malformed"):
        tag("ABC")


def test_shipped_dockerfile_yields_a_key() -> None:
    text = stage_text(DEFAULT_DOCKERFILE).decode("utf-8")

    assert text.startswith("FROM docker.io/library/ubuntu:26.04@sha256:")
    assert "ARG SPIKE_REF=" in text
    assert "ARG XPACK_GCC_VERSION=" in text
    assert "ARG PSABI_SHA256=" in text
    assert "booley-standard-substrate" not in text
    assert len(tooling_key(DEFAULT_DOCKERFILE)) == 64


def test_default_paths_do_not_depend_on_the_working_directory() -> None:
    script = _ROOT / ".github/scripts/riscv_tooling.py"

    result = subprocess.run(
        [sys.executable, str(script), "key"],
        cwd=_ROOT / "tests",
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert f"key={tooling_key(DEFAULT_DOCKERFILE)}\n" in result.stdout


def test_cli_writes_github_outputs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _dockerfile(tmp_path, _TOOLING + _FINAL)
    output = tmp_path / "github-output"
    output.write_text("existing=1\n", encoding="utf-8")

    assert main(["key", "--dockerfile", str(path), "--github-output", str(output)]) == 0

    key = tooling_key(path)
    fingerprint = resolve_recipe_fingerprint((path,))
    expected = (
        f"key={key}\ntag=riscv-tooling-{key}\n"
        f"image=ghcr.io/boldaxolotl/booley-sandbox-base:riscv-tooling-{key}\n"
        "labels<<RISCV_TOOLING_LABELS\n"
        "io.booley.artifact.role=riscv-tooling\n"
        f"io.booley.riscv-tooling.key={key}\n"
        f"io.booley.build.recipe-fingerprint={fingerprint}\n"
        "RISCV_TOOLING_LABELS\n"
    )
    assert output.read_text(encoding="utf-8") == "existing=1\n" + expected
    assert capsys.readouterr().out == expected


def test_cli_reports_unkeyable_stage(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _dockerfile(tmp_path, _FINAL)
    output = tmp_path / "github-output"

    assert main(["key", "--dockerfile", str(path), "--github-output", str(output)]) == 1

    assert "found 0" in capsys.readouterr().err
    assert not output.exists()


_REFERENCE = "ghcr.io/acme/base:riscv-tooling-" + "0" * 64
_DEFAULT_REPOSITORY = "ghcr.io/boldaxolotl/booley-sandbox-base"
_SERVED = "sha256:" + "a" * 64, "sha256:" + "b" * 64
_VERIFIED = RemoteImage("ghcr.io/acme/base@" + _SERVED[0], _SERVED[1])
_PUBLISHED = RemoteImage(f"{_DEFAULT_REPOSITORY}@{_SERVED[0]}", _SERVED[1])


def _missing(reference: str) -> str:
    return f"ERROR: {reference}: not found"


def _registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcomes: dict[str, dict[str, Any] | str]
) -> FakeDocker:
    """A registry of *outcomes*: per reference, its image's arguments or the lookup's stderr."""
    replies: dict[str, tuple[int, str]] = {}
    for reference, outcome in outcomes.items():
        if isinstance(outcome, str):
            replies[f"imagetools inspect {reference}"] = (1, outcome)
        else:
            replies |= registry_replies(registry_image(reference, **outcome))
    return install_fake_docker(tmp_path / "bin", monkeypatch, replies)


def _labelled(key: str, **labels: str) -> dict[str, Any]:
    return {"labels": riscv_tooling.expected_labels(key) | labels}


@pytest.mark.parametrize(
    ("wrong", "message"),
    [
        ({}, None),
        ({"riscv-tooling.key": "x"}, "key label"),
        ({"artifact.role": "x"}, "role label"),
    ],
    ids=["match", "wrong-key", "wrong-role"],
)
def test_published_image_verifies_role_and_key_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wrong: dict[str, str], message: str | None
) -> None:
    changed = {f"io.booley.{name}": value for name, value in wrong.items()}
    _registry(tmp_path, monkeypatch, {_REFERENCE: _labelled("k", **changed)})

    if message is None:
        assert published_image(_REFERENCE, "k") == _VERIFIED
    else:
        with pytest.raises(ValueError, match=message):
            published_image(_REFERENCE, "k")


@pytest.mark.parametrize(
    "stderr",
    [
        _missing(_REFERENCE),
        "ERROR: 503 Service Unavailable",
        "ERROR: failed to authorize: token endpoint not found",
        "ERROR: failed to solve: docker-container driver not found",
        f"ERROR: {_REFERENCE}@sha256:{'f' * 64}: not found",
        "ERROR: MANIFEST_UNKNOWN: manifest unknown",
        f"WARNING: retrying\nERROR: {_REFERENCE}: not found",
    ],
    ids=[
        "missing",
        "unavailable",
        "auth",
        "driver",
        "other-reference",
        "unqualified",
        "extra-lines",
    ],
)
def test_only_the_exact_missing_tag_report_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stderr: str
) -> None:
    """A misread failure would let the publisher overwrite a tag it could not see."""
    _registry(tmp_path, monkeypatch, {_REFERENCE: stderr})

    if stderr == _missing(_REFERENCE):
        assert published_image(_REFERENCE, "k") is None
    else:
        with pytest.raises(ToolingRegistryError, match="cannot inspect"):
            published_image(_REFERENCE, "k")


def _outcome(outcome: str, reference: str, key: str) -> dict[str, Any] | str:
    """The registry's answer for one named *outcome*; any other text is a lookup's stderr."""
    answers = {"present": _labelled(key), "missing": _missing(reference)}
    answers["mislabelled"] = _labelled(key, **{"io.booley.artifact.role": "other"})
    return answers.get(outcome, outcome)


@pytest.mark.parametrize(
    ("outcome", "expected", "status"),
    [
        (
            "present",
            f"state=present\ndigest_reference={_PUBLISHED.digest_reference}\n"
            f"platform_manifest={_PUBLISHED.platform_manifest}\n",
            0,
        ),
        ("missing", "state=absent\n", 0),
        ("mislabelled", None, 1),
        ("connection reset", None, 1),
    ],
    ids=["present", "absent", "mismatch", "unreachable"],
)
def test_cli_reports_publication_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outcome: str,
    expected: str | None,
    status: int,
) -> None:
    path = _dockerfile(tmp_path, _TOOLING + _FINAL)
    key = tooling_key(path)
    default = f"{_DEFAULT_REPOSITORY}:riscv-tooling-{key}"
    _registry(tmp_path, monkeypatch, {default: _outcome(outcome, default, key)})
    output = tmp_path / "github-output"

    result = main(["published", "--dockerfile", str(path), "--github-output", str(output)])

    assert result == status
    if expected is None:
        assert not output.exists()
        assert "riscv_tooling:" in capsys.readouterr().err
    else:
        assert output.read_text(encoding="utf-8") == f"reference={default}\n" + expected


def test_cli_inspects_an_explicit_candidate_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _dockerfile(tmp_path, _TOOLING + _FINAL)
    _registry(tmp_path, monkeypatch, {_REFERENCE: _labelled(tooling_key(path))})

    assert main(["published", "--dockerfile", str(path), "--reference", _REFERENCE]) == 0


_KEY = "0" * 64
_CANDIDATE = "ghcr.io/boldaxolotl/booley-sandbox-base@sha256:" + "c" * 64
_FINAL_TAG = f"ghcr.io/boldaxolotl/booley-sandbox-base:riscv-tooling-{_KEY}"
_CANDIDATE_IMAGE = _labelled(_KEY) | {"index": "c" * 64}


def test_promotion_accepts_a_reindexed_tag_serving_the_verified_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The annotation changes the index digest but not the image manifest."""
    _registry(tmp_path, monkeypatch, {_FINAL_TAG: _labelled(_KEY), _CANDIDATE: _CANDIDATE_IMAGE})

    assert verify_promotion(_CANDIDATE, _KEY) == _PUBLISHED


@pytest.mark.parametrize(
    ("final", "error", "message"),
    [
        (_labelled(_KEY) | {"image": "9" * 64}, ValueError, "but the verified candidate is"),
        (_missing(_FINAL_TAG), ToolingRegistryError, "missing after promotion"),
        # Another image: equal manifest digests would serve one config.
        (_labelled("other") | {"image": "9" * 64}, ValueError, "label mismatch"),
    ],
    ids=["different-image", "missing", "wrong-labels"],
)
def test_promotion_rejects_a_tag_not_serving_the_verified_image(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    final: dict[str, Any] | str,
    error: type[Exception],
    message: str,
) -> None:
    _registry(tmp_path, monkeypatch, {_FINAL_TAG: final, _CANDIDATE: _CANDIDATE_IMAGE})

    with pytest.raises(error, match=message):
        verify_promotion(_CANDIDATE, _KEY)


def test_cli_promoted_reports_the_final_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _dockerfile(tmp_path, _TOOLING + _FINAL)
    key = tooling_key(path)
    final = f"{_DEFAULT_REPOSITORY}:riscv-tooling-{key}"
    served = {final: _labelled(key), _CANDIDATE: _labelled(key) | {"index": "c" * 64}}
    _registry(tmp_path, monkeypatch, served)

    assert main(["promoted", "--dockerfile", str(path), "--candidate", _CANDIDATE]) == 0
    assert capsys.readouterr().out.startswith(f"reference={final}\nstate=present\n")


def _contract(tmp_path: Path, probes: str) -> Path:
    path = tmp_path / "contract.toml"
    path.write_text(
        '[riscv]\nrequired_paths = ["/opt/riscv-docs/INDEX.md", "/usr/bin/srec_cat"]\n' + probes,
        encoding="utf-8",
    )
    return path


def test_checks_render_tooling_paths_and_every_probe(tmp_path: Path) -> None:
    contract = _contract(
        tmp_path,
        "[[riscv.probe]]\nname = \"first\"\ncommand = '''\necho \"it's\"\n'''\n"
        "[[riscv.probe]]\nname = \"second\"\ncommand = 'true'\n",
    )

    script = tooling_checks(contract)

    assert "test -e /opt/riscv-docs/INDEX.md\n" in script
    assert "srec_cat" not in script
    assert script.count("bash -euo pipefail -c ") == 2
    assert "tooling check failed: first" in script


@pytest.mark.skipif(sys.platform == "win32", reason="renders a POSIX bash script")
@pytest.mark.parametrize(
    ("command", "status"),
    [("true", 0), ("false\ntrue", 1), ('set -- a b\ntest "$#" -eq 2', 0)],
    ids=["passes", "set-e-stops-a-probe", "positional-arguments"],
)
def test_rendered_checks_keep_errexit_inside_each_probe(
    tmp_path: Path, command: str, status: int
) -> None:
    """A probe that fails midway must fail the script, not fall through."""
    toml_command = command.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    contract = tmp_path / "contract.toml"
    contract.write_text(
        f'[riscv]\n[[riscv.probe]]\nname = "probe"\ncommand = "{toml_command}"\n', encoding="utf-8"
    )

    result = subprocess.run(
        ["bash"], input=tooling_checks(contract), capture_output=True, text=True, check=False
    )

    assert result.returncode == status, result.stderr


def test_shipped_contract_renders_tooling_checks() -> None:
    script = tooling_checks(DEFAULT_CONTRACT)

    assert "tooling check failed: RISC-V tooling shared libraries resolve" in script
    assert "find /opt/riscv -type f" in script
    assert "test -e /opt/riscv/bin/spike" in script
    assert "test -e /opt/riscv/bin/spike-dasm" in script
    assert "tooling check failed: Spike payload pruned and binaries verified" in script
    assert "test -e /opt/riscv/lib/libriscv.so" not in script


def _resolve_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, *extra: str
) -> tuple[int, str, Path, FakeDocker]:
    """Run ``resolve`` against a fake registry; return status, outputs, record, docker."""
    path = _dockerfile(tmp_path, _TOOLING + _FINAL)
    key = tooling_key(path)
    final = f"{_DEFAULT_REPOSITORY}:riscv-tooling-{key}"
    docker = _registry(tmp_path, monkeypatch, {final: _outcome(outcome, final, key)})
    output = tmp_path / "github-output"
    record = tmp_path / "evidence" / "tooling-source.json"
    arguments = ["resolve", "--dockerfile", str(path), "--record", str(record)]
    status = main([*arguments, "--github-output", str(output), *extra])
    outputs = output.read_text(encoding="utf-8") if output.exists() else ""
    return status, outputs, record, docker


def test_resolve_uses_the_label_verified_digest_on_a_hit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    status, outputs, record, _docker = _resolve_cli(tmp_path, monkeypatch, "present")
    key = tooling_key(tmp_path / "Dockerfile.riscv")

    assert status == 0
    assert "source=registry\nreason=published\n" in outputs
    # Only the immutable digest reaches BuildKit, never the mutable tag.
    assert f"context=docker-image://{_PUBLISHED.digest_reference}\n" in outputs
    assert json.loads(record.read_text(encoding="utf-8")) == {
        "schema_version": 1,
        "key": key,
        "reference": riscv_tooling.final_image(key),
        "source": "registry",
        "reason": "published",
        "digest_reference": _PUBLISHED.digest_reference,
        "platform_manifest": _PUBLISHED.platform_manifest,
    }


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [("missing", "absent"), ("ERROR: 503 Service Unavailable", "registry-error")],
    ids=["absent", "unreachable"],
)
def test_resolve_builds_locally_when_the_registry_cannot_supply_the_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outcome: str,
    reason: str,
) -> None:
    """Availability over speed: a registry problem never fails the pull request."""
    status, outputs, record, _docker = _resolve_cli(tmp_path, monkeypatch, outcome)

    assert status == 0
    assert f"source=local\nreason={reason}\n" in outputs
    assert "context=" not in outputs
    stored = json.loads(record.read_text(encoding="utf-8"))
    assert (stored["source"], stored["reason"]) == ("local", reason)
    assert "digest_reference" not in stored
    if reason == "registry-error":
        assert "503 Service Unavailable" in stored["detail"]
        assert "::warning::" in capsys.readouterr().out


def test_resolve_fails_on_a_tag_with_the_wrong_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A retagged image is an integrity failure, not a cache miss."""
    status, outputs, record, _docker = _resolve_cli(tmp_path, monkeypatch, "mislabelled")

    assert status == 1
    assert outputs == ""
    assert not record.exists()
    assert "label mismatch" in capsys.readouterr().err


@pytest.mark.parametrize("reason", ["cold", "registry-timeout"])
def test_resolve_force_local_skips_the_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    status, outputs, record, docker = _resolve_cli(
        tmp_path, monkeypatch, "present", "--force-local", reason
    )

    assert status == 0
    assert docker.calls == []
    assert f"source=local\nreason={reason}\n" in outputs
    assert json.loads(record.read_text(encoding="utf-8"))["key"] == tooling_key(
        tmp_path / "Dockerfile.riscv"
    )


def test_resolve_rejects_unknown_force_local_reasons(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        main(["resolve", "--record", str(tmp_path / "r.json"), "--force-local", "warm"])


def test_fallback_records_the_rejected_registry_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _status, _outputs, record, _docker = _resolve_cli(tmp_path, monkeypatch, "present")

    assert main(["fallback", "--record", str(record), "--detail", "ldd: not found"]) == 0

    stored = json.loads(record.read_text(encoding="utf-8"))
    assert stored["source"] == "local-compat-fallback"
    assert stored["reason"] == "compat-check-failed"
    assert stored["detail"] == "ldd: not found"
    assert stored["rejected_digest_reference"] == _PUBLISHED.digest_reference
    assert "digest_reference" not in stored
    assert "platform_manifest" not in stored


@pytest.mark.parametrize(
    "contents",
    [None, "not json", '{"schema_version": 1, "source": "local", "reason": "absent"}'],
    ids=["missing", "malformed", "not-a-registry-hit"],
)
def test_fallback_requires_a_registry_hit_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], contents: str | None
) -> None:
    record = tmp_path / "tooling-source.json"
    if contents is not None:
        record.write_text(contents, encoding="utf-8")

    assert main(["fallback", "--record", str(record), "--detail", "x"]) == 1
    assert "riscv_tooling:" in capsys.readouterr().err
