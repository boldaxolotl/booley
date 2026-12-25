"""Required Verilator image gate: run directly with Python inside the candidate.

No optional-tool skips. All builds/runs are bounded and native files remain in
--work-dir for inspection. This probes the upstream format; it is not Booley's
production coverage adapter or a scoring implementation.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

# Standalone script run as /work/tests/docker/verilator_acceptance.py: put the
# repository root on sys.path so the shared time-budget policy imports.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.time_budget import hang_guard_s, scaled

from booley.flows.sim.verilator_identity import PINNED_VERILATOR

# Hang guard for waits that only stop a hang; a build or compile gets a longer one.
_HANG_S = hang_guard_s()
_BUILD_S = 10 * hang_guard_s()

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "verilator_acceptance"
FLAGS = [
    "--coverage-line",
    "--coverage-branch",
    "--coverage-toggle",
    "--coverage-expr",
    "--coverage-user",
    "--coverage-per-instance",
]
REVISION = PINNED_VERILATOR.commit
VERSION_NUMBER = PINNED_VERILATOR.tag.removeprefix("v")
WORK = Path("/tmp/verilator-acceptance")
BASE_REQUIREMENTS = (
    Path(__file__).resolve().parents[2] / "src/booley/data/docker/base-python-requirements.txt"
)


def expected_cocotb_version() -> str:
    """Return the cocotb pin of the base image from its requirements file."""
    match = re.search(r"^cocotb==([0-9.]+)$", BASE_REQUIREMENTS.read_text(), re.MULTILINE)
    if match is None:
        raise AssertionError(f"{BASE_REQUIREMENTS}: no cocotb==<version> pin")
    return match.group(1)


def _ccache_env() -> dict[str, str]:
    """Return environment enabling shared ccache when available in the image."""
    env = dict(os.environ)
    if shutil.which("ccache") is None:
        return env
    cache_dir = (
        env.get("CCACHE_DIR") or env.get("BOOLEY_COMPILER_CACHE_ROOT") or str(WORK / "_ccache")
    )
    Path(cache_dir).mkdir(parents=True, exist_ok=True)
    env.setdefault("CCACHE_DIR", cache_dir)
    env.setdefault("BOOLEY_COMPILER_CACHE_ROOT", cache_dir)
    env.setdefault("OBJCACHE", "ccache")
    env.setdefault("CCACHE_COMPILERCHECK", "content")
    return env


def run(
    args: list[str], cwd: Path, *, timeout: float = _BUILD_S, success: bool = True
) -> subprocess.CompletedProcess[str]:
    """Run a bounded command, retaining output even when it fails."""
    # Unbounded child: standalone acceptance script run in the image, outside pytest
    result = subprocess.run(
        args,
        cwd=cwd,
        env=_ccache_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    with (cwd / "commands.log").open("a") as log:
        log.write(f"{args!r}\n{result.stdout}\n{result.stderr}\n")
    if success and result.returncode:
        raise AssertionError(f"{args!r}\n{result.stdout}\n{result.stderr}")
    return result


def records(path: Path) -> dict[str, int]:
    """Strict test-only reader retaining the full native key, without scoring."""
    lines = path.read_text().splitlines()
    assert lines[0] == "# SystemC::Coverage-3", lines[:1]
    result = {}
    for line in lines[1:]:
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"C '(.*)' (\d+)", line)
        assert match, repr(line)
        key, count = match.groups()
        assert key not in result, key
        result[key] = int(count)
    assert result, path
    return result


def metadata(key: str) -> dict[str, str]:
    return dict(part.split("\x02", 1) for part in key.split("\x01") if "\x02" in part)


def terminate_and_reap(child: subprocess.Popen, *, timeout: float = _HANG_S) -> int:
    """Preserve a failed graceful stop while bounding forced cleanup as well."""
    try:
        child.terminate()
        # Unbounded child: signal control: this code drives the Popen's terminate/kill itself
        return child.wait(timeout=timeout)
    finally:
        if child.poll() is None:
            child.kill()
            # Unbounded child: signal control: this code drives the Popen's terminate/kill itself
            child.wait(timeout=_HANG_S)


def assert_per_instance(points: dict[str, int]) -> None:
    """Every harness must preserve the same complete, uncompressed identity."""
    hierarchy = {metadata(key).get("h", "") for key in points}
    assert not any("*" in name for name in hierarchy), hierarchy
    for instance in ("same_a", "same_b", "different"):
        assert any(instance in name for name in hierarchy), hierarchy


class Acceptance(unittest.TestCase):
    def setUp(self) -> None:
        self.work = WORK / self._testMethodName
        self.work.mkdir(parents=True, exist_ok=True)

    def build(
        self, *sources: str, top: str = "top", main: str | None = None, coverage: bool = False
    ) -> str:
        jobs = str(min(4, os.cpu_count() or 2))
        args = ["verilator", "--top-module", top, "--Mdir", "obj", "-Wno-fatal", "-j", jobs]
        args += ["--cc", "--exe", "--build"] if main else ["--binary", "--timing"]
        if coverage:
            args += FLAGS
        args += [str(FIXTURES / source) for source in sources]
        if main:
            args += [str(FIXTURES / main)]
        run(args, self.work)
        return str(self.work / "obj" / f"V{top}")

    def test_00_identity(self) -> None:
        version = run(["verilator", "--version"], self.work).stdout
        self.assertRegex(version, rf"Verilator {re.escape(VERSION_NUMBER)}\b")
        provenance = Path("/usr/local/share/verilator/BOOLEY-SOURCE.txt").read_text()
        self.assertIn(REVISION, provenance)
        self.assertIn(PINNED_VERILATOR.tag, provenance)
        self.assertTrue(Path("/usr/include/lz4.h").is_file())
        self.assertEqual(
            run(["cocotb-config", "--version"], self.work).stdout.strip(),
            expected_cocotb_version(),
        )
        libraries = run(["ldd", "/usr/local/bin/verilator_bin"], self.work).stdout
        self.assertNotIn("jemalloc", libraries)

    def test_01_nested_shift_custom_untimed(self) -> None:
        executable = self.build("shift.sv", main="shift.cpp")
        run([executable], self.work, timeout=_HANG_S)

    def test_02_force_unpacked_timed(self) -> None:
        run([self.build("force.sv")], self.work, timeout=_HANG_S)

    def test_03_lint_elaboration_and_hard_diagnostic(self) -> None:
        for mode in ("--lint-only", "--cc"):
            run(["verilator", mode, "--top-module", "top", str(FIXTURES / "shift.sv")], self.work)
        invalid = self.work / "invalid.sv"
        invalid.write_text("module top; final begin #1; end endmodule\n")
        failed = run(
            ["verilator", "--lint-only", "--timing", "-Wno-fatal", str(invalid)],
            self.work,
            success=False,
        )
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("Delays are not legal in final blocks", failed.stderr)

    def test_04_generated_seed_verdicts_and_destination(self) -> None:
        executable = self.build("generated.sv", coverage=True)
        outputs = []
        for name in ("first.dat", "second.dat"):
            result = run(
                [executable, "+verilator+seed+123", f"+verilator+coverage+file+{name}"],
                self.work,
                timeout=_HANG_S,
            )
            outputs.append(re.search(r"RANDOM=\d+", result.stdout).group())
            records(self.work / name)
        self.assertEqual(*outputs)
        self.assertFalse((self.work / "coverage.dat").exists())
        failed = run(
            [executable, "+fail", "+verilator+coverage+file+failed.dat"],
            self.work,
            timeout=_HANG_S,
            success=False,
        )
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("intentional failure", failed.stdout + failed.stderr)
        with self.assertRaises(subprocess.TimeoutExpired):
            run([executable, "+hang"], self.work, timeout=scaled(1))
        child = subprocess.Popen(
            [executable, "+hang"],
            cwd=self.work,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            # Unbounded child: signal control: this code drives the Popen's terminate/kill itself
            child.wait(timeout=scaled(0.2))
            self.fail("hang fixture exited before termination")
        except subprocess.TimeoutExpired:
            # terminate_and_reap kills and reaps the child whatever the outcome.
            self.assertEqual(terminate_and_reap(child), -signal.SIGTERM)

    def test_05_native_per_instance_reset_and_merge(self) -> None:
        executable = self.build("coverage source.sv", main="coverage.cpp", coverage=True)
        for name in ("first.dat", "second.dat"):
            run([executable, f"+verilator+coverage+file+{name}"], self.work, timeout=_HANG_S)
        self.assertTrue(all(count == 0 for count in records(self.work / "zero.dat").values()))
        first = records(self.work / "first.dat")
        second = records(self.work / "second.dat")
        self.assertEqual(first, second)
        self.assertIn(0, first.values())
        self.assertTrue(any(first.values()))
        points = [(metadata(key), count) for key, count in first.items()]
        types = {point.get("t") for point, _ in points}
        self.assertTrue({"line", "branch", "expr", "toggle", "user"} <= types, types)
        self.assertFalse({"fsm_state", "fsm_arc", "covergroup"} & types)
        assert_per_instance(first)
        properties = [(point["h"], count) for point, count in points if point.get("t") == "user"]
        self.assertTrue(any("same_a" in h and count > 0 for h, count in properties), properties)
        self.assertTrue(any("same_b" in h and count == 0 for h, count in properties), properties)
        self.assertTrue(any("coverage source.sv" in point.get("f", "") for point, _ in points))
        toggles = [point for point, _ in points if point.get("t") == "toggle"]
        comments = {point.get("o", "") for point in toggles}
        self.assertTrue(any("0->1" in comment for comment in comments), comments)
        self.assertTrue(any("1->0" in comment for comment in comments), comments)
        run(["verilator_coverage", "--write", "merged.dat", "first.dat", "second.dat"], self.work)
        expected = Counter(first)
        expected.update(second)
        self.assertEqual(records(self.work / "merged.dat"), dict(expected))
        for report in ("summary", "hier"):
            output = run(["verilator_coverage", "--report", report, "merged.dat"], self.work)
            self.assertTrue(output.stdout.strip())
        # Original files retain per-test incidence after native aggregation.
        self.assertEqual(records(self.work / "first.dat"), first)

    def test_07_generated_per_instance(self) -> None:
        executable = self.build(
            "coverage source.sv", "generated_coverage.sv", top="harness", coverage=True
        )
        run([executable, "+verilator+coverage+file+generated.dat"], self.work, timeout=_HANG_S)
        points = records(self.work / "generated.dat")
        assert_per_instance(points)

    def test_06_cocotb_seed_and_native_destination(self) -> None:
        logs = []
        for index in (1, 2):
            output = run(
                [
                    sys.executable,
                    str(FIXTURES / "cocotb_driver.py"),
                    f"cocotb-{index}.dat",
                    f"results-{index}.xml",
                ],
                self.work,
            )
            result = ET.parse(self.work / f"results-{index}.xml").getroot()
            self.assertEqual(len(result.findall(".//testcase")), 1)
            self.assertEqual(result.findall(".//failure"), [])
            self.assertEqual(result.findall(".//error"), [])
            points = records(self.work / f"cocotb-{index}.dat")
            assert_per_instance(points)
            logs.append(re.search(r"RANDOM=\[[^\n]+", output.stdout).group())
        self.assertEqual(*logs)
        self.assertEqual(records(self.work / "cocotb-1.dat"), records(self.work / "cocotb-2.dat"))
        self.assertFalse((self.work / "coverage.dat").exists())

    def test_08_production_flow_verdicts(self) -> None:
        run(
            [
                sys.executable,
                str(Path(__file__).with_name("verilator_flow_acceptance.py")),
                "--work-dir",
                str(self.work / "flows"),
            ],
            self.work,
            timeout=30 * hang_guard_s(),
        )


def _run_test_method(name: str) -> tuple[str, unittest.TestResult]:
    suite = unittest.TestSuite([Acceptance(name)])
    result = unittest.TestResult()
    suite.run(result)
    return name, result


def _format_result_failures(name: str, result: unittest.TestResult) -> list[str]:
    entries = [f"{test}:\n{tb}" for test, tb in (*result.failures, *result.errors)]
    if not entries and not result.wasSuccessful():
        entries.append(
            f"{name}: unsuccessful test result (unexpected successes={result.unexpectedSuccesses})"
        )
    return entries


def _run_parallel_acceptance() -> int:
    loader = unittest.TestLoader()
    names = sorted(loader.getTestCaseNames(Acceptance))
    if not names:
        print("No Verilator acceptance tests discovered", file=sys.stderr)
        return 1
    # Run identity check first, then execute remaining independent tests concurrently.
    ordered = [name for name in names if name != "test_00_identity"]
    failures: list[str] = []
    for name in [n for n in names if n == "test_00_identity"]:
        _, result = _run_test_method(name)
        if not result.wasSuccessful():
            failures.extend(_format_result_failures(name, result))
            print("\n".join(failures), file=sys.stderr)
            return 1
        print(f"{name} ... ok", flush=True)
    workers = min(4, len(ordered), os.cpu_count() or 2)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        future_map = {pool.submit(_run_test_method, name): name for name in ordered}
        for future in as_completed(future_map):
            name, result = future.result()
            if result.wasSuccessful():
                print(f"{name} ... ok", flush=True)
            else:
                print(f"{name} ... FAIL", file=sys.stderr, flush=True)
                failures.extend(_format_result_failures(name, result))
    if failures:
        print("\n".join(failures), file=sys.stderr)
        return 1
    print(f"Ran {len(names)} tests OK", flush=True)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True)
    args = parser.parse_args()
    WORK = args.work_dir.resolve()
    raise SystemExit(_run_parallel_acceptance())
