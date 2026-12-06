"""Bind only the two exact fixture points to retained evidence as per-point waiver entries."""

import argparse
import gzip
import hashlib
import json
from pathlib import Path


def digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def line_digest(source: bytes, start_line: int, end_line: int) -> str:
    lines = source.split(b"\n")
    if source.endswith(b"\n"):
        lines.pop()
    selected = b"\n".join(line.removesuffix(b"\r") for line in lines[start_line - 1 : end_line])
    return "sha256:" + hashlib.sha256(selected).hexdigest()


def select(points: list[dict], spec: dict) -> list[dict]:
    selected = []
    for point in points:
        identity = point["identity"]
        selector = spec["selector"]
        if (
            identity["metric"] != selector["metric"]
            or identity["location"]["source"] != spec["source"]
        ):
            continue
        matched = (
            identity["location"]["start"]["line"] in selector["source_lines"]
            if "source_lines" in selector
            else identity["subject"]["signal_bit_direction"] in selector["subjects"]
        )
        if matched and point["disposition"]["kind"] == "eligible":
            selected.append(point)
    if len(selected) != 2 or any(p["hits_by_run"] for p in selected):
        raise ValueError("exactly two unhit, eligible fixture points required; no substitution")
    return sorted(selected, key=lambda p: p["id"])


def bind(record: Path, project: Path, directory: Path, inputs: dict, reason: str) -> Path:
    """Write per-point waiver TOML without changing source, Coverage Record, or waiver semantics."""
    document = json.loads(record.read_text())
    spec = inputs[reason]
    if document["target"]["identity"] != spec["target"]:
        raise ValueError("waiver Target identity mismatch")
    ref = document["point_store"]
    points_path = record.parent / ref["path"]
    if ref["path"] != "coverage-points.jsonl.gz" or points_path.is_symlink():
        raise ValueError("unsafe point store")
    if digest(points_path) != ref["sha256"]:
        raise ValueError("Coverage Record point store digest mismatch")
    points = [json.loads(line) for line in gzip.decompress(points_path.read_bytes()).splitlines()][
        1:
    ]
    source_bytes = (project / spec["source"]).read_bytes()
    source_hash = "sha256:" + hashlib.sha256(source_bytes).hexdigest()
    recorded = {r["path"]: r["sha256"] for r in document["source_closure"]["rtl"]}
    if recorded.get(spec["source"]) != source_hash:
        raise ValueError("waiver source differs from retained RTL closure")
    selected = select(points, spec)
    target = directory / (spec["source"] + ".toml")
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = ['schema = "booley.coverage-waivers/v2"']
    for point in selected:
        location = point["identity"]["location"]
        fields = {
            "point_id": point["id"],
            "target": spec["target"],
            "reason": reason,
            "justification": spec["justification"],
            "source_lines_sha256": line_digest(
                source_bytes, location["start"]["line"], location["end"]["line"]
            ),
        }
        lines.extend(["", "[[waiver]]", *[f"{k} = {json.dumps(v)}" for k, v in fields.items()]])
    with target.open("x") as stream:
        stream.write("\n".join(lines) + "\n")
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reason", choices=["excluded", "unreachable"])
    parser.add_argument("record", type=Path)
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--inputs", type=Path, required=True)
    args = parser.parse_args()
    print(
        bind(
            args.record,
            args.project,
            args.directory,
            json.loads(args.inputs.read_text()),
            args.reason,
        )
    )


if __name__ == "__main__":
    main()
