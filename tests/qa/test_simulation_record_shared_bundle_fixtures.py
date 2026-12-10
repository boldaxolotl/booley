"""Protect Phase 3 Simulation Record Public QA fixtures and contracts."""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from tests.qa.simulation_checkpoint_support import (
    MANIFEST_SHA256,
    RECORD_ID,
    as_v4,
    rewrite,
    work_item,
    write_simulation_json,
)
from tests.qa.simulation_checkpoint_support import result as checkpoint_result
from tests.time_budget import hang_guard_s

from booley.core.file_hash import file_sha256
from booley.flows.sim.flow import SimulateFlow
from booley.flows.sim.record.checkpoint import checkpoint_manifest, recover_simulation_checkpoint
from booley.flows.sim.request import SimRequest

ROOT = Path(__file__).resolve().parents[2]
TAXI = ROOT / "qa/missions/taxi/fixtures/simulation-record"
UART = ROOT / "qa/missions/uart/fixtures/simulation-record"


def _module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")


def _require_tools(*names: str) -> None:
    missing = [name for name in names if shutil.which(name) is None]
    if missing:
        pytest.skip("missing required executable prerequisites: " + ", ".join(missing))


def _require_python_modules(*names: str) -> None:
    missing = [name for name in names if importlib.util.find_spec(name) is None]
    if missing:
        pytest.skip("missing required Python module prerequisites: " + ", ".join(missing))


def _owned_project(tmp_path: Path, fixture: Path) -> Path:
    project = tmp_path / "project"
    shutil.copytree(fixture, project)
    project_config = project / ".booley"
    project_config.mkdir()
    shutil.copyfile(project / "tests.toml", project_config / "tests.toml")
    return project


def _instrument_compiler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compiler: str) -> Path:
    executable = shutil.which(compiler)
    assert executable is not None
    wrappers = tmp_path / "compiler-wrappers"
    wrappers.mkdir()
    log = tmp_path / f"{compiler}-calls.txt"
    wrapper = wrappers / compiler
    wrapper.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' {shlex.quote(compiler)} >> \"$BOOLEY_QA_COMPILER_LOG\"\n"
        f'exec {shlex.quote(executable)} "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{wrappers}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("BOOLEY_QA_COMPILER_LOG", str(log))
    return log


def _run_owned_simulation_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    fixture: Path,
    target: str,
    tests: tuple[str, ...],
    compiler: str,
) -> tuple[Path, Path]:
    project = _owned_project(tmp_path, fixture)
    report_root = tmp_path / "reports"
    compiler_log = _instrument_compiler(tmp_path, monkeypatch, compiler)
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    result = SimulateFlow().execute(
        SimRequest(
            target=target,
            work_dir=project,
            report_dir=report_root,
            test=tests,
            timeout_ms=4 * hang_guard_s() * 1000,
        )
    )
    assert result.exit_code == 0, result.outcome.report_text
    simulation_records = tuple(report_root.glob(f"sim/*/targets/{target}/record"))
    assert len(simulation_records) == 1
    return simulation_records[0], compiler_log


def _assert_shared_simulation_record(
    simulation_record: Path, compiler_log: Path, *, compiler: str, tests: tuple[str, ...]
) -> None:
    assert compiler_log.read_text(encoding="utf-8").splitlines() == [compiler]
    checkpoint = recover_simulation_checkpoint(simulation_record.parent / "simulation.json")
    assert checkpoint.complete
    manifest = checkpoint_manifest(checkpoint).document
    assert [item["selection"]["names"] for item in manifest["work_items"]] == [
        (name,) for name in tests
    ]

    build_results = tuple(simulation_record.glob("build-variants/*/attempts/*/build-result.json"))
    build_attempts = tuple(
        simulation_record.glob("build-variants/*/attempts/*/build-attempt.json")
    )
    assert len(build_results) == len(build_attempts) == 1
    build_path = build_results[0]
    build = json.loads(build_path.read_text(encoding="utf-8"))
    bundle_path = build_path.parent / build["bundle"]["manifest_path"]
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    assert build["state"] == "ready"
    assert build["manifest_sha256"] == bundle["manifest_sha256"] == checkpoint.manifest_sha256
    assert build["bundle"]["sharing"] == bundle["sharing"] == "shared_variant"
    assert build["bundle"]["bundle_id"] == bundle["bundle_id"]

    assert checkpoint.completed == tuple(item["work_item_id"] for item in manifest["work_items"])
    assert [item.attempt_count for item in checkpoint.items] == [1] * len(tests)
    results = [item.result for item in checkpoint.items if item.result is not None]
    assert {result["bundle_id"] for result in results} == {bundle["bundle_id"]}
    assert len({result["attempt_id"] for result in results}) == len(tests)


@pytest.mark.parametrize(
    ("fixture", "target", "tests", "compiler", "tools"),
    [
        pytest.param(
            TAXI,
            "sim_campaign_verilator",
            ("first", "second"),
            "verilator",
            ("verilator", "make", "g++"),
            id="taxi-verilator",
        ),
        pytest.param(
            UART,
            "sim_campaign_uart",
            ("alpha", "beta"),
            "iverilog",
            ("iverilog", "vvp", "make"),
            id="uart-icarus",
        ),
    ],
)
def test_fixture_runs_real_simulation_record_with_one_shared_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fixture: Path,
    target: str,
    tests: tuple[str, ...],
    compiler: str,
    tools: tuple[str, ...],
) -> None:
    _require_tools(*tools)
    _require_python_modules("fusesoc", "edalize")
    simulation_record, compiler_log = _run_owned_simulation_record(
        tmp_path, monkeypatch, fixture=fixture, target=target, tests=tests, compiler=compiler
    )
    _assert_shared_simulation_record(
        simulation_record, compiler_log, compiler=compiler, tests=tests
    )


def test_owned_targets_and_policy_fragments_are_explicit() -> None:
    taxi_core = yaml.safe_load((TAXI / "campaign.core").read_text().split("\n", 1)[1])
    taxi_target = taxi_core["targets"]["sim_campaign_verilator"]
    assert taxi_core["filesets"]["tb"]["files"] == [
        "campaign_tb.sv",
        {"campaign_main.cpp": {"file_type": "cppSource"}},
    ]
    assert taxi_target["default_tool"] == "verilator"
    assert taxi_target["flow_options"] == {"tool": "verilator", "verilator_options": ["--timing"]}
    assert taxi_target["toplevel"] == "campaign_tb"
    assert (
        "[sim_campaign_verilator]\n"
        'tests = ["first", "second", "slow-first", "slow-fail", "slow-last"]'
        in (TAXI / "tests.toml").read_text()
    )

    uart_core = yaml.safe_load((UART / "campaign.core").read_text().split("\n", 1)[1])
    uart_files = uart_core["filesets"]["tb"]["files"]
    assert {next(iter(item)): item[next(iter(item))]["copyto"] for item in uart_files[1:]} == {
        "vectors/alpha.hex": "inputs/alpha.hex",
        "vectors/beta.hex": "inputs/beta.hex",
    }
    assert (
        'run_cwd = ".booley-qa/campaign/{record}/{test}/{attempt}"'
        in (UART / "runtime-inputs.toml").read_text()
    )
    assert 'pre_sim_build_access = "immutable"' in (UART / "immutable-presim.toml").read_text()
    assert 'pre_sim_build_access = "legacy-per-test"' in (UART / "legacy-presim.toml").read_text()


VARIANT = "variant:" + "b" * 64
BUNDLE = "bundle-1"


def _taxi_bundle_target(target: Path) -> tuple[Path, Path]:
    """Write a two-test Target whose results bind one ready shared build."""
    items = []
    for ordinal, test in enumerate(("first", "second")):
        item_result = checkpoint_result(1, f"attempt-{ordinal}") | {
            "bundle_id": BUNDLE,
            "observations": [{"test": test}],
        }
        item = work_item(ordinal, test, item_result=item_result)
        items.append(item | {"build_variant_id": VARIANT})
    simulation = write_simulation_json(target, items, complete=True)
    build = target / "record/build-variants" / ("b" * 64) / "attempts/0001-build/build-result.json"
    build.parent.mkdir(parents=True)
    _write_json(
        build,
        {
            "$schema": "booley.bundle-build-result/v2",
            "simulation_record_id": RECORD_ID,
            "manifest_sha256": MANIFEST_SHA256,
            "build_variant_id": VARIANT,
            "state": "ready",
            "bundle": {"bundle_id": BUNDLE, "sharing": "shared_variant"},
        },
    )
    return simulation, build


def _second_build(build: Path) -> None:
    other = build.parents[1] / "0002-again" / build.name
    other.parent.mkdir()
    other.write_bytes(build.read_bytes())


def _swap_observations(simulation: Path) -> None:
    def mutate(document: dict[str, Any]) -> None:
        first, second = (item["result"] for item in document["checkpoint"]["work_items"])
        first["observations"], second["observations"] = (
            second["observations"],
            first["observations"],
        )

    rewrite(simulation, mutate)


def _drop_bundle_identity(simulation: Path, build: Path) -> None:
    rewrite(build, lambda document: document["bundle"].pop("bundle_id"))

    def mutate(document: dict[str, Any]) -> None:
        for item in document["checkpoint"]["work_items"]:
            item["result"].pop("bundle_id")

    rewrite(simulation, mutate)


def _item(index: int) -> Callable[[dict[str, Any]], dict[str, Any]]:
    return lambda document: document["checkpoint"]["work_items"][index]


@pytest.mark.parametrize(
    ("mutate", "expected", "message"),
    [
        pytest.param(
            lambda sim, _build: rewrite(
                sim, lambda d: _item(1)(d)["result"].update(bundle_id="x")
            ),
            ["first", "second"],
            "private build",
            id="private-result",
        ),
        pytest.param(
            lambda _sim, build: rewrite(build, lambda d: d.update(state="failed")),
            ["first", "second"],
            "not ready",
            id="failed-build",
        ),
        pytest.param(
            lambda _sim, build: rewrite(
                build, lambda d: d["bundle"].update(sharing="private_work_item")
            ),
            ["first", "second"],
            "not shared_variant",
            id="private-build",
        ),
        pytest.param(
            lambda _sim, build: _second_build(build),
            ["first", "second"],
            "not published once",
            id="second-build",
        ),
        pytest.param(
            lambda _sim, build: rewrite(
                build, lambda d: d.update(manifest_sha256="sha256:" + "c" * 64)
            ),
            ["first", "second"],
            "another Simulation Record",
            id="foreign-build",
        ),
        pytest.param(
            lambda sim, _build: rewrite(
                sim, lambda d: _item(1)(d).update(build_variant_id="variant:" + "d" * 64)
            ),
            ["first", "second"],
            "one build variant",
            id="second-variant",
        ),
        pytest.param(
            _drop_bundle_identity,
            ["first", "second"],
            "no Simulator Bundle identity",
            id="no-bundle-identity",
        ),
        pytest.param(
            lambda _sim, build: rewrite(
                build, lambda d: d.update({"$schema": "booley.bundle-build-result/v1"})
            ),
            ["first", "second"],
            "unexpected build-result schema",
            id="build-schema",
        ),
        pytest.param(
            lambda sim, _build: rewrite(
                sim, lambda d: _item(1)(d).update(state="pending", attempt_count=0, result=None)
            ),
            ["first", "second"],
            "has no Simulation Result",
            id="no-result",
        ),
        pytest.param(
            lambda _sim, _build: None,
            ["second", "first"],
            "checkpoint test order differs",
            id="test-order",
        ),
        pytest.param(
            lambda sim, _build: _swap_observations(sim),
            ["first", "second"],
            "result test order differs",
            id="result-order",
        ),
    ],
)
def test_taxi_validator_requires_one_shared_build(
    tmp_path: Path, mutate: Callable[[Path, Path], None], expected: list[str], message: str
) -> None:
    validator = _module("taxi_campaign_validator", TAXI / "validate_bundle.py")
    simulation, build = _taxi_bundle_target(tmp_path / "targets/sim_campaign_verilator")
    summary = validator.validate(simulation, ["first", "second"])
    assert summary == {
        "build_result_sha256": "sha256:" + file_sha256(build),
        "bundle_id": BUNDLE,
        "compile_count": 1,
        "tests": ["first", "second"],
    }
    mutate(simulation, build)
    with pytest.raises(ValueError, match=message):
        validator.validate(simulation, expected)


UART_VARIANT = "variant:" + "c" * 64
UART_TESTS = ("alpha", "beta")
UART_INPUTS = ("inputs/alpha.hex", "inputs/beta.hex")


def _uart_record(tmp_path: Path, access: str) -> Path:
    """Write a uart Target whose two finished attempts hold every runtime-input copy."""
    target = tmp_path / "targets/sim_campaign_uart"
    items = [
        work_item(
            ordinal,
            test,
            item_result=checkpoint_result(1, f"attempt-{test}") | {"bundle_id": f"bundle-{test}"},
        )
        | {"build_variant_id": UART_VARIANT}
        for ordinal, test in enumerate(UART_TESTS)
    ]
    simulation = write_simulation_json(target, items, complete=True)

    def add_workload(document: dict[str, Any]) -> None:
        document["checkpoint"]["workload"] = {
            "run_cwd": {
                "configured": ".booley-qa/campaign",
                "kind": "templated",
                "placeholders": [],
            },
            "pre_sim_build_access": access,
            "runtime_inputs": [
                {"declaration_id": f"input-{index}", "destination": destination}
                for index, destination in enumerate(UART_INPUTS)
            ],
        }

    rewrite(simulation, add_workload)
    for index, item in enumerate(items):
        directory = _uart_attempt(simulation, index)
        for destination in UART_INPUTS:
            copy = directory / "runtime-inputs" / destination
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(b"00\n")
        if access == "legacy-per-test":
            _write_build(directory / "private-build", _uart_bundle_id(item), "private_work_item")
    if access == "immutable":
        rewrite(simulation, _share_one_bundle)
        _publish_shared_build(simulation)
    return simulation


def _uart_attempt(simulation: Path, index: int) -> Path:
    """Return the attempt directory Booley 0.6 lays out for work item *index*."""
    item = f"{index + 1:04d}-{index:016x}"
    return (
        simulation.parent
        / "record/work-items"
        / item
        / f"attempts/0001-attempt-{UART_TESTS[index]}"
    )


def _uart_bundle_id(item: dict[str, Any]) -> str:
    return item["result"]["bundle_id"]


def _write_build(directory: Path, bundle_id: str, sharing: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    _write_json(
        directory / "build-result.json",
        {"state": "ready", "bundle": {"bundle_id": bundle_id, "sharing": sharing}},
    )


def _uart_items(document: dict[str, Any]) -> list[dict[str, Any]]:
    return document["checkpoint"]["work_items"]


def _share_one_bundle(document: dict[str, Any]) -> None:
    for item in _uart_items(document):
        item["result"]["bundle_id"] = "bundle-shared"


def _uart_validator():
    return _module("uart_campaign_validator", UART / "validate_campaign.py")


def _uart_environment(tmp_path: Path, environment: dict[str, str]) -> Path:
    path = tmp_path / "environment.json"
    _write_json(path, environment)
    return path


def _fail_alpha_on_setup(document: dict[str, Any]) -> None:
    _uart_items(document)[0]["result"] |= {"grade": "fail", "state": "setup_error"}


def test_uart_validator_accepts_v5_records(tmp_path: Path) -> None:
    validator = _uart_validator()
    immutable = _uart_record(tmp_path / "immutable", "immutable")
    validator.validate_runtime_isolation(immutable)
    rewrite(immutable, _fail_alpha_on_setup)
    environment = _uart_environment(tmp_path, {"BOOLEY_RUN_CWD": "run-0"})
    validator.validate_immutable_failure(immutable, "alpha", environment)
    validator.validate_legacy_builds(_uart_record(tmp_path / "legacy", "legacy-per-test"))


def _set_workload(key: str, value: object) -> Callable[[Path], None]:
    def mutate(simulation: Path) -> None:
        rewrite(
            simulation, lambda document: document["checkpoint"]["workload"].update({key: value})
        )

    return mutate


def _set_beta(key: str, value: object, *, in_result: bool = True) -> Callable[[Path], None]:
    def mutate(simulation: Path) -> None:
        def change(document: dict[str, Any]) -> None:
            beta = _uart_items(document)[1]
            (beta["result"] if in_result else beta)[key] = value

        rewrite(simulation, change)

    return mutate


def _set_shared_sharing(simulation: Path) -> None:
    build = next((simulation.parent / "record/build-variants").glob("*/attempts/*"))
    _write_build(build, "bundle-shared", "private_work_item")


def _misname_variants(simulation: Path) -> None:
    def change(document: dict[str, Any]) -> None:
        for item in _uart_items(document):
            item["build_variant_id"] = "variant:*"

    rewrite(simulation, change)


def _beta_attempt(simulation: Path) -> Path:
    return _uart_attempt(simulation, 1)


def _delete_beta_copy(simulation: Path) -> None:
    (_beta_attempt(simulation) / "runtime-inputs" / UART_INPUTS[0]).unlink()


def _link_to_alpha(relative: str) -> Callable[[Path], None]:
    def mutate(simulation: Path) -> None:
        beta = _beta_attempt(simulation) / relative
        shutil.rmtree(beta)
        try:
            beta.symlink_to(_uart_attempt(simulation, 0) / relative, target_is_directory=True)
        except OSError:
            pytest.skip("symlinks are unavailable on this host")

    return mutate


def _drop_bundle_identities(simulation: Path) -> None:
    def change(document: dict[str, Any]) -> None:
        for item in _uart_items(document):
            del item["result"]["bundle_id"]

    rewrite(simulation, change)


def _delete_shared_build(simulation: Path) -> None:
    shutil.rmtree(simulation.parent / "record/build-variants")


def _escape_declaration(simulation: Path) -> None:
    _set_workload("runtime_inputs", [{"destination": "../alpha.hex"}])(simulation)


def _publish_shared_build(simulation: Path) -> None:
    build = simulation.parent / "record/build-variants" / ("c" * 64) / "attempts/0001-build"
    _write_build(build, "bundle-shared", "shared_variant")


def _beta_private_build(simulation: Path) -> Path:
    return _beta_attempt(simulation) / "private-build"


def _share_private_sharing(simulation: Path) -> None:
    _write_build(_beta_private_build(simulation), "bundle-beta", "shared_variant")


def _delete_private_build(simulation: Path) -> None:
    (_beta_private_build(simulation) / "build-result.json").unlink()


def _one_private_bundle(simulation: Path) -> None:
    rewrite(simulation, _share_one_bundle)
    for index in range(len(UART_TESTS)):
        _write_build(
            _uart_attempt(simulation, index) / "private-build",
            "bundle-shared",
            "private_work_item",
        )


def _runtime(validator, simulation: Path, _tmp_path: Path) -> None:
    validator.validate_runtime_isolation(simulation)


def _immutable(validator, simulation: Path, tmp_path: Path) -> None:
    validator.validate_immutable_failure(
        simulation, "alpha", _uart_environment(tmp_path, {"BOOLEY_RUN_CWD": "run-0"})
    )


def _leaky_immutable(validator, simulation: Path, tmp_path: Path) -> None:
    validator.validate_immutable_failure(
        simulation, "alpha", _uart_environment(tmp_path, {"BOOLEY_BUILD_ROOT": "secret-build"})
    )


def _legacy(validator, simulation: Path, _tmp_path: Path) -> None:
    validator.validate_legacy_builds(simulation)


def _set_alpha(key: str, value: object) -> Callable[[Path], None]:
    def mutate(simulation: Path) -> None:
        def change(document: dict[str, Any]) -> None:
            _fail_alpha_on_setup(document)
            _uart_items(document)[0]["result"][key] = value

        rewrite(simulation, change)

    return mutate


def _failed_alpha(simulation: Path) -> None:
    rewrite(simulation, _fail_alpha_on_setup)


def _drop_alpha_result(simulation: Path) -> None:
    rewrite(simulation, lambda document: _uart_items(document)[0].update(result=None))


def _rename_alpha(simulation: Path) -> None:
    rewrite(simulation, lambda document: _uart_items(document)[0]["selection"].update(names=["a"]))


def _drop_workload(simulation: Path) -> None:
    rewrite(simulation, lambda document: document["checkpoint"].pop("workload"))


@pytest.mark.parametrize(
    ("access", "mutate", "check", "message"),
    [
        pytest.param(
            "immutable",
            _set_workload("run_cwd", {"kind": "literal"}),
            _runtime,
            "not templated",
            id="runtime-literal-cwd",
        ),
        pytest.param(
            "immutable",
            _set_beta("state", "pending", in_result=False),
            _runtime,
            "requires two finished attempts",
            id="runtime-unfinished",
        ),
        pytest.param(
            "immutable",
            _set_beta("build_variant_id", "variant:" + "d" * 64, in_result=False),
            _runtime,
            "do not bind one shared build",
            id="runtime-two-variants",
        ),
        pytest.param(
            "immutable",
            _misname_variants,
            _runtime,
            "do not bind one shared build",
            id="runtime-bad-variant",
        ),
        pytest.param(
            "immutable",
            _set_shared_sharing,
            _runtime,
            "does not use a shared Simulator Bundle",
            id="runtime-private-bundle",
        ),
        pytest.param(
            "immutable",
            _set_beta("bundle_id", "bundle-foreign"),
            _runtime,
            "do not bind one shared build",
            id="runtime-foreign-bundle",
        ),
        pytest.param(
            "immutable",
            _set_workload("runtime_inputs", []),
            _runtime,
            "runtime inputs are missing",
            id="runtime-no-inputs",
        ),
        pytest.param(
            "immutable",
            _delete_beta_copy,
            _runtime,
            "inputs/alpha.hex of attempt 0001-attempt-beta is missing",
            id="runtime-missing-copy",
        ),
        pytest.param(
            "immutable",
            _link_to_alpha("runtime-inputs"),
            _runtime,
            "not owned by its attempt",
            id="runtime-borrowed-copy",
        ),
        pytest.param(
            "immutable",
            _link_to_alpha(""),
            _runtime,
            "not owned by its attempt",
            id="runtime-linked-attempt",
        ),
        pytest.param(
            "immutable",
            _drop_bundle_identities,
            _runtime,
            "Simulator Bundle identity is missing",
            id="runtime-no-bundle-identity",
        ),
        pytest.param(
            "immutable",
            _delete_shared_build,
            _runtime,
            "was not published once",
            id="runtime-no-shared-build",
        ),
        pytest.param(
            "immutable",
            _set_workload("run_cwd", None),
            _runtime,
            "run_cwd is missing",
            id="runtime-no-run-cwd",
        ),
        pytest.param(
            "immutable",
            _escape_declaration,
            _runtime,
            "runtime-input binding is invalid",
            id="runtime-escaping-declaration",
        ),
        pytest.param(
            "legacy-per-test", _failed_alpha, _immutable, "not immutable", id="immutable-access"
        ),
        pytest.param(
            "immutable",
            _failed_alpha,
            _leaky_immutable,
            "disclosed build root",
            id="immutable-root",
        ),
        pytest.param(
            "immutable",
            _set_alpha("grade", "pass"),
            _immutable,
            "did not fail",
            id="immutable-pass",
        ),
        pytest.param(
            "immutable",
            _set_alpha("state", "fail"),
            _immutable,
            "not setup_error",
            id="immutable-state",
        ),
        pytest.param(
            "immutable",
            _drop_alpha_result,
            _immutable,
            "work item for alpha has no result",
            id="immutable-no-result",
        ),
        pytest.param(
            "immutable",
            _rename_alpha,
            _immutable,
            "alpha is not selected by exactly one work item",
            id="immutable-unselected",
        ),
        pytest.param(
            "immutable",
            _drop_workload,
            _immutable,
            "checkpoint workload is missing",
            id="immutable-no-workload",
        ),
        pytest.param(
            "immutable",
            lambda _simulation: None,
            _legacy,
            "does not disclose legacy-per-test",
            id="legacy-access",
        ),
        pytest.param(
            "legacy-per-test",
            _publish_shared_build,
            _legacy,
            "shared Simulator Bundle claim",
            id="legacy-shared-build",
        ),
        pytest.param(
            "legacy-per-test",
            _share_private_sharing,
            _legacy,
            "shared Simulator Bundle claim",
            id="legacy-private-claims-shared",
        ),
        pytest.param(
            "legacy-per-test",
            _delete_private_build,
            _legacy,
            "private build is missing",
            id="legacy-missing-build",
        ),
        pytest.param(
            "legacy-per-test",
            _set_beta("bundle_id", "bundle-other"),
            _legacy,
            "does not use its private build",
            id="legacy-foreign-bundle",
        ),
        pytest.param(
            "legacy-per-test",
            _one_private_bundle,
            _legacy,
            "distinct private builds",
            id="legacy-one-bundle",
        ),
        pytest.param(
            "legacy-per-test",
            _drop_bundle_identities,
            _legacy,
            "Simulator Bundle identity is missing",
            id="legacy-no-bundle-identity",
        ),
    ],
)
def test_uart_validator_rejects_broken_records(
    tmp_path: Path,
    access: str,
    mutate: Callable[[Path], None],
    check: Callable[..., None],
    message: str,
) -> None:
    simulation = _uart_record(tmp_path, access)
    mutate(simulation)
    with pytest.raises(ValueError, match=message):
        check(_uart_validator(), simulation, tmp_path)


@pytest.mark.parametrize("check", [_runtime, _immutable, _legacy, "literal"])
def test_uart_validators_refuse_a_v4_projection(tmp_path: Path, check: object) -> None:
    validator = _uart_validator()
    simulation = _uart_record(tmp_path, "immutable")
    as_v4(simulation)
    with pytest.raises(ValueError, match="older Booley"):
        if check == "literal":
            validator.validate_literal_cwd_serialization(simulation, tmp_path / "timeline.json")
        else:
            cast(Callable[..., None], check)(validator, simulation, tmp_path)
