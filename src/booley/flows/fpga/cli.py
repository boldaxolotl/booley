"""CLI argument adapter for the fpga Flow."""

from __future__ import annotations

import argparse
import logging

from booley.flows import flow_inputs
from booley.flows.cli_arguments import BuiltinArguments
from booley.flows.cli_help import BASELINE_HELP, HelpGroup, HelpOption
from booley.flows.implementation_profiles import PPA_PROFILE_CHOICES

logger = logging.getLogger(__name__)


class FpgaArguments(BuiltinArguments):
    help_groups = (
        HelpGroup("Common", (BASELINE_HELP,)),
        HelpGroup(
            "FPGA options",
            (
                HelpOption("no_cache", "When omitted, reuse compatible implementation results."),
                HelpOption(
                    "ppa_profile",
                    "When omitted, use Target flow_options.ppa_profile, else balanced.",
                ),
            ),
        ),
    )

    @staticmethod
    def add_args(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--baseline",
            default=None,
            help=flow_inputs.field_help(flow_inputs.FpgaInput, "baseline"),
        )
        parser.add_argument(
            "--no-cache",
            action="store_true",
            help=flow_inputs.field_help(flow_inputs.FpgaInput, "no_cache"),
        )
        parser.add_argument(
            "--ppa-profile",
            choices=PPA_PROFILE_CHOICES,
            default=None,
            help=flow_inputs.field_help(flow_inputs.FpgaInput, "ppa_profile"),
        )
