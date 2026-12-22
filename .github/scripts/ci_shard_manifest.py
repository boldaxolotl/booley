"""Pytest plugin that records what pytest-split selected for one CI shard.

pytest-split does the selection; this module only writes the evidence that
``ci_test_shards.py`` checks: the eligible tests before the split, the selected
tests after it, and the digest of the durations file the split used. Load it
with ``-p`` so that it registers before pytest-split's splitter.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from ci_test_shards import write_manifest

_DIGEST = pytest.StashKey[str | None]()
_ELIGIBLE = pytest.StashKey[list[str]]()


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("booley-ci-shard")
    group.addoption("--ci-shard-manifest", type=Path)


def pytest_configure(config: pytest.Config) -> None:
    if config.getoption("--ci-shard-manifest") is None:
        return
    # Imported here: -p loads this module before pytest has set up the import path.
    from booley.core.file_hash import file_sha256_or_none

    # Hashed before any test runs: --store-durations overwrites the file at session end.
    config.stash[_DIGEST] = file_sha256_or_none(Path(config.option.durations_path))


# pluggy calls trylast hooks in registration order, and pytest-split registers its
# splitter later (in pytest_configure), so this sees the tests left after ``-m``
# deselection and before the split. If that order changed, the shards' eligible
# sets would differ and the verifier would fail.
@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    config.stash[_ELIGIBLE] = [item.nodeid for item in items]


def pytest_collection_finish(session: pytest.Session) -> None:
    config = session.config
    manifest = config.getoption("--ci-shard-manifest")
    worker = getattr(config, "workerinput", {}).get("workerid")
    # The xdist controller collects nothing; every worker selects the same shard.
    if manifest is None or worker not in {None, "gw0"} or _ELIGIBLE not in config.stash:
        return
    write_manifest(
        manifest,
        shard_index=config.option.group,
        shard_count=config.option.splits,
        eligible=config.stash[_ELIGIBLE],
        selected=[item.nodeid for item in session.items],
        durations_sha256=config.stash[_DIGEST],
    )
