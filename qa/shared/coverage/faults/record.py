"""Single-field Coverage Record corruption on an explicitly marked disposable copy."""

import argparse
import hashlib
import json
from pathlib import Path

REFERENCE_SCHEMA = "booley.coverage-record-reference/v1"
#: Faults that damage only the point store; the manifest and reference stay as published.
POINT_FAULTS = frozenset(
    {"missing-points", "truncated-sqlite", "trailing-data", "wal-sidecar", "symlink"}
)
#: Coverage Campaign schema versions (Booley 0.4.0 and earlier) Booley no longer reads;
#: each has an unsupported-schema mode.
RETIRED_SCHEMAS = frozenset({"v1", "v2", "v3", "v4", "v5"})
#: Directory Booley 0.4.0 and earlier gave the Target's Record (now ``record/``).
OLDER_RECORD_DIRECTORY = "campaign"


def canonical(value: object) -> bytes:
    """Encode exactly like Booley's point lines and reference: compact, sorted, UTF-8."""
    return (
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
        + b"\n"
    )


def manifest_json(value: object) -> bytes:
    """Encode a Coverage Record manifest in Booley's layout (coverage_json.MANIFEST_JSON)."""
    return (
        json.dumps(
            value,
            ensure_ascii=True,
            sort_keys=True,
            indent=2,
            separators=(",", ": "),
            allow_nan=False,
        ).encode("utf-8")
        + b"\n"
    )


def corrupt_points(mode: str, path: Path, owned: Path) -> None:
    """Damage the point store only; Booley trusts its recorded identity."""
    if mode == "symlink":
        outside = owned / "outside.sqlite"
        with outside.open("xb") as stream:
            stream.write(path.read_bytes())
        path.unlink()
        path.symlink_to(outside)
    elif mode == "missing-points":
        path.unlink()
    elif mode == "truncated-sqlite":
        path.write_bytes(path.read_bytes()[:-8])
    elif mode == "trailing-data":
        path.write_bytes(path.read_bytes() + b"not a sqlite page")
    elif mode == "wal-sidecar":
        path.with_name(f"{path.name}-wal").write_bytes(b"stray wal sidecar")
    else:
        raise ValueError("unknown point fault")


def regular_owned(path: Path, owned: Path) -> None:
    if (
        path.is_symlink()
        or not path.resolve(strict=True).is_relative_to(owned)
        or not path.is_file()
    ):
        raise ValueError("mutation destination must be a regular file inside the owned copy")
    if path.stat().st_nlink != 1:
        raise ValueError("mutation destination must not share a hard link")


def nested_record(reference: Path, owned: Path) -> tuple[Path, dict]:
    """Follow a Target reference to its nested Coverage Record manifest inside the owned copy."""
    document = json.loads(reference.read_text())
    if document.get("$schema") != REFERENCE_SCHEMA:
        raise ValueError(f"expected the Target coverage.json ({REFERENCE_SCHEMA})")
    nested = document["coverage_record"]
    if nested.get("path_base") != "origin_target":
        raise ValueError("unsupported reference path_base")
    path = reference.parent / nested["path"]
    regular_owned(path, owned)
    return path, document


def rebind_reference(reference: Path, document: dict, record: Path) -> None:
    """Update the reference envelope so validation reaches the mutated Coverage Record."""
    raw = record.read_bytes()
    document["coverage_record"].update(
        bytes=len(raw), sha256="sha256:" + hashlib.sha256(raw).hexdigest()
    )
    reference.write_bytes(canonical(document))


def older_layout(reference: Path, document: dict, owned: Path) -> None:
    """Move the Target's ``record/`` to 0.4.0's ``campaign/`` and repoint the reference.

    The manifest bytes stay unchanged, so only the 0.4.0 directory name can trigger
    the refusal under test.
    """
    head, _, rest = document["coverage_record"]["path"].partition("/")
    current = reference.parent / head
    if head != "record" or current.is_symlink() or not current.resolve().is_relative_to(owned):
        raise ValueError("older-layout needs the owned Target's record/ directory")
    current.rename(reference.parent / OLDER_RECORD_DIRECTORY)
    document["coverage_record"]["path"] = f"{OLDER_RECORD_DIRECTORY}/{rest}"
    reference.write_bytes(canonical(document))


def mutate(reference: Path, owned: Path, mode: str) -> None:
    """Reject unmarked/outside paths; callers retain an untouched canonical archive."""
    owned = owned.resolve(strict=True)
    if not (owned / ".qa-coverage-fault-copy").is_file():
        raise ValueError("explicit disposable-copy marker required")
    if not reference.resolve(strict=True).is_relative_to(owned) or reference.is_symlink():
        raise ValueError("Coverage Record must be a regular file in the owned copy")
    regular_owned(reference, owned)
    path, reference_document = nested_record(reference, owned)
    regular_owned(path.parent / "coverage.sqlite", owned)
    points = path.parent / "coverage.sqlite"
    if mode == "older-layout":
        older_layout(reference, reference_document, owned)
        return
    if mode in POINT_FAULTS:
        # Only the point store changes; Booley trusts its recorded identity.
        corrupt_points(mode, points, owned)
        return
    document = json.loads(path.read_text())
    if mode in RETIRED_SCHEMAS:
        # The schema gate rejects an unsupported version before any decode.
        document["$schema"] = "booley.coverage-campaign/" + mode
    else:
        corrupt_manifest(mode, document)
    path.write_bytes(manifest_json(document))
    rebind_reference(reference, reference_document, path)


def corrupt_manifest(mode: str, document: dict) -> None:
    if mode == "wrong-evaluation":
        # Booley rescores a stored pass/fail, so only a forged pass on an evaluation
        # that was never scored (blocked, not requested) is still refused on load.
        if document["evaluation"]["status"] in {"pass", "fail"}:
            raise ValueError("wrong-evaluation needs a blocked or not-requested evaluation")
        document["evaluation"]["status"] = "pass"
    elif mode == "legacy-gzip":
        ps = document["point_store"]
        ps["$schema"] = "booley.coverage-points/v2"
        ps["path"] = "coverage-points.jsonl.gz"
        ps["encoding"] = "jsonl+gzip"
    else:
        raise ValueError(f"unknown Coverage Record fault: {mode}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode")
    parser.add_argument("record", type=Path, help="Target coverage.json reference in the copy")
    parser.add_argument("--owned", type=Path, required=True)
    args = parser.parse_args()
    mutate(args.record, args.owned, args.mode)


if __name__ == "__main__":
    main()
