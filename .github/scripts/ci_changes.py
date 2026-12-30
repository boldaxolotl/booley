#!/usr/bin/env python3
"""Classify a NUL-delimited Git diff and emit change-aware CI outputs."""

from __future__ import annotations

import argparse
import fnmatch
import json
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

from ci_flake_stress import (
    StressLegs,
    StressPlan,
    changed_test_modules,
    module_costs,
    os_specific_modules,
    plan_stress_legs,
    stress_enabled,
)
from docker_base_contract import PROJECT_METADATA, contract_contents, stable_base_inputs
from picorv32_ci_inputs import RISCV_IMAGE_FILES, RISCV_IMAGE_PREFIXES

CATEGORIES = (
    "docs",
    "readme",
    "site",
    "python_source",
    "python_tests",
    "image_tests",
    "release_sensitive",
    "standard_image",
    "riscv_image",
    "sidecar",
    "native_bwave",
    "rust",
    "docker_toolchain",
    "stable_base",
    "packaging",
    "workflow",
    "release",
    "ci_tooling",
    "renovate",
    "cargo_deny",
    "full",
)
STANDARD_SMOKE_JOBS = ("bwave-smoke", "bwave-smoke-verilator", "bwave-smoke-coverage")
CONDITIONAL_JOBS = (
    "docs-check",
    "site-build",
    "lint",
    "test",
    "test-verify",
    "coverage-shards",
    "coverage",
    "rust-test",
    "cargo-deny",
    "bwave-integration",
    "build-dist",
    "package-artifacts",
    "sidecar-smoke",
    *STANDARD_SMOKE_JOBS,
    "riscv-image",
    "scanner-smoke",
    "renovate-config",
    "flake-stress",
)
# Selected by the pull request's changed test modules (ci_flake_stress.py),
# never by path categories, so a workflow or full-CI change does not force it.
STRESS_JOB = "flake-stress"
# Selected exactly when the `riscv_image` category is: main and manual runs
# leave that category to its compatibility inputs, so `full` must not force it.
RISCV_IMAGE_JOB = "riscv-image"
# Builds the wheel and sdist once and uploads them as `pr-dist`. Selected
# exactly when a job that consumes `pr-dist` is: the image jobs then start
# on the bare build instead of waiting for package-artifacts' validations.
DIST_JOB = "build-dist"
DIST_CONSUMERS = frozenset({"package-artifacts", *STANDARD_SMOKE_JOBS, RISCV_IMAGE_JOB})
ALWAYS_JOBS = ("changes", "release-semantic")
# A push to main runs only these jobs. Mergify merges a batch's PRs one by one:
# the merge of the batch's last PR reproduces the tree its queue candidate
# validated, so re-running the suite there repeats a passed check. The commits
# before it are untested intermediate trees; the nightly full run covers main's
# tip.
# `bwave-smoke` stays because only a main push may write the shared substrate
# build cache, and it installs the wheel from `build-dist`. The nightly
# scheduled run and manual runs still select every job.
# `package-artifacts` is absent: a queue candidate whose paths select it already
# ran its install, wheel and sdist checks on this tree, nothing here consumes
# its output, and the nightly run refreshes the shared pip cache.
MAIN_PUSH_JOBS = (*ALWAYS_JOBS, DIST_JOB, "bwave-smoke")
MAIN_REF = "refs/heads/main"
CI_TOOLING_JOBS = (
    "package-artifacts",
    "sidecar-smoke",
    *STANDARD_SMOKE_JOBS,
    "scanner-smoke",
    "lint",
    "test",
    "test-verify",
    "coverage-shards",
    "coverage",
)
ALL_JOBS = (*ALWAYS_JOBS, *CONDITIONAL_JOBS)
# A path whose classification is a subset of this is a documentation path:
# README, website and documentation content that the narrow `docs-check` job
# covers. ci_docs_tests.py derives its content-test selection from this.
DOCUMENTATION_CATEGORIES = frozenset({"docs", "site", "readme"})
WINDOWS_SHARD_COUNTS = (4, 6, 8, 10)
# Complete suites leave native_bwave to bwave-integration. Windows legs also run only
# the registered OS-specific modules (tests/os_specific.py).
SUITE_MARK_EXPRESSION = "not native_bwave"
WINDOWS_MARK_EXPRESSION = f"os_specific and {SUITE_MARK_EXPRESSION}"
# Explicit RISC-V timing arms. "automatic" keeps path-gated selection. "cold"
# is the forced-local arm of the controlled pairs (ADR 0070): it builds the
# RISC-V tooling stage instead of reusing the published image, so it must build
# the RISC-V image even when the dispatched commit does not touch its inputs.
RISCV_MEASUREMENT_ARMS = ("automatic", "cold")
DEFAULT_WINDOWS_SHARD_COUNT = 10
# Ubuntu Python 3.11 legs: PR runs default to a focused compatibility leg (0)
# because `coverage-shards` already runs the complete suite on Ubuntu Python
# 3.14 in 20 shards, while `schedule` (nightly), `workflow_call` (release
# tags), release validation dispatches, and `full-python-matrix.yml` cover the
# complete Python 3.11 suite. A manual run may still pick 0 (focused
# compatibility), 1 (one complete-suite job), 2, 3, 4, 6, or 8.
LINUX_SHARD_COUNTS = (0, 1, 2, 3, 4, 6, 8)
DEFAULT_LINUX_SHARD_COUNT = 0
NIGHTLY_LINUX_SHARD_COUNT = 8
LINUX_SCHEDULERS = ("loadscope", "worksteal")
DEFAULT_LINUX_SCHEDULER = "worksteal"
_LINUX_PYTHONS = ("3.11",)
_STABLE_BASE_FILES = set(stable_base_inputs(Path(__file__).parents[2]))
_STABLE_BASE_ORCHESTRATION_FILES = {"src/booley/data/docker/stable-base-inputs.txt"}
# The Renovate configuration and its runner. The runner runs only from the
# default branch on a schedule, builds no image and feeds no other job, so a
# change here needs the narrow `renovate-config` lane, not the full CI. That lane
# runs the pin audit of every workflow file; the remaining workflow-wide audits
# run in the nightly scheduled run on main, which selects every job.
_RENOVATE_FILES = {".github/renovate.json", ".github/workflows/renovate.yml"}
# The cargo-deny policy (#7055) selects only its own gate.
_CARGO_DENY_CONFIG = ".github/ci/deny.toml"
_PACKAGING_FILES = {
    "LICENSE",
    "MANIFEST.in",
    "THIRD_PARTY_NOTICES.md",
    "VERSION",
    ".github/ci/constraints.txt",
    "pyproject.toml",
    "setup.cfg",
    "setup.py",
}
# Pins for the CI-only tools that workflows install (never the project itself).
_CI_REQUIREMENTS_DIR = ".github/ci/"
# The pins, and the hashed lock compiled from requirements-build.txt.
_CI_REQUIREMENTS_NAMES = ("requirements-*.txt", "requirements-*.lock")
_IMAGE_TEST_PREFIXES = ("tests/docker/", "tests/smoke/")
_IMAGE_TEST_FILES = {"tests/bwave/test_waveform_store_streaming.py"}
_RELEASE_SENSITIVE_PREFIXES = (
    ".github/actions/",
    ".github/contracts/",
    ".github/scripts/",
    ".github/workflows/",
    "demo/",
    "src/booley/data/scaffold/",
    "src/booley/eda/provisioning/",
    "src/booley/flows/fpga/",
    "src/booley/flows/sim/",
    "src/booley/flows/synth/",
    "src/booley/harness/",
    "src/booley/mcp/",
    "src/booley/runtime/",
    "src/booley/review/",
    "src/booley/runtime/agents/_artifacts.py",
    "tests/runtime/test_agent_execution.py",
    "tests/eda/provisioning/",
    "tests/docker/",
    "tests/flows/sim/",
    "tests/flows/synth/",
    "tests/fixtures/cocotb_counter/",
    "tests/harness/",
    "tests/mcp_tools/",
    "tests/smoke/",
)
_RELEASE_SENSITIVE_FILES = {
    ".dockerignore",
    "MANIFEST.in",
    "VERSION",
    "pyproject.toml",
    # The RTL read step of every synth script.
    "src/booley/flows/yosys_frontend.py",
}
_STANDARD_IMAGE_PREFIXES = _RELEASE_SENSITIVE_PREFIXES
_STANDARD_IMAGE_FILES = _RELEASE_SENSITIVE_FILES
_NATIVE_BWAVE_PREFIXES = ("src/booley/bwave/", "tests/bwave/")
_NATIVE_BWAVE_FILES = {"tests/flows/sim/test_execution_engine.py"}
_SIDECAR_PREFIXES = ("src/booley/docker/", "src/booley/eda/provisioning/licensing/")
_SIDECAR_FILES = {
    "src/booley/data/docker/Dockerfile.egress-proxy",
    "src/booley/data/docker/Dockerfile.flexnet-relay",
    "src/booley/data/docker/Dockerfile.reaper",
    # The evidence script derives the sidecar bases through this reader.
    ".github/scripts/dockerfile_syntax.py",
    "tests/docker/test_egress_proxy.py",
    "tests/docker/test_egress_proxy_image_e2e.py",
    "tests/docker/test_flexnet_relay_e2e.py",
    "tests/docker/test_proxy_entry.py",
    "tests/docker/test_reaper.py",
    "tests/docker/test_reaper_image_e2e.py",
    "tests/docker/test_sidecar_image_helpers.py",
    # Derives the SIDECAR_* expectations the sidecar e2e tests consume.
    "tests/sidecar_image_helpers.py",
}


def _sidecar_categories(path: str) -> tuple[str, ...]:
    if path.startswith(_SIDECAR_PREFIXES) or path in _SIDECAR_FILES:
        return ("sidecar",)
    return ()


def _riscv_image_categories(path: str) -> tuple[str, ...]:
    if path.startswith(RISCV_IMAGE_PREFIXES) or path in RISCV_IMAGE_FILES:
        return ("riscv_image",)
    return ()


def _release_image_categories(path: str) -> tuple[str, ...]:
    categories: list[str] = []
    if path.startswith(_RELEASE_SENSITIVE_PREFIXES) or path in _RELEASE_SENSITIVE_FILES:
        categories.append("release_sensitive")
    if path.startswith(_STANDARD_IMAGE_PREFIXES) or path in _STANDARD_IMAGE_FILES:
        categories.append("standard_image")
    return tuple(categories)


def _ci_tooling_categories(path: str) -> tuple[str, ...]:
    directory, _, name = path.rpartition("/")
    if directory + "/" == _CI_REQUIREMENTS_DIR and any(
        fnmatch.fnmatchcase(name, pattern) for pattern in _CI_REQUIREMENTS_NAMES
    ):
        return ("ci_tooling",)
    return ()


def _boolean(value: str) -> bool:
    normalized = value.casefold()
    if normalized not in {"true", "false"}:
        raise argparse.ArgumentTypeError("expected true or false")
    return normalized == "true"


def _diff_entries(raw: bytes) -> list[tuple[str, tuple[str, ...]]]:
    """Parse `git diff --name-status -z` into (status, paths) records."""
    fields = raw.split(b"\0")
    if fields and not fields[-1]:
        fields.pop()
    entries: list[tuple[str, tuple[str, ...]]] = []
    index = 0
    while index < len(fields):
        status = fields[index].decode("ascii")
        index += 1
        path_count = 2 if status[:1] in {"R", "C"} else 1
        if index + path_count > len(fields):
            raise ValueError("malformed NUL-delimited git diff")
        paths = tuple(
            field.decode("utf-8", errors="surrogateescape")
            for field in fields[index : index + path_count]
        )
        entries.append((status, paths))
        index += path_count
    return entries


def _documentation_categories(path: str) -> set[str]:
    if path == "docs/user/INSTALL.md":
        # The package-artifacts job runs this guide's install and upgrade
        # commands (isolated_host_install_smoke.py). The "readme" category is
        # the one that selects package-artifacts, so INSTALL.md reuses it.
        return {"docs", "site", "readme"}
    if path.startswith(("website/", "docs/user/")):
        # The project site shares pinned facts with the README (install
        # commands, demo revision) and publishes docs/user/.
        # The content tests that guard those facts run in `docs-check`
        # (ci_docs_tests.py) and the strict site build checks the rendered
        # links and anchors, so these edits need no Python test lane.
        return {"docs", "site"}
    if path == "README.md":
        return {"docs", "readme"}  # the package-artifacts job renders it
    if path.startswith("docs/") or path.endswith(".md"):
        return {"docs"}
    return set()


def _release_categories(path: str) -> set[str]:
    """Return ``{"release"}`` for the version, release assets, publish workflows and changelogs."""
    if (
        path == "VERSION"
        or path.startswith("release-assets/")
        or path
        in {
            ".github/workflows/publish.yml",
            ".github/workflows/docker-publish.yml",
            "CHANGELOG.md",
        }
    ):
        return {"release"}
    return set()


def _path_categories(path: str, *, contract_neutral: bool = False) -> set[str]:
    if path in _RENOVATE_FILES:
        return {"renovate"}
    if path == _CARGO_DENY_CONFIG:
        return {"cargo_deny"}
    categories = _documentation_categories(path)
    if path in _PACKAGING_FILES:
        categories.add("packaging")
    categories.update(_release_categories(path))
    if path.startswith("src/booley/"):
        categories.add("python_source")
    if path == "src/booley/runtime/docs_links.py":
        categories.add("site")  # website/hooks/user_docs.py loads its slug table
    if path.startswith("tests/"):
        categories.add("python_tests")
    if path.startswith(_IMAGE_TEST_PREFIXES) or path in _IMAGE_TEST_FILES:
        categories.add("image_tests")
    categories.update(_release_image_categories(path))
    categories.update(_riscv_image_categories(path))
    if path.startswith(_NATIVE_BWAVE_PREFIXES) or path in _NATIVE_BWAVE_FILES:
        categories.add("native_bwave")
    categories.update(_sidecar_categories(path))
    if path.startswith("crates/") or path in {"Cargo.lock", "Cargo.toml"}:
        categories.add("rust")
    if (
        path == ".dockerignore"
        or path.startswith(".devcontainer/")
        or path.startswith("src/booley/data/docker/")
        or path.startswith("src/booley/data/edalize/")
        or Path(path).name.startswith("Dockerfile")
    ):
        categories.add("docker_toolchain")
        categories.add("release_sensitive")
        categories.add("standard_image")
        categories.add("riscv_image")
    if not contract_neutral and path in _STABLE_BASE_FILES | _STABLE_BASE_ORCHESTRATION_FILES:
        categories.add("stable_base")
    if path.startswith((".github/workflows/", ".github/actions/", ".github/scripts/")):
        categories.add("workflow")
    categories.update(_ci_tooling_categories(path))
    return categories


def classify(
    paths: Iterable[str],
    *,
    force_all: bool = False,
    riscv_measurement: str = "automatic",
    contract_neutral: frozenset[str] = frozenset(),
) -> set[str]:
    """Classify changed paths.

    ``contract_neutral`` paths never select the stable base.
    """
    categories: set[str] = set()
    for path in paths:
        path_categories = _path_categories(path, contract_neutral=path in contract_neutral)
        if not path_categories:
            categories.add("full")
        categories.update(path_categories)
    if not categories:
        categories.add("full")
    if force_all:
        # Scheduled, manual and release runs execute every conditional job (a
        # push to main narrows that in `required_jobs`), but only rebuild the
        # 57-minute runtime base or its 9-minute RISC-V extension when their
        # actual compatibility inputs changed.
        categories.update(set(CATEGORIES) - {"stable_base", "riscv_image"})
    if riscv_measurement != "automatic":
        categories.add("riscv_image")
    return categories


def required_jobs(
    categories: set[str], *, stress: bool = False, main_push: bool = False
) -> set[str]:
    """Return the jobs a run needs; ``stress`` adds flake-stress, ``main_push`` narrows to its tier."""
    if main_push:
        return set(MAIN_PUSH_JOBS)
    jobs = _category_jobs(categories)
    if stress:
        jobs.add(STRESS_JOB)
    if jobs & DIST_CONSUMERS:
        jobs.add(DIST_JOB)
    return jobs


def is_main_push(event_name: str, ref: str) -> bool:
    """Return whether this run is a push to main (not a tag push calling the workflow)."""
    return event_name == "push" and ref == MAIN_REF


def _documentation_jobs(categories: set[str]) -> set[str]:
    """Return the narrow jobs that README, website and documentation changes select."""
    jobs: set[str] = set()
    if "docs" in categories:
        jobs.add("docs-check")
    if "site" in categories:
        # website/ holds Python (hooks, illustration build) that only Ruff in
        # `lint` covers once the Python test lane is no longer selected.
        jobs.update({"site-build", "lint"})
    if "readme" in categories:
        jobs.add("package-artifacts")
    return jobs


def _category_jobs(categories: set[str]) -> set[str]:
    jobs = _path_category_jobs(categories)
    if "riscv_image" in categories:
        jobs.add(RISCV_IMAGE_JOB)
    return jobs


def _path_category_jobs(categories: set[str]) -> set[str]:
    """Return the jobs the path categories select, apart from the self-gated ones."""
    if categories & {"full", "workflow", "packaging", "release"}:
        return set(ALL_JOBS) - {STRESS_JOB, RISCV_IMAGE_JOB}
    jobs = set(ALWAYS_JOBS) | _documentation_jobs(categories)
    if categories & {"python_source", "python_tests"}:
        jobs.update({"lint", "test", "test-verify", "coverage-shards", "coverage"})
    if "rust" in categories:
        jobs.update({"rust-test", "bwave-integration", "package-artifacts", *STANDARD_SMOKE_JOBS})
    if categories & {"rust", "cargo_deny"}:
        jobs.add("cargo-deny")
    if "native_bwave" in categories:
        jobs.add("bwave-integration")
    if "python_source" in categories:
        jobs.add("package-artifacts")
    if categories & {"docker_toolchain", "image_tests"}:
        jobs.update({"package-artifacts", *STANDARD_SMOKE_JOBS})
    if categories & {"standard_image", "riscv_image"}:
        jobs.update({"package-artifacts", *STANDARD_SMOKE_JOBS})
    if "sidecar" in categories:
        jobs.add("sidecar-smoke")
    if "renovate" in categories:
        # `lint` actionlints the workflow files, the runner among them.
        jobs.update({"renovate-config", "lint"})
    if "ci_tooling" in categories:
        # The jobs that install the pinned tools, plus the Python lane whose
        # tests keep the requirements files in step with pyproject.toml. Not
        # `full`/`release`: a pin bump needs no docs, site, or Rust jobs.
        jobs.update(CI_TOOLING_JOBS)
    return jobs


def _linux_entries(linux_shard_count: int) -> list[dict[str, object]]:
    """Return the plain Ubuntu legs: compatibility, full, or shards, per listed Python."""
    if linux_shard_count == 0:
        return [
            {
                "name": f"ubuntu-{py}-compatibility",
                "os": "ubuntu-latest",
                "python": py,
                "mode": "compatibility",
                "mark_expression": SUITE_MARK_EXPRESSION,
            }
            for py in _LINUX_PYTHONS
        ]
    if linux_shard_count == 1:
        return [
            {
                "name": f"ubuntu-{py}-full",
                "os": "ubuntu-latest",
                "python": py,
                "mode": "full",
                "mark_expression": SUITE_MARK_EXPRESSION,
            }
            for py in _LINUX_PYTHONS
        ]
    return [
        {
            "name": f"ubuntu-{py}-shard-{index + 1}-of-{linux_shard_count}",
            "os": "ubuntu-latest",
            "python": py,
            "mode": "shard",
            "group": f"linux-{py}",
            "shard_index": index + 1,
            "shard_count": linux_shard_count,
            "mark_expression": SUITE_MARK_EXPRESSION,
        }
        for py in _LINUX_PYTHONS
        for index in range(linux_shard_count)
    ]


def build_test_matrix(
    windows_shard_count: int, linux_shard_count: int = DEFAULT_LINUX_SHARD_COUNT
) -> dict[str, list[dict[str, object]]]:
    """Build the compatibility matrix for one supported Windows and Linux shard count."""
    if windows_shard_count not in WINDOWS_SHARD_COUNTS:
        raise ValueError(
            f"Windows shard count must be one of {', '.join(map(str, WINDOWS_SHARD_COUNTS))}"
        )
    if linux_shard_count not in LINUX_SHARD_COUNTS:
        raise ValueError(
            f"Linux shard count must be one of {', '.join(map(str, LINUX_SHARD_COUNTS))}"
        )
    include: list[dict[str, object]] = [
        *_linux_entries(linux_shard_count),
        {
            "name": "windows-3.11-compatibility",
            "os": "windows-latest",
            "python": "3.11",
            "mode": "compatibility",
            "mark_expression": WINDOWS_MARK_EXPRESSION,
        },
        {
            "name": "windows-3.13-compatibility",
            "os": "windows-latest",
            "python": "3.13",
            "mode": "compatibility",
            "mark_expression": WINDOWS_MARK_EXPRESSION,
        },
    ]
    include.extend(
        {
            "name": f"windows-3.14-shard-{index + 1}-of-{windows_shard_count}",
            "os": "windows-latest",
            "python": "3.14",
            "mode": "shard",
            "group": "windows",
            "shard_index": index + 1,
            "shard_count": windows_shard_count,
            "mark_expression": WINDOWS_MARK_EXPRESSION,
        }
        for index in range(windows_shard_count)
    )
    return {"include": include}


def build_stress_matrix(plans: StressLegs) -> dict[str, list[dict[str, object]]]:
    """Build one flake-stress leg per OS that has modules to repeat."""
    legs = (("ubuntu", plans.linux), ("windows", plans.windows))
    return {
        "include": [
            {
                "name": f"{system}-3.14",
                "os": f"{system}-latest",
                "python": "3.14",
                "modules": list(plan.modules),
                "count": plan.count,
            }
            for system, plan in legs
            if plan.modules
        ]
    }


def _git_diff(repo: Path, base: str, head: str) -> bytes:
    result = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "diff",
            "--name-status",
            "-z",
            "--find-renames",
            base,
            head,
            "--",
        ],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise ValueError(result.stderr.decode(errors="replace").strip() or "git diff failed")
    return result.stdout


def _git_blob(repo: Path, revision: str, path: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repo), "show", f"{revision}:{path}"], capture_output=True, check=False
    )
    if result.returncode != 0:
        raise ValueError(result.stderr.decode(errors="replace").strip() or "git show failed")
    return result.stdout


def _contract_neutral_paths(
    repo: Path, base: str, head: str, entries: list[tuple[str, tuple[str, ...]]]
) -> frozenset[str]:
    """Return modified stable-base inputs whose contract contribution is unchanged.

    Only the project metadata file is examined (#2553): an edit outside its
    runtime dependencies leaves the base image contract, and so the published
    base, valid. Unexportable metadata is never neutral, so the contract step
    reports the real error instead of the classifier failing on file contents.
    """
    if ("M", (PROJECT_METADATA,)) not in entries:
        return frozenset()
    # A git failure is an infrastructure fault and propagates to exit 2.
    before_blob = _git_blob(repo, base, PROJECT_METADATA)
    after_blob = _git_blob(repo, head, PROJECT_METADATA)
    try:
        before = contract_contents(PROJECT_METADATA, before_blob)
        after = contract_contents(PROJECT_METADATA, after_blob)
    except ValueError:
        return frozenset()
    return frozenset({PROJECT_METADATA}) if before == after else frozenset()


def _pull_request_base(repo: Path, head: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-list", "--parents", "--max-count=1", head],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or "git rev-list failed"
        raise ValueError(f"cannot resolve pull_request head {head}: {detail}")
    commit_and_parents = result.stdout.split()
    if len(commit_and_parents) != 3:
        raise ValueError("pull_request head must be a two-parent merge commit")
    return commit_and_parents[1]


def _diff_base(repo: Path, base: str, head: str, event_name: str) -> str:
    if event_name == "pull_request":
        return _pull_request_base(repo, head)
    if base and not set(base) <= {"0"}:
        return base
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", f"{head}^"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else head


def _write_outputs(
    destination: Path,
    categories: set[str],
    stress_matrix: dict[str, list[dict[str, object]]],
    base: str,
    windows_shard_count: int,
    linux_shard_count: int,
    linux_scheduler: str,
    main_push: bool,
) -> None:
    jobs = required_jobs(categories, stress=bool(stress_matrix["include"]), main_push=main_push)
    with destination.open("a", encoding="utf-8") as stream:
        for category in CATEGORIES:
            print(f"{category}={'true' if category in categories else 'false'}", file=stream)
        job_policy = {job: job in jobs for job in CONDITIONAL_JOBS}
        print(f"jobs={json.dumps(job_policy, separators=(',', ':'))}", file=stream)
        print(
            f"test_matrix={json.dumps(build_test_matrix(windows_shard_count, linux_shard_count), separators=(',', ':'))}",
            file=stream,
        )
        print(f"linux_shard_count={linux_shard_count}", file=stream)
        print(f"linux_scheduler={linux_scheduler}", file=stream)
        print(
            f"build_stable_base={'true' if 'stable_base' in categories else 'false'}", file=stream
        )
        print(f"required_jobs={','.join(job for job in ALL_JOBS if job in jobs)}", file=stream)
        print(f"diff_base={base}", file=stream)
        print(f"stress_matrix={json.dumps(stress_matrix, separators=(',', ':'))}", file=stream)


def _validate_dispatch_options(args: argparse.Namespace) -> None:
    """Reject manual-experiment options outside workflow_dispatch or with a RISC-V arm."""
    dispatched = args.event_name == "workflow_dispatch"
    if args.riscv_measurement != "automatic" and not dispatched:
        raise ValueError("RISC-V measurement arms require workflow_dispatch")
    if args.windows_shard_benchmark and args.riscv_measurement != "automatic":
        raise ValueError(
            "Windows shard benchmarking cannot be combined with a RISC-V measurement arm"
        )
    if args.windows_shard_benchmark and not dispatched:
        raise ValueError("Windows shard benchmarking requires workflow_dispatch")
    if not dispatched and (
        args.linux_shard_count != DEFAULT_LINUX_SHARD_COUNT
        or args.linux_scheduler != DEFAULT_LINUX_SCHEDULER
    ):
        raise ValueError("Linux shard count and scheduler overrides require workflow_dispatch")
    if args.linux_shard_benchmark and args.riscv_measurement != "automatic":
        raise ValueError(
            "Linux shard benchmarking cannot be combined with a RISC-V measurement arm"
        )
    if args.linux_shard_benchmark and not dispatched:
        raise ValueError("Linux shard benchmarking requires workflow_dispatch")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--base", default="")
    parser.add_argument("--head", required=True)
    parser.add_argument("--github-output", type=Path, required=True)
    parser.add_argument("--force-all", type=_boolean, default=False)
    parser.add_argument(
        "--windows-shard-count",
        type=int,
        choices=WINDOWS_SHARD_COUNTS,
        default=DEFAULT_WINDOWS_SHARD_COUNT,
    )
    parser.add_argument("--windows-shard-benchmark", type=_boolean, default=False)
    parser.add_argument(
        "--linux-shard-count",
        type=int,
        choices=LINUX_SHARD_COUNTS,
        default=DEFAULT_LINUX_SHARD_COUNT,
    )
    parser.add_argument(
        "--linux-scheduler", choices=LINUX_SCHEDULERS, default=DEFAULT_LINUX_SCHEDULER
    )
    parser.add_argument("--linux-shard-benchmark", type=_boolean, default=False)
    parser.add_argument(
        "--event-name",
        choices=("", "pull_request", "push", "schedule", "workflow_call", "workflow_dispatch"),
        default="",
    )
    parser.add_argument("--riscv-measurement", choices=RISCV_MEASUREMENT_ARMS, default="automatic")
    parser.add_argument(
        "--durations-dir", type=Path, help="main's recorded pytest durations, for flake-stress"
    )
    parser.add_argument("--head-ref", default="", help="pull request head branch")
    parser.add_argument("--ref", default="", help="the run's github.ref")
    return parser.parse_args()


def _stress_plans(
    repo: Path,
    entries: list[tuple[str, tuple[str, ...]]],
    event_name: str,
    head_ref: str,
    durations_dir: Path | None,
) -> StressLegs:
    """Plan flake-stress per OS for ordinary pull requests and announce capped modules."""
    empty = StressLegs(StressPlan((), 0, ()), StressPlan((), 0, ()))
    if not stress_enabled(event_name, head_ref):
        return empty
    modules = changed_test_modules(entries, repo)
    if not modules:
        return empty
    plans = plan_stress_legs(
        modules,
        module_costs(modules, repo, durations_dir),
        os_specific_modules(tuple(modules), repo),
    )
    for label, plan in (("ubuntu", plans.linux), ("windows", plans.windows)):
        if plan.unstressed:
            print(
                f"::notice title=flake-stress cap ({label})::not repeating "
                f"{len(plan.unstressed)} changed test module(s): {', '.join(plan.unstressed)}"
            )
    return plans


def main() -> int:
    args = _parse_args()
    try:
        _validate_dispatch_options(args)
        base = _diff_base(args.repo, args.base, args.head, args.event_name)
        entries = _diff_entries(_git_diff(args.repo, base, args.head))
        paths = [path for _status, entry_paths in entries for path in entry_paths]
        stress = _stress_plans(
            args.repo, entries, args.event_name, args.head_ref, args.durations_dir
        )
        main_push = is_main_push(args.event_name, args.ref)
        if args.windows_shard_benchmark or args.linux_shard_benchmark:
            categories = {"python_source"}
        else:
            categories = classify(
                paths,
                force_all=args.force_all,
                riscv_measurement=args.riscv_measurement,
                contract_neutral=_contract_neutral_paths(args.repo, base, args.head, entries),
            )
        linux_shard_count = (
            NIGHTLY_LINUX_SHARD_COUNT
            if args.event_name in ("schedule", "workflow_call") and args.linux_shard_count == 0
            else args.linux_shard_count
        )
        _write_outputs(
            args.github_output,
            categories,
            build_stress_matrix(stress),
            base,
            args.windows_shard_count,
            linux_shard_count,
            args.linux_scheduler,
            main_push,
        )
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    print(f"CI categories: {','.join(sorted(categories))}")
    if main_push:
        print(f"main push: running only {','.join(MAIN_PUSH_JOBS)}")
    stress_summary = "; ".join(
        f"{label} {plan.count}x {' '.join(plan.modules)}"
        for label, plan in (("ubuntu", stress.linux), ("windows", stress.windows))
        if plan.modules
    )
    print(f"flake-stress: {stress_summary or '(none)'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
