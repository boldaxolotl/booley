"""CLI argument adapter for the sim Flow."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from booley.flows.cli_arguments import BuiltinArguments
from booley.flows.cli_help import HelpGroup, HelpOption, SurfaceHelp
from booley.flows.test_runs import MAX_SEED, TestRunNameError, parse_seed_request

from .mode import SimulationMode, parse_simulation_mode


def parse_seed_argument(value: str) -> int | str:
    """argparse type of ``--seed``: a seed in range, or ``random``."""
    try:
        return parse_seed_request(value)
    except TestRunNameError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


class SimArguments(BuiltinArguments):
    help_groups = (
        HelpGroup(
            "Simulation options",
            (
                HelpOption(
                    "coverage",
                    "Default: off for new Simulation Records; resume restores the manifest's coverage policy and rejects this flag.",
                ),
                HelpOption(
                    "no_waivers",
                    "When omitted, approved waivers apply on new coverage-collecting Simulation Records; resume restores the manifest's waiver policy and rejects this flag.",
                ),
                HelpOption(
                    "mode",
                    "When omitted, use simulate for new Simulation Records; on resume omission is required because the manifest owns the workload.",
                ),
                HelpOption(
                    "test",
                    "When omitted, use the configured suite and skip policy; on resume the manifest owns test selection. Cannot combine with --tests-file or --resume-from.",
                ),
                HelpOption(
                    "seed",
                    "When omitted, each Test Run uses the seed its --test names, else the Target's Default Seed. Cannot combine with a --test that names a seed, or with --resume-from.",
                ),
                HelpOption(
                    "tests_file",
                    "When omitted, use --test or the configured suite and skip policy. Cannot combine with --test or --resume-from.",
                ),
                HelpOption(
                    "resume_from",
                    "When omitted, start a new Simulation Record; resumes ordinary, Cocotb, and coverage Simulation Records from unfinished work items.",
                ),
                HelpOption(
                    "trace",
                    "Default: off for new Simulation Records; resume restores the manifest's trace policy and rejects this flag.",
                ),
                HelpOption("no_kill", "When omitted, zombie process cleanup is enabled."),
            ),
        ),
    )

    @staticmethod
    def _add_test_run_args(parser: Any) -> None:
        """What to run: Test Run selectors, the seed, and a selector file."""
        parser.add_argument(
            "--test",
            action="append",
            default=None,
            metavar="TEST_RUN",
            help=SurfaceHelp(
                "Select Test Runs: test, test+variant, test@seed, test+variant@seed, or "
                "test[+variant]@xN for N drawn seeds; a bare test means its default Test "
                "Variant (coverage: deterministic sorted order; plain: input order; "
                "CLI: repeat; MCP: array)",
                cli=(
                    "Run only the named Test Runs: test, test+variant, test@seed, "
                    "test+variant@seed, or test[+variant]@xN for N drawn seeds; a bare test "
                    "means its default Test Variant; repeat the flag for more. With --coverage "
                    "the report lists them in sorted order, otherwise in the order given"
                ),
            ),
        )
        parser.add_argument(
            "--seed",
            type=parse_seed_argument,
            default=None,
            metavar="{N,random}",
            help=f"Seed for every selected Test Run (1..{MAX_SEED}), or 'random' to draw "
            "one seed per Test Run",
        )
        parser.add_argument(
            "--tests-file",
            type=Path,
            default=None,
            help="Read Test Run selectors from PATH, one per line; blanks and # comments ignored",
        )

    @staticmethod
    def add_args(parser: Any) -> None:
        # tb_top is omitted from the CLI surface: a sim Target's `toplevel` IS
        # its TB top, so it comes from the resolved Target (tb_top_for_target),
        # not a per-call arg.
        parser.add_argument(
            "--coverage",
            "--cov",
            action="store_true",
            help="Collect a native Verilator Coverage Record for each selected Target",
        )
        parser.add_argument(
            "--no-waivers",
            action="store_true",
            help="With --coverage, report raw coverage without applying approved waivers",
        )
        SimArguments._add_elaboration_args(parser)
        SimArguments._add_test_run_args(parser)
        parser.add_argument(
            "--resume-from",
            type=Path,
            default=None,
            metavar="SIMULATION_JSON",
            help="Resume one exact Simulation Record simulation.json",
        )
        SimArguments._add_run_control_args(parser)

    @staticmethod
    def _add_elaboration_args(parser: Any) -> None:
        """Add the canonical execution mode."""
        parser.add_argument(
            "--mode",
            type=parse_simulation_mode,
            choices=list(SimulationMode),
            default=None,
            metavar="{simulate,elab-only,elab-only-standalone}",
            help="Execution mode: run tests, elaborate only, or elaborate then "
            "perform the standalone module sweep",
        )

    @staticmethod
    def _add_run_control_args(parser: Any) -> None:
        """Add run-stage tracing, reporting, cleanup, and timeout controls."""
        parser.add_argument(
            "--trace",
            action="store_true",
            help="Enable waveform trace (debugging only — do not use for pass/fail checks)",
        )
        # --trace-scope is omitted from the CLI surface: a --trace build traces
        # the full hierarchy at a fixed depth, so there is no per-call scope
        # knob. Scoping, when a specialist needs it, lives on the specialist's
        # own surface, not the built-in simulate one.
        parser.add_argument("--no-kill", action="store_true", help="Skip zombie process cleanup")
