"""Supply-chain properties of the workflows that publish Sandbox Images.

Each test states one property over every pushing build or promotion step, never
a step name, job layout or text. Dockerfile properties live in
``tests/docker/test_sandbox_dockerfile.py``.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.ci.test_release_workflow import _conjuncts
from tests.fake_docker_executable import install_fake_docker, registry_image, registry_replies
from tests.subprocess_budget import run_bounded_child

from booley.dev_support import dockerfile_syntax
from booley.runtime.images import docker_base_contract

_ROOT = Path(__file__).parents[2]
_WORKFLOWS = _ROOT / ".github/workflows"
# The only workflows that push an image or run `imagetools create`.
_PUBLISH_WORKFLOWS = ("docker-publish.yml", "docker-base-publish.yml", "riscv-tooling-publish.yml")
# The command that checks the built image before its tag is promoted.
# Each entry is (verifier command, text showing the verdict is executed, not only generated).
_VERIFIERS = {
    "docker-base-publish.yml": ("docker_base_contract.py", "docker_base_contract.py"),
    "riscv-tooling-publish.yml": ("riscv_tooling.py checks", 'bash < "${checks}"'),
}
_OUTPUT = r"\$\{\{ (?:steps|needs)\.([\w-]+)\.outputs\.([\w-]+) \}\}"


def _workflow(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load((_WORKFLOWS / name).read_text(encoding="utf-8"))
    return loaded


def _steps(workflow: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    for job, body in workflow["jobs"].items():
        for step in body.get("steps") or []:
            yield job, step


def _pushes_image(step: dict[str, Any]) -> bool:
    inputs = step.get("with") or {}
    if not str(step.get("uses", "")).startswith("docker/build-push-action@"):
        return False
    pushes = str(inputs.get("push", "false")).lower() != "false"
    return pushes or "push=true" in str(inputs.get("outputs", ""))


def _promotes(step: dict[str, Any]) -> bool:
    return "imagetools create" in str(step.get("run", ""))


def _pushing_builds() -> Iterator[tuple[str, dict[str, Any], str, dict[str, Any]]]:
    """Yield (workflow name, workflow, job, step) for every build that pushes an image."""
    for name in _PUBLISH_WORKFLOWS:
        workflow = _workflow(name)
        for job, step in _steps(workflow):
            if _pushes_image(step):
                yield name, workflow, job, step


def _lines(value: object) -> list[str]:
    return [line.strip() for line in str(value or "").splitlines() if line.strip()]


def _step_by_id(workflow: dict[str, Any], job: str, step_id: str) -> dict[str, Any]:
    steps = workflow["jobs"][job].get("steps") or []
    return next((step for step in steps if step.get("id") == step_id), {})


def _named_step(workflow_name: str, job: str, name: str) -> dict[str, Any]:
    steps = _workflow(workflow_name)["jobs"][job]["steps"]
    return next(step for step in steps if step.get("name") == name)


def _is_resolver_image(workflow: dict[str, Any], job: str, value: object) -> bool:
    """True when ``value`` is the ``image`` output of a digest-resolving step."""
    match = re.fullmatch(r"\$\{\{ steps\.([\w-]+)\.outputs\.image \}\}", str(value))
    if match is None:
        return False
    run = str(_step_by_id(workflow, job, match[1]).get("run", ""))
    return "docker_base_contract.py" in run and "--resolve-image" in run


def _traces_to_resolver(workflow: dict[str, Any], reference: str) -> bool:
    """Follow ``needs.<job>.outputs.<name>`` to a step whose images the resolver returned."""
    needed = re.fullmatch(r"\$\{\{ needs\.([\w-]+)\.outputs\.([\w-]+) \}\}", reference)
    if needed is None:
        return False
    job, output = needed.groups()
    produced = re.fullmatch(_OUTPUT, str(workflow["jobs"][job].get("outputs", {}).get(output)))
    if produced is None:
        return False
    env = _step_by_id(workflow, job, produced[1]).get("env") or {}
    images = [value for key, value in env.items() if key.endswith("_IMAGE")]
    return bool(images) and all(_is_resolver_image(workflow, job, value) for value in images)


def test_release_build_parents_are_pinned_by_digest() -> None:
    """A published build takes each parent image by digest, never by a movable tag."""
    seen = 0
    for name, workflow, _job, step in _pushing_builds():
        contexts = _lines(step["with"].get("build-contexts"))
        recipe = (_ROOT / step["with"]["file"]).read_text(encoding="utf-8")
        refs = dockerfile_syntax.from_references(recipe)
        target = step["with"].get("target")
        stop = next((ref.stage for ref in refs if ref.alias == target), len(refs))
        parents = {ref.image for ref in refs if ref.stage <= stop and "@sha256:" not in ref.image}
        parents -= {ref.alias for ref in refs}
        for parent in parents:
            assert any(line.startswith(f"{parent}=") for line in contexts), f"{name}: {parent}"
        for line in contexts:
            seen += 1
            reference = line.partition("=docker-image://")[2]
            pinned = re.search(r"@\$\{\{ [\w.-]+digest \}\}$", reference)
            assert pinned or _traces_to_resolver(workflow, reference), f"{name}: {line}"
    assert seen


def test_published_builds_push_no_shared_tag() -> None:
    """Shared tags move only through promotion, never from a build."""
    for name, _wf, _job, step in _pushing_builds():
        for tag in _lines(step["with"].get("tags")):
            assert not re.search(r":(?:(?:latest|main)(?![\w.-])|contract-)", tag), (
                f"{name}: {tag}"
            )


@pytest.mark.skipif(sys.platform == "win32", reason="workflow steps run under Linux bash")
def test_computed_candidate_tags_are_run_scoped(tmp_path: Path) -> None:
    """A tag computed by an earlier step names this run, so it cannot be a shared tag."""
    shim = tmp_path / "bin"
    shim.mkdir()
    (shim / "python").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', newline="\n")
    (shim / "python").chmod(0o755)
    fake = {"GITHUB_SHA": "sha-111", "GITHUB_RUN_ID": "run-222", "GITHUB_RUN_ATTEMPT": "try-3"}
    ran = 0
    for name, workflow, job, step in _pushing_builds():
        for line in _lines(step["with"].get("tags")):
            computed = re.search(r":\$\{\{ steps\.([\w-]+)\.outputs\.([\w-]+) \}\}$", line)
            if computed is None:
                continue
            script = tmp_path / f"producer-{ran}.sh"
            script.write_text(
                str(_step_by_id(workflow, job, computed[1])["run"]), encoding="utf-8", newline="\n"
            )
            output = tmp_path / f"output-{ran}"
            env = {
                **os.environ,
                **fake,
                "PATH": f"{shim}{os.pathsep}{os.environ['PATH']}",
                "GITHUB_OUTPUT": str(output),
            }
            result = run_bounded_child(
                ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
                cwd=_ROOT,
                env=env,
                check=False,
            )
            assert result.returncode == 0, result.stdout + result.stderr
            values = dict(
                entry.partition("=")[::2]
                for entry in output.read_text(encoding="utf-8").splitlines()
            )
            for token in fake.values():
                assert token in values[computed[2]], f"{name}: {line} lacks {token}"
            ran += 1
    assert ran


def _digest_flow(steps: list[dict[str, Any]], build: int, end: int) -> tuple[list[int], list[str]]:
    """Return the steps between ``build`` and ``end`` that consume the build's digest.

    A step consumes it directly or through the output of an earlier consumer.
    The second value lists every reference that counts as the digest by ``end``.
    """
    references = [f"steps.{steps[build].get('id')}.outputs.digest"]
    consumers: list[int] = []
    for index in range(build + 1, end):
        if any(reference in json.dumps(steps[index]) for reference in references):
            consumers.append(index)
            if steps[index].get("id"):
                references.append(f"steps.{steps[index]['id']}.outputs.")
    return consumers, references


def test_promotion_follows_verification_of_the_built_digest() -> None:
    """A job that builds and then promotes verifies the built digest in between."""
    checked = 0
    for name, (verifier, executed) in _VERIFIERS.items():
        workflow = _workflow(name)
        for job, body in workflow["jobs"].items():
            steps: list[dict[str, Any]] = body.get("steps") or []
            builds = [i for i, step in enumerate(steps) if _pushes_image(step)]
            promotions = [i for i, step in enumerate(steps) if _promotes(step)]
            if not builds or not promotions:
                continue
            checked += 1
            promotion = steps[promotions[0]]
            consumers, references = _digest_flow(steps, builds[0], promotions[0])
            verified = [
                index
                for index in consumers
                if verifier in str(steps[index].get("run", ""))
                and executed in str(steps[index].get("run", ""))
                and steps[index].get("if") == promotion.get("if")
            ]
            where = f"{name}:{job}"
            assert verified, f"{where}: no {verifier} step on the built digest before promotion"
            assert any(reference in json.dumps(promotion) for reference in references), where
    assert checked == len(_VERIFIERS)


def _needed(workflow: dict[str, Any], job: str) -> set[str]:
    """Return every job that ``job`` transitively needs."""
    found: set[str] = set()
    pending = [job]
    while pending:
        needs = workflow["jobs"][pending.pop()].get("needs") or []
        for needed in [needs] if isinstance(needs, str) else needs:
            if needed not in found:
                found.add(needed)
                pending.append(needed)
    return found


def test_release_promotion_needs_every_other_job() -> None:
    """A job that promotes without building waits for every other job and uses digests."""
    promoting = 0
    for name in _PUBLISH_WORKFLOWS:
        workflow = _workflow(name)
        for job, body in workflow["jobs"].items():
            steps: list[dict[str, Any]] = body.get("steps") or []
            if any(_pushes_image(step) for step in steps):
                continue
            for step in filter(_promotes, steps):
                promoting += 1
                assert set(workflow["jobs"]) - {job} <= _needed(workflow, job), f"{name}:{job}"
                env = step.get("env") or {}
                for source in str(step["run"]).split("imagetools create")[1:]:
                    names = re.findall(r"@\$\{(\w+)\}", source)
                    assert names, f"{name}:{job} promotes a source that is not a digest"
                    assert all("digest" in str(env.get(item, "")) for item in names)
    assert promoting


def test_published_builds_carry_an_sbom() -> None:
    for name, _wf, job, step in _pushing_builds():
        assert step["with"].get("sbom") is True, f"{name}:{job}"


def _pull_request_workflows() -> Iterator[tuple[str, dict[str, Any]]]:
    for path in sorted(_WORKFLOWS.glob("*.yml")):
        workflow = _workflow(path.name)
        triggers = workflow.get("on", workflow.get(True)) or {}
        if {"pull_request", "pull_request_target"} & set(triggers):
            yield path.name, workflow


def test_pull_request_workflows_hold_no_package_write_token() -> None:
    """Code from a pull request never holds a token that can write a registry package."""
    seen = 0
    for name, workflow in _pull_request_workflows():
        seen += 1
        grants = [workflow.get("permissions")]
        grants += [job.get("permissions") for job in workflow["jobs"].values()]
        # A missing block would leave the token at the repository default.
        assert isinstance(grants[0], dict) or all(grants[1:]), f"{name}: permissions not explicit"
        for grant in grants:
            assert grant != "write-all", name
            assert not (isinstance(grant, dict) and grant.get("packages") == "write"), name
        for _job, step in _steps(workflow):
            assert not _pushes_image(step) and not _promotes(step), name
    assert seen
    for path in sorted(_WORKFLOWS.glob("*.yml")):
        if path.name not in _PUBLISH_WORKFLOWS:
            for _job, step in _steps(_workflow(path.name)):
                assert not _pushes_image(step) and not _promotes(step), path.name


def test_shared_docker_cache_is_written_only_from_main() -> None:
    """Pull-request runs and dispatched release runs never write a shared cache scope."""
    writers = 0
    for name, workflow in _pull_request_workflows():
        for _job, step in _steps(workflow):
            if "cache-to" in (step.get("with") or {}):
                writers += 1
                expression = str(step["with"]["cache-to"])
                condition = "github.event_name == 'push' && github.ref == 'refs/heads/main'"
                assert condition in expression, name
                # The expression yields nothing on any other run.
                assert re.search(r"\|\| ''\s*\}\}$", expression), name
    assert writers
    for _job, step in _steps(_workflow("docker-publish.yml")):
        assert "cache-to" not in (step.get("with") or {})


# Fake Docker: an image's inventory is its own name; other extraction forms fail.
_FAKE_DOCKER = """#!/bin/sh
case "$*" in
  "pull "*) ;;
  "run --rm --network none --entrypoint cat $7 /usr/local/share/booley/base-package-inventory.json")
    echo "$7" ;;
  *) echo "unexpected: docker $*" >&2; exit 64 ;;
esac
"""


@pytest.mark.skipif(sys.platform == "win32", reason="CI inventory steps run under Linux bash")
@pytest.mark.parametrize(
    ("step", "env"),
    [
        pytest.param(
            ("test.yml", "bwave-smoke", "Export standard package inventory"),
            {"BUILD_STABLE_BASE": "true"},
            id="local-base-standard",
        ),
        pytest.param(None, {}, id="test-standard-riscv"),
        pytest.param(
            (
                "docker-publish.yml",
                "standard-image-contract",
                "Export standard and runtime-base package inventories",
            ),
            {"RUNTIME_BASE": "base", "IMAGE": "standard"},
            id="release-base-standard",
        ),
        pytest.param(
            ("docker-publish.yml", "riscv-image-contract", "Validate exact RISC-V candidate"),
            {"BASE_IMAGE": "standard", "RISCV_IMAGE": "riscv"},
            id="release-standard-riscv",
        ),
    ],
)
def test_parent_inventory_mismatch_fails_the_step(
    tmp_path: Path, step: tuple[str, str, str] | None, env: dict[str, str]
) -> None:
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir()
    docker.write_text(_FAKE_DOCKER, newline="\n")
    docker.chmod(0o755)
    parent = tmp_path / "docker-build-evidence" / "base-package-inventory.json"
    parent.parent.mkdir()
    parent.write_text("parent\n", newline="\n")
    if step is None:
        script = _ROOT / ".github/scripts/verify_riscv_image_contract.sh"
        argv = [str(script), str(tmp_path), "riscv", "substrate", str(parent)]
    else:
        value = _named_step(*step)
        script = tmp_path / "step.sh"
        script.write_text(value["run"], encoding="utf-8", newline="\n")
        # GitHub's bash shell adds pipefail; a step without `shell:` runs `bash -e`.
        shell = ["--noprofile", "--norc", "-eo", "pipefail"] if value.get("shell") else ["-e"]
        argv = ["bash", *shell, str(script)]
    path = f"{docker.parent}{os.pathsep}{os.environ['PATH']}"
    result = run_bounded_child(
        argv,
        cwd=_ROOT,
        env={**os.environ, "PATH": path, "RUNNER_TEMP": str(tmp_path), **env},
        check=False,
    )

    assert result.returncode != 0
    assert " differ: " in result.stdout, result.stdout + result.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="workflow steps run under Linux bash")
@pytest.mark.parametrize(
    ("env", "expected"),
    [
        pytest.param(
            {"PUBLISHED_IMAGE": "ghcr.io/acme/base@sha256:aaa", "CANDIDATE_IMAGE": ""},
            ("image=ghcr.io/acme/base@sha256:aaa", "source=published", "candidate-tag="),
            id="published",
        ),
        pytest.param(
            {
                "PUBLISHED_IMAGE": "",
                "CANDIDATE_IMAGE": "ghcr.io/acme/base@sha256:bbb",
                "CANDIDATE_TAG": "candidate-abc-1-1",
            },
            (
                "image=ghcr.io/acme/base@sha256:bbb",
                "source=candidate",
                "candidate-tag=candidate-abc-1-1",
            ),
            id="candidate",
        ),
    ],
)
def test_selected_base_report(
    tmp_path: Path, env: dict[str, str], expected: tuple[str, ...]
) -> None:
    """The report step names the base it selected, with its digest, in its outputs."""
    step = _step_by_id(_workflow("docker-publish.yml"), "runtime-base", "selected")
    script = tmp_path / "step.sh"
    script.write_text(step["run"], encoding="utf-8", newline="\n")
    output = tmp_path / "output"
    result = run_bounded_child(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
        cwd=tmp_path,
        env={
            **os.environ,
            "CANDIDATE_TAG": "",
            **env,
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        },
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert output.read_text(encoding="utf-8").splitlines() == list(expected)


_FAKE_RESOLVER = """#!/bin/sh
if [ "$FAKE_RESOLVER" = match ]; then
  echo "image=ghcr.io/acme/base@sha256:aaa" >> "$GITHUB_OUTPUT"
  exit 0
fi
echo "error: $FAKE_RESOLVER" >&2
exit 2
"""
_SELECTION_CALLERS = (
    ("test.yml", "bwave-smoke", "Select compatible stable runtime base"),
    ("test.yml", "riscv-image", "Select compatible stable runtime base"),
    ("picorv32-demo.yml", "base-plan", "Select compatible stable runtime base"),
    ("picorv32-demo.yml", "demo-contract", "Select compatible stable runtime base"),
)


_PUBLISHED = "ghcr.io/acme/base:main"


def _run_selection(
    tmp_path: Path, step: dict[str, Any], resolver: str, env: dict[str, str]
) -> tuple[int, list[str], str]:
    """Run a workflow step's shell text with a fake resolver; return status, outputs, logs."""
    fake = tmp_path / "bin" / "python"
    fake.parent.mkdir(parents=True)
    fake.write_bytes(_FAKE_RESOLVER.encode())
    fake.chmod(0o755)
    script = tmp_path / "step.sh"
    script.write_text(step["run"], encoding="utf-8", newline="\n")
    output = tmp_path / "output"
    output.touch()
    result = run_bounded_child(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
        cwd=_ROOT,
        env={
            **os.environ,
            "PATH": f"{fake.parent}{os.pathsep}{os.environ['PATH']}",
            "FAKE_RESOLVER": resolver,
            **env,
            "GITHUB_OUTPUT": str(output),
        },
        check=False,
    )
    lines = output.read_text(encoding="utf-8").splitlines()
    return result.returncode, lines, result.stdout + result.stderr


def _release_step() -> tuple[dict[str, Any], dict[str, str]]:
    """Release publication's resolver step: it must never fall back to a local build."""
    workflow = _workflow("docker-publish.yml")
    decide = _step_by_id(workflow, "runtime-base", "decide")
    assert decide["if"] == "github.event_name == 'workflow_dispatch'"
    return _step_by_id(workflow, "runtime-base", "published"), {"BASE_REF": _PUBLISHED}


@pytest.mark.skipif(sys.platform == "win32", reason="workflow steps run under Linux bash")
def test_stable_base_selection(tmp_path: Path) -> None:
    """A CI image job reuses a matching published base and builds one locally otherwise.

    Release publication keeps refusing a published base without this contract.
    """
    notice = f"::notice title=Stable runtime base built locally::{_PUBLISHED}"
    cases = 0
    for workflow, job, name in _SELECTION_CALLERS:
        step = _named_step(workflow, job, name)
        for flag in (None, "false"):
            env = {"PUBLISHED_BASE": _PUBLISHED, **({"BUILD_STABLE_BASE": flag} if flag else {})}
            for resolver in ("match", "label mismatch", "registry error"):
                cases += 1
                where = f"{workflow} {job} {flag} {resolver}"
                status, lines, log = _run_selection(tmp_path / str(cases), step, resolver, env)
                assert status == 0, f"{where}: {log}"
                if resolver == "match":
                    assert lines == ["image=ghcr.io/acme/base@sha256:aaa", "build=false"], where
                    assert "::notice" not in log, where
                else:
                    assert lines == ["build=true", "image=booley-runtime-base:ci"], where
                    assert notice in log and f"error: {resolver}" in log, where
    release, env = _release_step()
    status, lines, log = _run_selection(tmp_path / "release", release, "label mismatch", env)
    assert status != 0, log
    assert lines == []


def test_release_tag_never_substitutes_a_candidate_base() -> None:
    """Only a dispatch may fall back to a candidate base after a failed second lookup (#4420)."""
    workflow = yaml.safe_load((_WORKFLOWS / "docker-publish.yml").read_text(encoding="utf-8"))
    steps = {s["id"]: s for s in workflow["jobs"]["runtime-base"]["steps"] if "id" in s}

    assert steps["decide"]["if"] == "github.event_name == 'workflow_dispatch'"
    assert steps["published"]["continue-on-error"] == (
        "${{ github.event_name == 'workflow_dispatch' }}"
    )
    for name in ("candidate-metadata", "candidate-build", "candidate-verify"):
        assert "steps.published.outcome == 'failure'" in steps[name]["if"]


def _run_step(
    tmp_path: Path, docker: Any, step: dict[str, Any], env: dict[str, str], name: str
) -> tuple[int, list[str], list[str]]:
    docker.forget_calls()
    script, out = tmp_path / f"{name}.sh", tmp_path / f"{name}.out"
    script.write_text(str(step["run"]), encoding="utf-8", newline="\n")
    out.touch()
    res = run_bounded_child(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
        cwd=_ROOT,
        env={**os.environ, **env, "GITHUB_OUTPUT": str(out)},
        check=False,
    )
    refs = [c[3] for c in docker.calls if c[:3] == ["buildx", "imagetools", "inspect"]]
    return res.returncode, out.read_text(encoding="utf-8").splitlines(), refs


@pytest.mark.skipif(sys.platform == "win32", reason="workflow steps run under Linux bash")
def test_stable_base_promotion_tags_main_and_contract_from_verified_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wf = _workflow("docker-base-publish.yml")
    for name, body in wf["jobs"].items():
        assert "github.ref == 'refs/heads/main'" in _conjuncts(body), name
    promo = next(s for body in wf["jobs"].values() for s in body["steps"] if _promotes(s))
    env_spec = promo.get("env") or {}
    dig, chash = f"sha256:{'a' * 64}", "c" * 64
    vals = {
        "env.REGISTRY": wf["env"]["REGISTRY"],
        "env.IMAGE_NAME": wf["env"]["IMAGE_NAME"],
        "steps.build.outputs.digest": dig,
        "steps.base.outputs.contract": chash,
    }
    step_env = {
        k: re.sub(r"\$\{\{\s*([\w.-]+)\s*\}\}", lambda m: vals[m[1]], str(v))
        for k, v in env_spec.items()
    }
    docker = install_fake_docker(tmp_path / "bin", monkeypatch, {"imagetools create": (0, "")})
    assert _run_step(tmp_path, docker, promo, step_env, "promote")[0] == 0
    repo = f"{wf['env']['REGISTRY']}/{wf['env']['IMAGE_NAME']}"
    head = ["buildx", "imagetools", "create", "--tag", f"{repo}:main"]
    assert docker.calls == [[*head, "--tag", f"{repo}:contract-{chash}", f"{repo}@{dig}"]]


@pytest.mark.skipif(sys.platform == "win32", reason="workflow steps run under Linux bash")
@pytest.mark.parametrize("case", ["contract-hit", "fallback-main", "contract-mismatch"])
def test_consumers_probe_contract_tag_before_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    repo, lbl = "ghcr.io/boldaxolotl/booley-sandbox-base", "io.booley.runtime-base.contract"
    m_ref, chash = f"{repo}:main", docker_base_contract.contract(_ROOT)
    c_ref, c_dig, m_dig = f"{repo}:contract-{chash}", f"sha256:{'1' * 64}", f"sha256:{'3' * 64}"
    d_ref, m_lbl = f"{repo}@{c_dig}", "older" if case == "contract-hit" else chash
    replies = registry_replies(registry_image(m_ref, {lbl: m_lbl}, index="3" * 64, image="4" * 64))
    replies |= registry_replies(
        registry_image(d_ref, {lbl: chash}, index="1" * 64, image="2" * 64)
    )
    if case == "fallback-main":
        replies[f"imagetools inspect {c_ref}"] = (1, f"ERROR: {c_ref}: not found")
    else:
        c_lbl = chash if case == "contract-hit" else "wrong"
        replies |= registry_replies(
            registry_image(c_ref, {lbl: c_lbl}, index="1" * 64, image="2" * 64)
        )
    docker = install_fake_docker(tmp_path / "bin", monkeypatch, replies)
    py = tmp_path / "bin" / "python"
    py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', newline="\n")
    py.chmod(0o755)
    want, fb, bad = (
        c_dig if case == "contract-hit" else m_dig,
        case == "fallback-main",
        case == "contract-mismatch",
    )
    for wf, job, name in _SELECTION_CALLERS[:3]:
        step = _named_step(wf, job, name)
        rc, lines, refs = _run_step(tmp_path, docker, step, {"PUBLISHED_BASE": m_ref}, job)
        assert rc == 0 and refs[0] == c_ref and (m_ref in refs) is fb
        ok = f"image={repo}@{want}" in lines and "build=false" in lines
        assert lines == ["build=true", "image=booley-runtime-base:ci"] if bad else ok
    if case == "contract-hit":
        demo = _named_step(*_SELECTION_CALLERS[3])
        rc, lines, refs = _run_step(tmp_path, docker, demo, {"PUBLISHED_BASE": d_ref}, "demo")
        assert rc == 0 and refs[0] == d_ref and c_ref not in refs and f"image={d_ref}" in lines
    for wf, job in (
        ("docker-base-publish.yml", "stable-base-contract"),
        ("docker-publish.yml", "runtime-base"),
    ):
        dec = _step_by_id(_workflow(wf), job, "decide")
        rc, lines, refs = _run_step(tmp_path, docker, dec, {"BASE_REF": m_ref}, f"{job}-d")
        assert rc == 0 and refs[0] == c_ref and f"publish={'true' if bad else 'false'}" in lines
    pub = _step_by_id(_workflow("docker-publish.yml"), "runtime-base", "published")
    rc, lines, refs = _run_step(tmp_path, docker, pub, {"BASE_REF": m_ref}, "rel-p")
    assert refs[0] == c_ref and (m_ref in refs) is fb
    fail = rc != 0 and not any(x.startswith("image=") for x in lines)
    assert fail if bad else (rc == 0 and f"image={repo}@{want}" in lines)


def _kv_lines(value: object) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for line in _lines(value):
        if "=" in line:
            k, v = line.split("=", 1)
            pairs[k] = v
    return pairs


def _assert_schema_v1_with(
    step_with: dict[str, Any], *, has_parent: bool, is_wheel: bool = False
) -> None:
    args = _kv_lines(step_with.get("build-args"))
    labels = _kv_lines(step_with.get("labels"))
    assert args.get("BOOLEY_IMAGE_SCHEMA") == "1" and args.get("BOOLEY_IMAGE_INPUT_HASH")
    assert ("BOOLEY_IMAGE_PARENT_ID" in args) is has_parent
    assert labels.get("io.booley.provenance.schema") == "3"
    assert labels.get("io.booley.image.schema") == "1"
    assert labels.get("io.booley.image.input-hash") == args["BOOLEY_IMAGE_INPUT_HASH"]
    assert ("io.booley.image.parent-id" in labels) is has_parent
    if has_parent:
        assert labels["io.booley.image.parent-id"] == args["BOOLEY_IMAGE_PARENT_ID"]
    if is_wheel:
        assert args.get("BOOLEY_WHEEL_SOURCE_FINGERPRINT")


def test_publish_and_candidate_builds_emit_schema_v1_contract() -> None:
    """Publish and candidate workflows emit schema-1 build args/labels and verify them."""
    base_wf = _workflow("docker-base-publish.yml")
    _assert_schema_v1_with(
        _step_by_id(base_wf, "build-publish-smoke", "build")["with"], has_parent=False
    )
    verify_run = str(
        _named_step(
            "docker-base-publish.yml",
            "build-publish-smoke",
            "Verify exact published base compatibility and tools",
        )["run"]
    )
    assert "decode_docker_image_contract" in verify_run

    pub_wf = _workflow("docker-publish.yml")
    _assert_schema_v1_with(
        _step_by_id(pub_wf, "runtime-base", "candidate-build")["with"], has_parent=False
    )
    for job in ("build-and-push", "build-and-push-riscv"):
        _assert_schema_v1_with(_step_by_id(pub_wf, job, "substrate")["with"], has_parent=True)
        _assert_schema_v1_with(
            _step_by_id(pub_wf, job, "build")["with"], has_parent=True, is_wheel=True
        )

    for job, step_name, flavor in (
        (
            "standard-image-contract",
            "Validate provenance, runtime, size, and resources",
            "standard",
        ),
        ("riscv-image-contract", "Validate exact RISC-V candidate", "riscv"),
    ):
        run_text = str(_named_step("docker-publish.yml", job, step_name)["run"])
        for flag in ("--expected-input-hash", f"--expected-flavor {flavor}", "--expected-version"):
            assert flag in run_text, (job, flag)

    for wf_name, job in (
        ("test.yml", "bwave-smoke"),
        ("test.yml", "riscv-image"),
        ("picorv32-demo.yml", "demo-contract"),
    ):
        local_base = _kv_lines(
            _named_step(wf_name, job, "Build changed stable runtime base locally")["with"].get(
                "build-args"
            )
        )
        assert local_base.get("BOOLEY_IMAGE_SCHEMA") == "1" and local_base.get(
            "BOOLEY_IMAGE_INPUT_HASH"
        )
        assert "BOOLEY_IMAGE_PARENT_ID" not in local_base
        changed_sub = str(
            _named_step(wf_name, job, "Build candidate from changed stable base")["run"]
        )
        for arg in (
            "BOOLEY_IMAGE_SCHEMA=1",
            "BOOLEY_IMAGE_INPUT_HASH=",
            "BOOLEY_IMAGE_PARENT_ID=",
        ):
            assert arg in changed_sub, (wf_name, job, arg)
        pub_sub = _kv_lines(
            _named_step(wf_name, job, "Build candidate from published stable base")["with"].get(
                "build-args"
            )
        )
        assert pub_sub.get("BOOLEY_IMAGE_SCHEMA") == "1" and pub_sub.get("BOOLEY_IMAGE_INPUT_HASH")
        assert pub_sub.get("BOOLEY_IMAGE_PARENT_ID")

    wheel_run = str(_named_step("test.yml", "bwave-smoke", "Build standard wheel overlay")["run"])
    for arg in (
        "BOOLEY_WHEEL_SOURCE_FINGERPRINT=",
        "BOOLEY_IMAGE_SCHEMA=1",
        "BOOLEY_IMAGE_INPUT_HASH=",
        "BOOLEY_IMAGE_PARENT_ID=",
    ):
        assert arg in wheel_run, arg
