"""Proofs for Config/EDA direction rules and shared host mechanism ownership."""

from pathlib import Path

import pytest

from tests.architecture.booley_contract import BOOLEY_SOURCE_DEPENDENCY_CONTRACT
from tests.architecture.contract import ArchitectureContract, evaluate_contract
from tests.architecture.import_graph import Dependency, analyze_imports, top_level_package_sccs


@pytest.mark.parametrize("owner", ["private_store", "file_lock", "resources", "docker_cli"])
@pytest.mark.parametrize(
    "target", ["config.eda", "eda.provisioning.authority", "runtime.session.private_store"]
)
def test_neutral_mechanisms_cannot_reacquire_caller_policy(owner, target):
    dependency = Dependency(f"booley.core.{owner}", f"booley.{target}", Path("seed.py"), 1, 0)
    problems = evaluate_contract((dependency,), BOOLEY_SOURCE_DEPENDENCY_CONTRACT)
    assert "D25" in {problem.rule for problem in problems}


def test_downward_consumption_remains_allowed():
    pairs = [
        ("config.eda", "core.booley_dir"),
        ("eda.provisioning.configuration", "config.eda"),
        ("eda.provisioning.authority", "core.private_store"),
        ("eda.provisioning.policies.vivado", "core.resources"),
        ("runtime.session.session_issuance", "eda.provisioning.session_requirements"),
        ("runtime.session.private_store", "core.private_store"),
        ("runtime.lifecycle_lock", "core.file_lock"),
        ("core.private_store", "core.file_lock"),
    ]
    dependencies = tuple(
        Dependency(f"booley.{source}", f"booley.{target}", Path("seed.py"), 1, 0)
        for source, target in pairs
    )
    contract = ArchitectureContract(rules=BOOLEY_SOURCE_DEPENDENCY_CONTRACT.rules)
    assert evaluate_contract(dependencies, contract) == ()


def test_approved_cyclic_groups_are_tightened_to_actual_groups():
    root = Path(__file__).resolve().parents[2] / "src" / "booley"
    dependencies = analyze_imports(root)
    actual = {frozenset(group) for group in top_level_package_sccs(dependencies) if len(group) > 1}
    assert set(BOOLEY_SOURCE_DEPENDENCY_CONTRACT.approved_sccs) == actual, (
        "Tighten approved SCC metadata after a split so separated groups cannot recombine"
    )


# Packages already split out of the remaining group. One test covers all of them
# so the criterion names a single collectable node.
SEPARATED_PACKAGES = (
    "audit",
    "bwave",
    "commit_policy",
    "config",
    "core",
    "criteria",
    "docker",
    "eda",
    "evidence",
    "feedback",
    "presentation",
    "projects",
    "review",
    "runtime",
    "specialists",
)


def test_separated_packages_cannot_join_the_remaining_group():
    contract = ArchitectureContract(approved_sccs=BOOLEY_SOURCE_DEPENDENCY_CONTRACT.approved_sccs)
    for separated in SEPARATED_PACKAGES:
        dependencies = (
            Dependency("booley.flows.seed", f"booley.{separated}.seed", Path("seed.py"), 1, 0),
            Dependency(f"booley.{separated}.seed", "booley.flows.seed", Path("seed.py"), 2, 0),
        )
        problems = evaluate_contract(dependencies, contract)
        assert len(problems) == 1, separated
        assert problems[0].kind == "scc", separated
