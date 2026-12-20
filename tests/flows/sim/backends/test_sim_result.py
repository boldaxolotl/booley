"""Unit tests for sim_result.py — shared simulation output parsing."""

import json

import pytest

import booley.flows.sim.result as sr

# ---------------------------------------------------------------------------
# parse_sim_verdict
# ---------------------------------------------------------------------------


class TestParseSimVerdict:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("[SIM_RESULT] PASSED", True),
            ("[SIM_RESULT] FAILED", False),
            ("[SIM_RESULT] FAILED\n[SIM_RESULT] PASSED", False),
            ("[SIM_RESULT] PASSED\nFAILED 1/3 tests", True),
            # Fatal is handled by count_sva_errors; legacy sentinels are indeterminate.
            ("Fatal: some error", None),
            ("Success! PASSED Success!", None),
            ("Error! FAILED Error!", None),
            ("FAILED 2/5 tests", None),
            ("simulation completed successfully", None),
            ("", None),
            # Regression (22b4dcc, 2fe716c): the verdict survives output far past
            # the old 200-line tail cap (e.g. Verilator lint warnings on stderr).
            ("[SIM_RESULT] PASSED\n" + "\n".join(f"warning {i}" for i in range(5000)), True),
            ("[SIM_RESULT] FAILED\n" + "\n".join(f"info {i}" for i in range(5000)), False),
        ],
        ids=[
            "passed",
            "failed",
            "failed-wins",
            "passed-beats-bare-failed",
            "fatal",
            "legacy-passed",
            "legacy-failed",
            "bare-failed",
            "clean",
            "empty",
            "passed-long-noise",
            "failed-long-noise",
        ],
    )
    def test_sentinel_verdict(self, text, expected):
        assert sr.parse_sim_verdict(text) is expected

    def test_custom_pass_sentinel(self):
        """A project's own PASS wording is honored when configured."""
        out = "running...\nALL TESTS PASSED.\n"
        # Default markers absent -> None; configured sentinel -> True.
        assert sr.parse_sim_verdict(out) is None
        assert sr.parse_sim_verdict(out, pass_sentinels=["ALL TESTS PASSED."]) is True

    def test_custom_fail_sentinel_wins(self):
        """Fail sentinel beats pass sentinel on the same output (fail-safe)."""
        out = "ALL TESTS PASSED.\nERROR!\n"
        assert (
            sr.parse_sim_verdict(
                out, pass_sentinels=["ALL TESTS PASSED."], fail_sentinels=["ERROR!"]
            )
            is False
        )

    def test_explicit_tail_still_caps_scan(self):
        # Opt-in tail cap is preserved for callers that genuinely want it.
        out = "[SIM_RESULT] PASSED\n" + "\n".join(f"line {i}" for i in range(300))
        assert sr.parse_sim_verdict(out, tail_lines=200) is None
        assert sr.parse_sim_verdict(out) is True

    def test_custom_sentinels_disable_builtin_markers(self):
        """When custom PASS sentinels are set, the built-in marker no longer counts."""
        assert (
            sr.parse_sim_verdict("[SIM_RESULT] PASSED", pass_sentinels=["ALL TESTS PASSED."])
            is None
        )


# ---------------------------------------------------------------------------
# count_sva_errors
# ---------------------------------------------------------------------------


class TestCountSvaErrors:
    @pytest.mark.parametrize(
        ("text", "count"),
        [
            ("All tests passed", 0),
            ("$error at time 100", 1),
            ("] Error: mismatch", 1),
            ("$fatal triggered", 1),
            ("Fatal: simulation aborted", 1),
            ("$error at 100\n] Error: x\nFatal: abort\n$fatal end", 4),
            ("ERROR: assertion failed at t=100", 1),
            # The Icarus pattern anchors at the line start.
            ("some ERROR: not at start", 0),
        ],
    )
    def test_counts(self, text, count):
        assert sr.count_sva_errors(text) == count


# ---------------------------------------------------------------------------
# extract_vrfc_warnings
# ---------------------------------------------------------------------------


class TestExtractVrfcWarnings:
    def test_no_warnings(self):
        assert sr.extract_vrfc_warnings("clean output\nno issues") == []

    def test_multiple_warnings(self):
        lines = ["WARNING: [VRFC 10-3380] issue A", "WARNING: [VRFC 10-3380] issue B"]
        output = "header\n" + "\n".join(lines) + "\nfooter"
        assert sr.extract_vrfc_warnings(output) == lines


# ---------------------------------------------------------------------------
# format_summary
# ---------------------------------------------------------------------------


def _summary_payload(line: str) -> dict:
    """The JSON object ``format_summary`` put after the ``[SIM_SUMMARY]`` prefix."""
    assert line.startswith(sr.SIM_SUMMARY_PREFIX)
    return json.loads(line[len(sr.SIM_SUMMARY_PREFIX) :])


class TestFormatSummary:
    def test_passed_basic(self):
        payload = _summary_payload(sr.format_summary(True))
        assert payload["passed"] is True
        assert payload["sva_errors"] == 0
        assert "vrfc_warnings" not in payload
        assert "inconclusive" not in payload

    def test_failed_with_sva(self):
        payload = _summary_payload(sr.format_summary(False, sva_errors=3))
        assert payload["passed"] is False
        assert payload["sva_errors"] == 3

    def test_with_vrfc_warnings(self):
        warnings = ["WARNING: [VRFC 10-3380] issue A"]
        payload = _summary_payload(sr.format_summary(True, vrfc_warnings=warnings))
        assert payload["vrfc_warnings"] == warnings

    def test_inconclusive_flag(self):
        payload = _summary_payload(sr.format_summary(False, inconclusive=True))
        assert payload["passed"] is False
        assert payload["inconclusive"] is True


class TestHarnessInfraLines:
    """F-30: Booley's own ERROR: markers are not DUT assertion failures."""

    @pytest.mark.parametrize(
        ("output", "reason"),
        [
            (
                f"ERROR: no Vtop binary\n{sr.format_infra_error('no Vtop binary')}\n",
                "no Vtop binary",
            ),
            # A marker with an empty reason is still a marker.
            ("[SIM_INFRA_ERROR]\n", ""),
            ("ERROR: reference mismatch at vector 12\n", None),
        ],
        ids=["reason", "empty-reason", "no-marker"],
    )
    def test_infra_error_reason_reads_back_the_marker(self, output, reason):
        assert sr.infra_error_reason(output) == reason

    @pytest.mark.parametrize(
        "line",
        [
            "ERROR: Verilator elaboration failed (rc=2)",
            "ERROR: iverilog compilation failed (rc=1)",
            "ERROR: Verilator executable Vfpu not found in build/",
            "ERROR: Verilator simulation timed out (900s)",
            "ERROR: missing $readmemh memory-init file — foo",
            "simulation killed: run directory /work grew by 1 bytes",
            "simulation aborted: run directory /work grew by 1 bytes",
            "TRACE_OK: /work/trace.fst",
            # Every spelling the harness itself emits (elaboration-failure markers
            # and the run halves' own messages) stays infra.
            "ERROR: Verilator elaboration timed out (600s)",
            "ERROR: iverilog compilation timed out (600s)",
            "ERROR: cocotb simulation timed out (600s)",
            "ERROR: iverilog simulation timed out (900s) — last output 12s ago",
            # Supported raw $readmem open failures are not SVA.
            "ERROR: $readmemh: Cannot open memory.hex",
            "ERROR: $readmemb: unable to open image.bin",
            "ERROR: $readmemh: can't open vectors.hex",
            "ERROR: $readmemb: could not open boot.bin",
        ],
    )
    def test_harness_markers_are_infra_and_not_counted(self, line):
        assert sr.is_harness_infra_line(line) is True
        assert sr.count_sva_errors(line + "\n") == 0

    @pytest.mark.parametrize(
        "line",
        [
            "ERROR: reference mismatch at vector 12",
            # A TB reporting a DUT-internal error in harness-shaped prose. The
            # `\w+` spelling of the EDA-tool name swallowed all of these, dropping
            # them from the SVA count: a TB that then exits 0 goes from FAIL to
            # INCONCLUSIVE, false-PASS-adjacent.
            "ERROR: DUT compilation failed at time 100",
            "ERROR: memory elaboration failed in bank 3",
            "ERROR: fetch simulation timed out waiting for grant",
            "ERROR: alu executable path not found",
            "ERROR: simulation aborted: watchdog expired",
            "ERROR: simulation aborted: run directory /work grew by 1 bytes",
            "ERROR: memory controller can't open grant window",
            "ERROR: DUT could not open transaction after reset",
        ],
    )
    def test_testbench_errors_are_counted_not_infra(self, line):
        assert sr.is_harness_infra_line(line) is False
        assert sr.count_sva_errors(line + "\n") == 1

    @pytest.mark.parametrize("tool", ["Verilator", "iverilog", "cocotb"])
    def test_has_simulation_timeout_finds_the_run_halfs_own_line(self, tool):
        output = f"[sim] start\nERROR: {tool} simulation timed out (25s)\n"
        assert sr.has_simulation_timeout(output) is True

    @pytest.mark.parametrize(
        "output",
        [
            "ERROR: fetch simulation timed out waiting for grant\n",
            "$display: ERROR: Verilator simulation timed out (the TB says so inline)",
            "ERROR: Verilator elaboration timed out (600s)\n",
            "",
        ],
    )
    def test_has_simulation_timeout_ignores_testbench_prose(self, output):
        assert sr.has_simulation_timeout(output) is False
