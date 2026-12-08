from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from tests.architecture import contract as contract_module
from tests.architecture import import_graph
from tests.architecture.contract import (
    ArchitectureContract,
    CompositionPermission,
    DirectionRule,
    LegacyWaiver,
    ModuleSelector,
    evaluate_contract,
    format_problems,
)
from tests.architecture.import_graph import Dependency


def test_selectors_distinguish_exact_prefix_and_direct_package_files() -> None:
    exact = ModuleSelector.exact("booley.flows")
    prefix = ModuleSelector.prefix("booley.flows")
    package_files = ModuleSelector.package_files("booley.flows")

    assert exact.matches("booley.flows")
    assert not exact.matches("booley.flows.policy")
    assert prefix.matches("booley.flows")
    assert prefix.matches("booley.flows.sim.flow")
    assert not prefix.matches("booley.flow")
    assert package_files.matches("booley.flows", Path("flows/__init__.py"))
    assert package_files.matches("booley.flows.policy", Path("flows/policy.py"))
    assert not package_files.matches("booley.flows.sim", Path("flows/sim/__init__.py"))
    assert not package_files.matches("booley.flows.sim.flow", Path("flows/sim/flow.py"))


def test_exact_permission_allows_only_its_named_edge() -> None:
    rule = _rule("D1", "booley.policy", "booley.presentation")
    contract = ArchitectureContract(
        rules=(rule,),
        permissions=(
            CompositionPermission(
                identifier="C1",
                rule="D1",
                source="booley.policy.entry",
                target="booley.presentation.cli",
                reason="The executable entry point composes the CLI.",
            ),
        ),
    )
    dependencies = (
        _dependency("booley.policy.entry", "booley.presentation.cli", line=3),
        _dependency("booley.policy.entry", "booley.presentation.view", line=4),
    )

    problems = evaluate_contract(dependencies, contract)

    assert len(problems) == 1
    assert problems[0].kind == "direction"
    assert problems[0].rule == "D1"
    assert problems[0].dependency == dependencies[1]
    rendered = format_problems(problems)
    assert "seed.py:4:1" in rendered
    assert "booley.policy.entry -> booley.presentation.view violates D1" in rendered
    assert "C1 allows only booley.policy.entry -> booley.presentation.cli" in rendered


def test_exact_live_waiver_suppresses_its_rule_violation() -> None:
    dependency = _dependency("booley.policy.legacy", "booley.presentation.view")
    contract = ArchitectureContract(
        rules=(_rule("D1", "booley.policy", "booley.presentation"),),
        waivers=(
            LegacyWaiver(
                identifier="W1",
                rule="D1",
                source=dependency.source,
                target=dependency.target,
                explanation="Legacy policy discovers the presentation registry.",
                retirement_issue="#123",
            ),
        ),
    )

    assert evaluate_contract((dependency,), contract) == ()


def test_missing_waiver_metadata_and_stale_waiver_fail() -> None:
    contract = ArchitectureContract(
        rules=(_rule("D1", "booley.policy", "booley.presentation"),),
        waivers=(
            LegacyWaiver(
                identifier="W1",
                rule="D1",
                source="booley.policy.legacy",
                target="booley.presentation.view",
                explanation="",
                retirement_issue="",
            ),
        ),
    )

    problems = evaluate_contract((), contract)
    rendered = format_problems(problems)

    assert [problem.kind for problem in problems] == ["metadata", "metadata", "stale-waiver"]
    assert "W1 has no design explanation" in rendered
    assert "W1 has no retirement issue" in rendered
    assert "W1 is stale" in rendered
    assert evaluate_contract((), replace(contract, waivers=())) == ()


@pytest.mark.parametrize(
    ("source", "retirement_issue", "problem"),
    [
        ("booley.policy.legacy", "eventually", "W1 retirement issue is not a GitHub issue"),
        ("booley.policy.*", "#123", "W1 source is not an exact module"),
    ],
    ids=["retirement-issue-not-github", "prefix-shaped-source"],
)
def test_invalid_waiver_metadata_is_reported(
    source: str, retirement_issue: str, problem: str
) -> None:
    contract = ArchitectureContract(
        rules=(_rule("D1", "booley.policy", "booley.presentation"),),
        waivers=(
            LegacyWaiver(
                identifier="W1",
                rule="D1",
                source=source,
                target="booley.presentation.view",
                explanation="An invalid waiver.",
                retirement_issue=retirement_issue,
            ),
        ),
    )

    assert problem in format_problems(evaluate_contract((), contract))


def test_rule_metadata_requires_valid_selectors_and_a_design_reason() -> None:
    contract = ArchitectureContract(
        rules=(
            DirectionRule(
                identifier="D1",
                sources=(ModuleSelector.prefix("booley.policy.*"),),
                targets=(ModuleSelector.prefix("booley.presentation"),),
                reason="",
            ),
        )
    )

    rendered = format_problems(evaluate_contract((), contract))

    assert "D1 has no design reason" in rendered
    assert "D1 selector is not a module: booley.policy.*" in rendered


def test_permission_metadata_requires_a_known_rule_exact_edge_and_reason() -> None:
    contract = ArchitectureContract(
        rules=(_rule("D1", "booley.policy", "booley.presentation"),),
        permissions=(
            CompositionPermission(
                identifier="C1",
                rule="D404",
                source="booley.policy.*",
                target="booley.presentation.*",
                reason="",
            ),
        ),
    )

    rendered = format_problems(evaluate_contract((), contract))

    assert "C1 refers to unknown rule D404" in rendered
    assert "C1 source is not an exact module: booley.policy.*" in rendered
    assert "C1 target is not an exact module: booley.presentation.*" in rendered
    assert "C1 has no design reason" in rendered


def test_scc_subset_gate_allows_splits_and_rejects_joining_or_merging() -> None:
    approved = (
        frozenset(("booley.alpha", "booley.beta", "booley.gamma")),
        frozenset(("booley.delta", "booley.epsilon")),
    )
    contract = ArchitectureContract(approved_sccs=approved)

    split = _cycle("alpha", "beta")
    assert evaluate_contract(split, contract) == ()

    joined = (*split, *_both_ways("alpha", "zeta"))
    joined_problems = evaluate_contract(joined, contract)
    assert len(joined_problems) == 1
    assert joined_problems[0].kind == "scc"
    joined_rendered = format_problems(joined_problems)
    assert "booley.alpha, booley.beta, booley.zeta" in joined_rendered
    assert "seed.py:1:1: booley.zeta.edge -> booley.alpha.edge" in joined_rendered

    merged = (*_cycle("alpha", "beta"), *_cycle("delta", "epsilon"), *_both_ways("beta", "delta"))
    merged_problems = evaluate_contract(merged, contract)
    assert len(merged_problems) == 1
    assert merged_problems[0].kind == "scc"
    assert "booley.alpha, booley.beta, booley.delta, booley.epsilon" in format_problems(
        merged_problems
    )


def test_interface_widths_count_imports_from_outside_each_unit(tmp_path: Path) -> None:
    analysis = import_graph.analyze_source_tree(_write_unit_tree(tmp_path))

    assert import_graph.interface_widths(analysis) == (
        import_graph.InterfaceWidth("booley.alpha", 4, 1),
        import_graph.InterfaceWidth("booley.alpha.inner", 1, 1),
        import_graph.InterfaceWidth("booley.beta", 0, 0),
    )


def test_seeded_import_of_a_new_name_fails_its_unit_ceiling(tmp_path: Path) -> None:
    root = _write_unit_tree(tmp_path)
    ceilings = {
        "booley.alpha": contract_module.InterfaceCeiling(4, 1),
        "booley.alpha.inner": contract_module.InterfaceCeiling(1, 1),
        "booley.beta": contract_module.InterfaceCeiling(0, 0),
    }

    def problems() -> str:
        widths = import_graph.interface_widths(import_graph.analyze_source_tree(root))
        return format_problems(contract_module.evaluate_interface_widths(widths, ceilings))

    assert problems() == ""
    with (root / "beta" / "use.py").open("a", encoding="utf-8", newline="\n") as seeded:
        seeded.write("from booley.alpha.api import W\n")

    assert problems() == (
        "[interface-width] booley.alpha names width 5 exceeds its ceiling 4: reuse a name "
        "booley.alpha already exposes, or put the need behind one, before raising the ceiling"
    )


@pytest.mark.parametrize(
    ("ceilings", "expected"),
    [
        ({"booley.alpha": (24, 6)}, ""),
        (
            {"booley.alpha": (25, 5)},
            "[interface-width] booley.alpha names ceiling 25 is more than 3 above its width 21: "
            "record 21",
        ),
        (
            {"booley.alpha": (21, 7)},
            "[interface-width] booley.alpha modules ceiling 7 is more than 1 above its width 5: "
            "record 5",
        ),
        (
            {},
            "[interface-width] booley.alpha has no interface ceiling: record names=21, modules=5",
        ),
        (
            {"booley.alpha": (21, 5), "booley.gone": (0, 0)},
            "[interface-width] interface ceiling for booley.gone names no unit of the source "
            "tree: remove it",
        ),
    ],
    ids=["within-slack", "loose-names", "loose-modules", "missing-ceiling", "stale-ceiling"],
)
def test_interface_ceiling_gate(ceilings: dict[str, tuple[int, int]], expected: str) -> None:
    widths = (import_graph.InterfaceWidth("booley.alpha", 21, 5),)
    recorded = {
        unit: contract_module.InterfaceCeiling(*values) for unit, values in ceilings.items()
    }

    problems = contract_module.evaluate_interface_widths(widths, recorded)

    assert format_problems(problems) == expected


def _write_unit_tree(tmp_path: Path) -> Path:
    sources = {
        "__init__.py": "",
        "alpha/__init__.py": "",
        "alpha/api.py": "from booley.alpha.inner.peer import P\n",
        "alpha/inner/__init__.py": "",
        "alpha/inner/peer.py": (
            "from booley.alpha.api import Z\nfrom booley.alpha.inner.deep import core\n"
        ),
        "alpha/inner/deep/__init__.py": "",
        "alpha/inner/deep/core.py": "",
        "beta/__init__.py": "",
        "beta/use.py": (
            "from booley.alpha.api import X, Y\n"
            "from booley.alpha.api import X\n"
            "import booley.alpha.api\n"
        ),
    }
    root = tmp_path / "booley"
    for relative, text in sources.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    return root


def _rule(identifier: str, source: str, target: str) -> DirectionRule:
    return DirectionRule(
        identifier=identifier,
        sources=(ModuleSelector.prefix(source),),
        targets=(ModuleSelector.prefix(target),),
        reason="Policy must not depend on presentation.",
    )


def _dependency(source: str, target: str, *, line: int = 1) -> Dependency:
    return Dependency(source, target, Path("seed.py"), line, 0)


def _cycle(*owners: str) -> tuple[Dependency, ...]:
    return tuple(
        _dependency(f"booley.{source}.edge", f"booley.{owners[(index + 1) % len(owners)]}.edge")
        for index, source in enumerate(owners)
    )


def _both_ways(left: str, right: str) -> tuple[Dependency, Dependency]:
    return (
        _dependency(f"booley.{left}.edge", f"booley.{right}.edge"),
        _dependency(f"booley.{right}.edge", f"booley.{left}.edge"),
    )
