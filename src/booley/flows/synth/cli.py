"""CLI argument adapter for the synth Flow."""

from __future__ import annotations

import argparse
import logging

from booley.flows.cli_arguments import BuiltinArguments
from booley.flows.cli_help import BASELINE_HELP, EXPERT_GUIDANCE, PPA_HELP, HelpGroup, HelpOption
from booley.flows.synth.backends.configure import FRONTEND_CHOICES
from booley.flows.synth.ppa_config import add_ppa_arguments

logger = logging.getLogger(__name__)


class SynthArguments(BuiltinArguments):
    help_groups = (
        HelpGroup("Common", (BASELINE_HELP,)),
        HelpGroup(
            "Synthesis options",
            (
                HelpOption(
                    "flatten",
                    "When omitted, use Target flow_options.flatten and backend defaults.",
                    "Enable or disable hierarchy flattening before tech-mapping; overrides the selected Target",
                    ("--flatten", "--no-flatten"),
                ),
                HelpOption(
                    "frontend",
                    "When omitted, use Target flow_options.frontend, else sv2v.",
                    "RTL frontend: 'sv2v' (transpile + read_verilog) or 'slang' "
                    "(native Yosys read_slang, requires the Yosys>=0.67 sandbox image); "
                    "overrides the selected Target's flow_options.frontend",
                ),
                PPA_HELP,
                HelpOption(
                    "no_cache",
                    "When omitted, reuse the stored OpenROAD result when every OpenROAD input matches, "
                    "and reuse a matching stored Measurement Run for --baseline.",
                ),
            ),
        ),
        HelpGroup(
            "Expert: ABC",
            (
                HelpOption(
                    "abc_recipe",
                    "When omitted, use Target flow_options / selected profile/backend defaults. Cannot combine with --abc-script.",
                ),
                HelpOption(
                    "abc_script",
                    "When omitted, use Target flow_options / selected profile/backend defaults. Cannot combine with --abc-recipe.",
                ),
                HelpOption(
                    "generic_abc_before_mapping",
                    "When omitted, use Target flow_options / selected profile/backend defaults.",
                    "Enable or disable generic ABC before technology mapping; overrides configured behavior",
                    ("--generic-abc-before-mapping", "--no-generic-abc-before-mapping"),
                ),
                HelpOption(
                    "abc_delay_ps",
                    "When omitted, use Target flow_options / selected profile/backend defaults.",
                ),
            ),
            EXPERT_GUIDANCE,
        ),
        HelpGroup(
            "Expert: OpenROAD",
            (
                HelpOption(
                    "utilization_pct",
                    "When omitted, use Target flow_options / selected profile/backend defaults.",
                ),
                HelpOption(
                    "placement_density",
                    "When omitted, use Target flow_options / selected profile/backend defaults.",
                ),
                HelpOption(
                    "repair_setup",
                    "When omitted, use Target flow_options / selected profile/backend defaults.",
                    "Enable or disable setup timing repair; overrides configured behavior",
                    ("--repair-setup", "--no-repair-setup"),
                ),
                HelpOption(
                    "repair_hold",
                    "When omitted, use Target flow_options / selected profile/backend defaults.",
                    "Enable or disable hold timing repair; overrides configured behavior",
                    ("--repair-hold", "--no-repair-hold"),
                ),
                HelpOption(
                    "gate_cloning",
                    "When omitted, use Target flow_options / selected profile/backend defaults.",
                    "Enable or disable gate cloning; overrides configured behavior",
                    ("--gate-cloning", "--no-gate-cloning"),
                ),
                HelpOption(
                    "setup_margin_ns",
                    "When omitted, use Target flow_options / selected profile/backend defaults.",
                ),
                HelpOption(
                    "repair_tns_percent",
                    "When omitted, use Target flow_options / selected profile/backend defaults.",
                ),
            ),
            EXPERT_GUIDANCE,
        ),
    )

    @staticmethod
    def add_args(parser: argparse.ArgumentParser, features: frozenset[str]) -> None:  # noqa: ARG004 — implements BuiltinArguments.add_args
        parser.add_argument(
            "--baseline", default=None, help="Baseline git ref (SHA/branch/tag) for comparison"
        )
        # ADR 0029 decision 7: flatten is an A/B experiment toggle, so it lives
        # on the Flow CLI. Tri-state: unset (None) means "use the selected
        # Target's flow_options.flatten"; the explicit flag
        # wins over it. --no-flatten shares the dest so the two are exclusive.
        parser.add_argument(
            "--flatten",
            dest="flatten",
            action="store_true",
            default=None,
            help="Flatten the hierarchy before tech-mapping (overrides the "
            "selected Target's flow_options.flatten).",
        )
        parser.add_argument(
            "--no-flatten",
            dest="flatten",
            action="store_false",
            default=None,
            help="Preserve hierarchy through synthesis (overrides the selected Target).",
        )
        # RTL frontend A/B toggle (like --flatten): sv2v transpile vs Yosys
        # 0.67 native read_slang. Tri-state — unset (None) uses the selected
        # Target's flow_options.frontend (else sv2v).
        parser.add_argument(
            "--frontend",
            choices=list(FRONTEND_CHOICES),
            default=None,
            help="RTL frontend: 'sv2v' (transpile + read_verilog) or 'slang' "
            "(native Yosys read_slang, requires the Yosys>=0.67 sandbox image). "
            "Overrides the selected Target's flow_options.frontend (default sv2v).",
        )
        parser.add_argument(
            "--no-cache",
            dest="no_cache",
            action="store_true",
            help="Run OpenROAD even when its inputs match the last run of this Target, "
            "and replace the stored OpenROAD result.",
        )
        add_ppa_arguments(parser)
