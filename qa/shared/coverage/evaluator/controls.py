"""Literal independent oracle controls, separate from real product Coverage Record evidence."""

import argparse
import hashlib
import json
import sqlite3
import tempfile
from pathlib import Path

import measurements


def _points() -> list[dict]:
    points = []
    for bit in range(4):
        for before in range(2):
            label = f"value[{bit}]:{before}->{1 - before}"
            points.append(
                {
                    "id": label,
                    "identity": {
                        "metric": "toggle",
                        "location": {"source": "rtl/toggle.sv", "start": {"line": 2}},
                        "subject": {"signal_bit_direction": label},
                    },
                    "disposition": {"kind": "eligible"},
                    "hits_by_run": {"r1": 1} if bit < 2 else {},
                }
            )
    return points


def _manifest(header: dict, rollup: dict, sqlite_bytes: bytes) -> dict:
    source_metrics = [rollup] + [
        {
            "metric": metric,
            "total_points": 0,
            "eligible_points": 0,
            "covered_points": 0,
            "waived_points": 0,
            "percent": None,
        }
        for metric in ["line", "branch", "expression"]
    ]
    return {
        "$schema": measurements.RECORD_SCHEMA,
        "coverage_record_id": "qa-control",
        "target": {"identity": header["target_identity"]},
        "tests": {"runs": [{"id": "r1", "test": "half"}]},
        "evaluation": {"status": "fail"},
        "collection": {"status": "complete"},
        "scoring": {"status": "valid", "reason": None},
        "rollups": [rollup],
        "source_rollups": [{"source": "rtl/toggle.sv", "rollups": source_metrics}],
        "point_store": {
            "$schema": "booley.coverage-sqlite/v1",
            "path": "coverage.sqlite",
            "encoding": "sqlite3",
            "bytes": len(sqlite_bytes),
            "point_count": 8,
            "sha256": "sha256:" + hashlib.sha256(sqlite_bytes).hexdigest(),
        },
    }


def _write_sqlite_specimen(db_path: Path, header: dict, points: list[dict]) -> bytes:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA application_id = 1112490838")
        conn.execute("PRAGMA user_version = 1")
        conn.execute("PRAGMA journal_mode = OFF")
        with conn:
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute(
                "CREATE TABLE points (ordinal INTEGER PRIMARY KEY, point_id TEXT NOT NULL, "
                "metric TEXT NOT NULL, source TEXT NOT NULL, start_line INTEGER NOT NULL, "
                "end_line INTEGER NOT NULL, subject_json TEXT NOT NULL, "
                "collector_native_key TEXT NOT NULL, disposition_kind TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE point_hits (ordinal INTEGER NOT NULL, run_id TEXT NOT NULL, "
                "hits INTEGER NOT NULL, PRIMARY KEY (ordinal, run_id))"
            )
            conn.executemany(
                "INSERT INTO meta VALUES (?, ?)",
                [
                    ("schema", header["$schema"]),
                    ("coverage_record_id", header["coverage_record_id"]),
                    ("target_identity", header["target_identity"]),
                ],
            )
            for ordinal, point in enumerate(points, start=1):
                ident = point["identity"]
                line = ident["location"]["start"]["line"]
                native_key = ident.get("collector", {}).get("native_key", point["id"])
                conn.execute(
                    "INSERT INTO points VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        ordinal,
                        point["id"],
                        ident["metric"],
                        ident["location"]["source"],
                        line,
                        line,
                        json.dumps(ident["subject"], sort_keys=True),
                        native_key,
                        point["disposition"]["kind"],
                    ),
                )
                for run_id, hits in point["hits_by_run"].items():
                    conn.execute(
                        "INSERT INTO point_hits VALUES (?, ?, ?)", (ordinal, run_id, hits)
                    )
    finally:
        conn.close()
    return db_path.read_bytes()


def specimen(root: Path) -> tuple[Path, dict]:
    """Construct the oracle's minimal public-field pair from literal 4/8 operands."""
    points = _points()
    rollup = {
        "metric": "toggle",
        "total_points": 8,
        "eligible_points": 8,
        "covered_points": 4,
        "waived_points": 0,
        "percent": 50,
    }
    header = {
        "$schema": "booley.coverage-sqlite/v1",
        "coverage_record_id": "qa-control",
        "target_identity": "booley:qa:coverage:1#sim_toggle",
    }
    sqlite_bytes = _write_sqlite_specimen(root / "coverage.sqlite", header, points)
    manifest = _manifest(header, rollup, sqlite_bytes)
    path = root / "coverage.json"
    path.write_text(json.dumps(manifest))
    case = json.loads((Path(__file__).parents[1] / "expected.json").read_text())["threshold-above"]
    return path, case


def exercise(mode: str, root: Path) -> None:
    path, case = specimen(root)
    if mode == "digest":
        point_store = root / "coverage.sqlite"
        corrupt = bytearray(point_store.read_bytes())
        corrupt[-1] ^= 1
        point_store.write_bytes(corrupt)
    manifest, points = measurements.read_record(path)
    if mode == "hit-count":
        points[0]["hits_by_run"]["r1"] = 3
    elif mode == "source-grouping":
        manifest["source_rollups"][0]["source"] = "rtl/other.sv"
    measurements.verify_known_answer(manifest, points, case)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["positive", "hit-count", "source-grouping", "digest"])
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="coverage-oracle-") as directory:
        try:
            exercise(args.mode, Path(directory))
        except ValueError as error:
            if args.mode == "positive":
                raise
            print(json.dumps({"control": args.mode, "detected": str(error)}))
        else:
            if args.mode != "positive":
                raise ValueError("negative control escaped detection")
            print(json.dumps({"control": "positive", "exact_fraction": "4/8"}))


if __name__ == "__main__":
    main()
