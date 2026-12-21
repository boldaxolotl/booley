#!/usr/bin/env python3
"""Record and verify what each CI pytest shard selected."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, cast


class ShardError(ValueError):
    """Raised when shard inputs or evidence violate the CI contract."""


def _integer(value: Any, *, field: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ShardError(f"{field} must be an integer >= {minimum}")
    return value


def _non_empty_string(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ShardError(f"{field} must be a non-empty string")
    return value


def _nodeids(value: Any, *, field: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ShardError(f"{field} must be a list of non-empty test IDs")
    if len(value) != len(set(value)):
        raise ShardError(f"{field} test IDs must be unique")
    return value


def _sha256(value: Any, *, field: str) -> str:
    digest = _non_empty_string(value, field=field)
    if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
        raise ShardError(f"{field} must be a lowercase SHA-256 digest")
    return digest


def nodeid_digest(nodeids: Iterable[str]) -> str:
    """Return a stable digest for a set of collected node IDs."""
    payload = "".join(f"{nodeid}\n" for nodeid in sorted(nodeids)).encode()
    return hashlib.sha256(payload).hexdigest()


def write_manifest(
    path: Path,
    *,
    shard_index: int,
    shard_count: int,
    eligible: Sequence[str],
    selected: Sequence[str],
    durations_sha256: str | None,
) -> None:
    """Persist one shard's exact selection and the first shard's reference set."""
    payload: dict[str, Any] = {
        "schema": 1,
        "shard_index": shard_index,
        "shard_count": shard_count,
        "expected_count": len(eligible),
        "expected_sha256": nodeid_digest(eligible),
        "selected": sorted(selected),
        "durations_sha256": durations_sha256,
    }
    if shard_index == 1:
        payload["expected"] = sorted(eligible)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _read_manifest(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ShardError(f"cannot read manifest {path}: {error}") from error
    if not isinstance(payload, dict) or payload.get("schema") != 1:
        raise ShardError(f"{path} must contain a schema-1 object")
    payload["shard_index"] = _integer(
        payload.get("shard_index"), field=f"{path}.shard_index", minimum=1
    )
    payload["shard_count"] = _integer(
        payload.get("shard_count"), field=f"{path}.shard_count", minimum=1
    )
    payload["expected_count"] = _integer(
        payload.get("expected_count"), field=f"{path}.expected_count", minimum=0
    )
    payload["expected_sha256"] = _sha256(
        payload.get("expected_sha256"), field=f"{path}.expected_sha256"
    )
    if payload.get("durations_sha256") is not None:
        _sha256(payload["durations_sha256"], field=f"{path}.durations_sha256")
    payload["selected"] = _nodeids(payload.get("selected"), field=f"{path}.selected")
    if "expected" in payload:
        payload["expected"] = _nodeids(payload["expected"], field=f"{path}.expected")
    return payload


def verify_manifests(paths: Sequence[Path], *, shard_count: int) -> int:
    """Prove one leg's shards cover their exact eligible node-ID set once."""
    manifests = [_read_manifest(path) for path in paths]
    indexes = {manifest["shard_index"] for manifest in manifests}
    if indexes != set(range(1, shard_count + 1)) or len(manifests) != shard_count:
        raise ShardError(f"manifests must contain indexes 1..{shard_count}")
    if any(manifest["shard_count"] != shard_count for manifest in manifests):
        raise ShardError("manifests disagree about shard count")
    reference = next(manifest for manifest in manifests if manifest["shard_index"] == 1)
    expected = reference.get("expected")
    if not isinstance(expected, list):
        raise ShardError("shard one must carry the expected node IDs")
    expected = cast("list[str]", expected)
    expected_count = len(expected)
    if any(manifest["expected_count"] != expected_count for manifest in manifests):
        raise ShardError("manifests disagree about the expected test count")
    selected = [item for manifest in manifests for item in manifest["selected"]]
    if len(selected) != len(set(selected)):
        raise ShardError("shards selected at least one node ID more than once")
    if set(selected) != set(expected):
        missing = len(set(expected) - set(selected))
        extra = len(set(selected) - set(expected))
        raise ShardError(f"shard union mismatch: missing={missing}, extra={extra}")
    digest = nodeid_digest(expected)
    if any(manifest["expected_sha256"] != digest for manifest in manifests):
        raise ShardError("manifests disagree about the eligible node-ID set")
    if len({manifest.get("durations_sha256") for manifest in manifests}) != 1:
        raise ShardError("shards were balanced with different durations")
    return expected_count


def _manifest_paths(root: Path) -> list[Path]:
    return sorted(root.rglob("shard-manifest.json"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--shard-count", type=int, required=True)
    args = parser.parse_args()
    try:
        count = verify_manifests(_manifest_paths(args.root), shard_count=args.shard_count)
    except ShardError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    print(f"Verified {count} eligible tests exactly once across {args.shard_count} shards")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
