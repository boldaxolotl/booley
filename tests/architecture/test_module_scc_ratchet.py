"""Ratchet on module-level strongly connected components (import cycles) in ``src/booley``.

The approved baseline records the existing multi-module import cycles on ``main``
and may only shrink as cycles are broken.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.architecture import contract as contract_module
from tests.architecture import import_graph

_SOURCE_ROOT = Path(__file__).parents[2] / "src" / "booley"

APPROVED_MODULE_SCCS: tuple[frozenset[str], ...] = (
    frozenset(("booley.bwave.cli", "booley.bwave.gui_view", "booley.bwave.sessions")),
    frozenset(("booley.config.agent", "booley.config.agent_app")),
    frozenset(("booley.config.jobs", "booley.config.retired")),
    frozenset(
        (
            "booley.core.atomic_files",
            "booley.core.booley_layout",
            "booley.core.directories",
            "booley.core.private_store",
        )
    ),
    frozenset(
        (
            "booley.flows.base",
            "booley.flows.builtin_cli",
            "booley.flows.endpoint_admission",
            "booley.flows.endpoint_cli",
            "booley.flows.endpoint_context",
            "booley.flows.endpoint_reporting",
            "booley.flows.endpoint_session",
            "booley.flows.endpoint_state",
            "booley.flows.prepared_invocation",
        )
    ),
    frozenset(("booley.flows.mutation.flow", "booley.flows.mutation.memory_claims")),
    frozenset(("booley.flows.sim.config", "booley.flows.sim.record.own_run_directory")),
    frozenset(("booley.flows.sim.coverage_invocation", "booley.flows.sim.coverage_provenance")),
    frozenset(
        (
            "booley.flows.sim.coverage_reference",
            "booley.flows.sim.record",
            "booley.flows.sim.record.coordinator",
            "booley.flows.sim.record.inspection",
            "booley.flows.sim.record.manifest_view",
            "booley.flows.sim.record.outcome_view",
            "booley.flows.sim.record.pre_sim_evidence",
            "booley.flows.sim.record.store",
        )
    ),
    frozenset(
        (
            "booley.flows.sim.flow",
            "booley.flows.sim.flow_resume",
            "booley.flows.sim.record_invocation",
        )
    ),
    frozenset(("booley.flows.sim.record.codec", "booley.flows.sim.record.model")),
    frozenset(("booley.flows.synth.backends.pipeline", "booley.flows.synth.backends.yosys.core")),
    frozenset(("booley.flows.synth.flow", "booley.flows.synth.implementation_report")),
    frozenset(
        (
            "booley.harness.booley",
            "booley.harness.checkout_flow",
            "booley.harness.dashboard.launch",
            "booley.harness.dashboard.model",
            "booley.harness.dashboard.review",
            "booley.harness.dashboard.run_form",
            "booley.harness.dashboard.specialist_form",
            "booley.harness.dashboard.web",
            "booley.harness.dashboard.web_job_report",
            "booley.harness.dashboard.web_run",
            "booley.harness.dashboard.web_snapshot",
            "booley.harness.dashboard.web_waveform",
            "booley.harness.measure_children",
            "booley.harness.measure_command",
            "booley.harness.review_command",
            "booley.harness.review_verify",
            "booley.harness.standalone_worker",
        )
    ),
    frozenset(("booley.mcp.application", "booley.mcp.live_catalog")),
    frozenset(("booley.mcp.endpoint_config", "booley.mcp.registry")),
    frozenset(
        (
            "booley.runtime._claude_backend",
            "booley.runtime._codex_backend",
            "booley.runtime._codex_transcript_md",
            "booley.runtime.agent",
            "booley.runtime.agent_backend",
            "booley.runtime.agent_config",
        )
    ),
    frozenset(("booley.runtime.auth_token", "booley.runtime.incontainer_setup")),
    frozenset(("booley.runtime.build_stamp", "booley.runtime.image_build_contracts")),
    frozenset(
        (
            "booley.runtime.runtime_attachment",
            "booley.runtime.sandbox_up",
            "booley.runtime.session_admission",
            "booley.runtime.session_runtime",
        )
    ),
)


def test_production_module_sccs_match_approved_baseline() -> None:
    dependencies = import_graph.analyze_imports(_SOURCE_ROOT)
    problems = contract_module.evaluate_module_sccs(dependencies, APPROVED_MODULE_SCCS)

    assert not problems, (
        "Production module-level SCCs drifted from APPROVED_MODULE_SCCS in "
        "tests/architecture/test_module_scc_ratchet.py:\n"
        + contract_module.format_problems(problems)
    )


def _dep(source: str, target: str, *, line: int = 1) -> import_graph.Dependency:
    return import_graph.Dependency(source, target, Path("seed.py"), line, 0)


def _cycle(*modules: str) -> tuple[import_graph.Dependency, ...]:
    return tuple(
        _dep(source, modules[(index + 1) % len(modules)], line=index + 1)
        for index, source in enumerate(modules)
    )


_A = "booley.pkg.a"
_B = "booley.pkg.b"
_C = "booley.pkg.c"
_D = "booley.pkg.d"


@pytest.mark.parametrize(
    ("dependencies", "approved", "expected_kinds", "expected_fragments", "forbidden_fragments"),
    [
        (_cycle(_A, _B), (frozenset((_A, _B)),), [], (), ()),
        (
            (*_cycle(_A, _B), *_cycle(_C, _D)),
            (frozenset((_A, _B)),),
            ["module-scc"],
            (
                "new module-level import cycle: booley.pkg.c, booley.pkg.d",
                "seed.py:1:1: booley.pkg.c -> booley.pkg.d",
                "seed.py:2:1: booley.pkg.d -> booley.pkg.c",
            ),
            ("booley.pkg.a -> booley.pkg.b", "tighten"),
        ),
        (
            (*_cycle(_A, _B), _dep(_B, _C, line=3), _dep(_C, _A, line=4)),
            (frozenset((_A, _B)),),
            ["module-scc"],
            (
                "approved module-level import cycle grew (added booley.pkg.c)",
                "current cycle: booley.pkg.a, booley.pkg.b, booley.pkg.c",
                "seed.py:3:1: booley.pkg.b -> booley.pkg.c",
                "seed.py:4:1: booley.pkg.c -> booley.pkg.a",
            ),
            ("booley.pkg.a -> booley.pkg.b", "tighten"),
        ),
        (
            (*_cycle(_A, _B), *_cycle(_C, _D), _dep(_B, _C, line=5), _dep(_D, _A, line=6)),
            (frozenset((_A, _B)), frozenset((_C, _D))),
            ["module-scc"],
            (
                "approved module-level import cycles merged: "
                "booley.pkg.a, booley.pkg.b, booley.pkg.c, booley.pkg.d",
                "seed.py:5:1: booley.pkg.b -> booley.pkg.c",
                "seed.py:6:1: booley.pkg.d -> booley.pkg.a",
            ),
            ("booley.pkg.a -> booley.pkg.b", "tighten"),
        ),
        (
            _cycle(_A, _B),
            (frozenset((_A, _B, _C)),),
            ["module-scc"],
            (
                "approved module-level import cycle shrunk; tighten the approved module SCC baseline",
                "(booley.pkg.a, booley.pkg.b, booley.pkg.c)",
                "(booley.pkg.a, booley.pkg.b)",
            ),
            (),
        ),
        (
            (*_cycle(_A, _B), *_cycle(_C, _D)),
            (frozenset((_A, _B, _C, _D)),),
            ["module-scc"],
            (
                "approved module-level import cycle shrunk; tighten the approved module SCC baseline",
                "(booley.pkg.a, booley.pkg.b, booley.pkg.c, booley.pkg.d)",
                "(booley.pkg.a, booley.pkg.b)",
                "(booley.pkg.c, booley.pkg.d)",
            ),
            (),
        ),
        (
            (_dep(_A, _B),),
            (frozenset((_A, _B)),),
            ["module-scc"],
            (
                "approved module-level import cycle eliminated; "
                "tighten the approved module SCC baseline "
                "by removing (booley.pkg.a, booley.pkg.b)",
            ),
            (),
        ),
        (
            _cycle(_A, _B, _D),
            (frozenset((_A, _B, _C)),),
            ["module-scc"],
            (
                "approved module-level import cycle grew (added booley.pkg.d)",
                "current cycle: booley.pkg.a, booley.pkg.b, booley.pkg.d",
            ),
            ("tighten",),
        ),
        (
            (),
            (frozenset((_A,)), frozenset((_B, _C)), frozenset((_B, _C)), frozenset((_C, _D))),
            ["metadata", "metadata", "metadata"],
            ("fewer than 2 modules", "duplicate", "overlap"),
            (),
        ),
    ],
    ids=[
        "exact-match",
        "new-cycle",
        "enlarged-cycle",
        "merged-cycles",
        "shrunk-cycle",
        "split-cycle",
        "eliminated-cycle",
        "swapped-member",
        "invalid-baseline",
    ],
)
def test_module_scc_ratchet_detector(
    dependencies: tuple[import_graph.Dependency, ...],
    approved: tuple[frozenset[str], ...],
    expected_kinds: list[str],
    expected_fragments: tuple[str, ...],
    forbidden_fragments: tuple[str, ...],
) -> None:
    problems = contract_module.evaluate_module_sccs(dependencies, approved)
    rendered = contract_module.format_problems(problems)

    assert [problem.kind for problem in problems] == expected_kinds
    for fragment in expected_fragments:
        assert fragment in rendered
    for fragment in forbidden_fragments:
        assert fragment not in rendered


def test_module_scc_ratchet_catches_deferred_and_type_checking_cycles(tmp_path: Path) -> None:
    root = tmp_path / "booley"
    pkg = root / "pkg"
    pkg.mkdir(parents=True)
    (root / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (pkg / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    a_path = pkg / "a.py"
    b_path = pkg / "b.py"
    a_path.write_text(
        "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    import booley.pkg.b\n",
        encoding="utf-8",
        newline="\n",
    )
    b_path.write_text(
        "def load() -> object:\n    import booley.pkg.a\n\n    return booley.pkg.a\n",
        encoding="utf-8",
        newline="\n",
    )

    dependencies = import_graph.analyze_imports(root)
    problems = contract_module.evaluate_module_sccs(dependencies, ())
    rendered = contract_module.format_problems(problems)

    assert [problem.kind for problem in problems] == ["module-scc"]
    assert "new module-level import cycle: booley.pkg.a, booley.pkg.b" in rendered
    assert f"- {a_path.resolve()}:4:5: booley.pkg.a -> booley.pkg.b" in rendered
    assert f"- {b_path.resolve()}:2:5: booley.pkg.b -> booley.pkg.a" in rendered
