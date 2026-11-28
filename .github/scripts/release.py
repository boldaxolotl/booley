#!/usr/bin/env python3
"""Set Booley's release version, check its surfaces and move the demo pins.

``set-version --target X.Y.Z`` rewrites the version text on every surface.
``check-sync --target X.Y.Z`` reports each surface that does not hold the target and,
with ``--notes-file``, also validates the changelog against those release notes.
``update-demo-pins --commit SHA`` rewrites every Booley pin of the demo commit.
These three commands do not need the network.
``repin-demo --target X.Y.Z`` commits, in a temporary clone of the demo
repository, a pin of its Sandbox Image to that release by digest; only with
``--push`` does it push that branch and open a pull request (see
``release_demo``). Exit status 0 on success, 2 on any failure.
"""

from __future__ import annotations

import argparse
import copy
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))

import release_changelog
import release_demo

from booley.core.atomic_files import atomic_replace_bytes
from booley.core.boundary import as_str
from booley.runtime.changelog import ChangelogError, parse_stable_version

# POSIX extended and Python syntax alike, so ``git grep`` and the surface share it.
_URL_HEAD = r"raw\.githubusercontent\.com/boldaxolotl/booley/v"
_URL_TAIL = r"/crates/bwave/schema/bwave\.json"
_NUMBER = r"[0-9]+\.[0-9]+\.[0-9]+"
# Hosts treat owner and repository names without regard to case.
_SCHEMA_URL = re.compile(f"{_URL_HEAD}(?P<version>{_NUMBER}){_URL_TAIL}", re.IGNORECASE)
# Files that must carry the schema URL; any other tracked carrier is discovered.
_SCHEMA_URL_FILES = ("crates/bwave/src/output.rs", "crates/bwave/schema/bwave.json")
_CARGO_TOML = "crates/bwave/Cargo.toml"
_CARGO_LOCK = "crates/bwave/Cargo.lock"


class ReleaseError(ValueError):
    """The repository cannot be set to, or does not agree on, a release version or pin."""


class Surface(NamedTuple):
    """One place that holds the release version, or a pin of the demo commit.

    ``pattern`` has a ``version`` group marking the text that setting replaces.
    ``reader`` reads the value of a structured file instead of the pattern.
    """

    label: str
    path: str
    pattern: re.Pattern[str]
    reader: Callable[[str], object] | None = None

    def holds(self, text: str) -> list[str]:
        """Every version this surface holds in ``text``."""
        if self.reader is None:
            return [match.group("version") for match in self.pattern.finditer(text)]
        value = as_str(self.reader(text))
        return [] if value is None else [value]

    def set_to(self, text: str, version: str, held: str = "version") -> str:
        """Return ``text`` with only the version spans replaced."""
        spans = [match.span("version") for match in self.pattern.finditer(text)]
        if not spans:
            raise ReleaseError(f"{self.label} ({self.path}) holds no {held}")
        for start, end in reversed(spans):
            text = f"{text[:start]}{version}{text[end:]}"
        return text


def _parse_toml(text: str, path: str) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ReleaseError(f"{path}: not valid TOML ({exc})") from exc


def _package_version(text: str) -> object:
    return _parse_toml(text, _CARGO_TOML).get("package", {}).get("version")


def _local_bwave(document: dict[str, Any]) -> list[dict[str, Any]]:
    """The lockfile entries of the workspace's own ``bwave`` package (no ``source``)."""
    return [
        package
        for package in document.get("package", [])
        if package.get("name") == "bwave" and "source" not in package
    ]


def _locked_version(text: str) -> object:
    packages = _local_bwave(_parse_toml(text, _CARGO_LOCK))
    return packages[0].get("version") if packages else None


_FIXED_SURFACES = (
    Surface("VERSION", "VERSION", re.compile(r"\A(?P<version>[^\r\n]+)")),
    Surface(
        "bwave package version",
        _CARGO_TOML,
        # The first ``version`` line before the table after ``[package]``.
        re.compile(
            r'^\[package\][^\n]*\n(?:(?![ \t]*\[)[^\n]*\n)*?version = "(?P<version>[^"]*)"',
            re.MULTILINE,
        ),
        _package_version,
    ),
    Surface(
        "bwave lockfile entry",
        _CARGO_LOCK,
        re.compile(r'^name = "bwave"\r?\nversion = "(?P<version>[^"]*)"', re.MULTILINE),
        _locked_version,
    ),
    Surface(
        "third-party notices release label",
        "THIRD_PARTY_NOTICES.md",
        re.compile(rf"lockfile at\s+Booley (?P<version>{_NUMBER})"),
    ),
)


# Booley's pins of the demo commit; the ``version`` group is the commit.
DEMO_PINS = (
    Surface(
        "demo CI contract project_ref",
        ".github/contracts/picorv32-demo.toml",
        re.compile(r'^project_ref = "(?P<version>[0-9a-f]{40})"(?=\r?$)', re.MULTILINE),
    ),
    Surface(
        "QA mission Project pin",
        "qa/missions/picorv32/MISSION.md",
        re.compile(r"booley-prj-picorv32 @\s+`(?P<version>[0-9a-f]{40})`"),
    ),
)


def _schema_url_files(repo: Path) -> list[str]:
    """Tracked files carrying a tag-pinned schema URL; release history is excluded."""
    command = ["git", "-C", str(repo), "grep", "-l", "-z", "-I", "-i", "-E"]
    command += [f"{_URL_HEAD}{_NUMBER}{_URL_TAIL}", "--", "."]
    command += [":(exclude)CHANGELOG.md", ":(exclude)changelog.d"]
    try:
        result = subprocess.run(command, capture_output=True, timeout=60, check=False)
    except subprocess.SubprocessError as exc:
        raise ReleaseError(f"cannot search for B-Wave schema URLs: {exc}") from exc
    if result.returncode not in (0, 1):  # 1: no file matches
        reason = result.stderr.decode("utf-8", errors="replace").strip()
        raise ReleaseError(f"cannot search for B-Wave schema URLs: {reason}")
    return [os.fsdecode(name) for name in result.stdout.split(b"\0") if name]


def _surfaces(repo: Path) -> list[Surface]:
    carriers = dict.fromkeys([*_SCHEMA_URL_FILES, *_schema_url_files(repo)])
    urls = [Surface("B-Wave schema URL", path, _SCHEMA_URL) for path in carriers]
    return [*_FIXED_SURFACES, *urls]


def _read(path: Path) -> str:
    """Read UTF-8 text with its line endings unchanged."""
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ReleaseError(f"{path}: not valid UTF-8 ({exc.reason})") from exc


def _require_only_bwave_changes(before: str, after: str, target: str) -> None:
    """Refuse a lockfile edit that changes anything but the local ``bwave`` version."""
    original = _parse_toml(before, _CARGO_LOCK)
    expected = copy.deepcopy(original)
    for package in _local_bwave(expected):
        package["version"] = target
    updated = _parse_toml(after, _CARGO_LOCK)
    if updated == expected:
        return
    packages = zip(
        original.get("package", []),
        expected.get("package", []),
        updated.get("package", []),
        strict=True,
    )
    changed = [
        f"{old.get('name')} {old.get('version')} ({old.get('source', 'local')})"
        for old, wanted, new in packages
        if wanted != new
    ]
    raise ReleaseError(
        f"{_CARGO_LOCK}: setting version {target} would change a dependency: "
        + (", ".join(changed) or "content outside [[package]]")
    )


def set_version(repo: Path, target: str) -> list[str]:
    """Set every surface to ``target`` and return the paths written.

    Every check runs before the first write, so a refusal changes no file. ``VERSION``
    is written last: after a failed write it still names the old release, so the same
    command can be run again.
    """
    version = parse_stable_version(target)
    current = parse_stable_version(_read(repo / "VERSION").strip())
    if version <= current:
        raise ReleaseError(f"target {version} is not greater than VERSION {current}")
    originals: dict[str, str] = {}
    updated: dict[str, str] = {}
    for surface in _surfaces(repo):
        if surface.path not in originals:
            originals[surface.path] = updated[surface.path] = _read(repo / surface.path)
        updated[surface.path] = surface.set_to(updated[surface.path], target)
    _require_only_bwave_changes(originals[_CARGO_LOCK], updated[_CARGO_LOCK], target)
    changed = [path for path in updated if updated[path] != originals[path]]
    changed.sort(key=lambda path: path == "VERSION")
    for path in changed:
        atomic_replace_bytes(repo / path, updated[path].encode("utf-8"), keep_mode=True)
    return changed


def update_demo_pins(repo: Path, commit: str) -> list[str]:
    """Point every demo pin at ``commit`` and return the paths written.

    Both pins are found before the first write. The check is of the commit's form
    only: nothing asks the demo repository whether it exists.
    """
    if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        raise ReleaseError(f"demo commit {commit!r} is not 40 lowercase hex digits")
    updated: dict[str, str] = {}
    originals: dict[str, str] = {}
    for pin in DEMO_PINS:
        originals[pin.path] = _read(repo / pin.path)
        updated[pin.path] = pin.set_to(originals[pin.path], commit, held="demo commit")
    changed = [path for path in updated if updated[path] != originals[path]]
    for path in changed:
        atomic_replace_bytes(repo / path, updated[path].encode("utf-8"), keep_mode=True)
    return changed


def disagreements(repo: Path, target: str) -> list[str]:
    """Describe every surface that does not hold exactly ``target``."""
    problems: list[str] = []
    for surface in _surfaces(repo):
        values = surface.holds(_read(repo / surface.path))
        if not values or any(value != target for value in values):
            held = ", ".join(values) or "nothing"
            problems.append(f"{surface.label} ({surface.path}) holds {held}, not {target}")
    return problems


def _check_sync(repo: Path, target: str, notes_file: Path | None) -> int:
    parse_stable_version(target)
    problems = disagreements(repo, target)
    for problem in problems:
        print(problem, file=sys.stderr)
    if notes_file is not None:
        release_changelog.validate(repo / "CHANGELOG.md", target=target, notes_file=notes_file)
    return 2 if problems else 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--repo", type=Path, default=REPOSITORY_ROOT, metavar="DIR", help="repository directory"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    setter = commands.add_parser("set-version", help="set every surface to --target")
    setter.add_argument("--target", required=True)
    checker = commands.add_parser("check-sync", help="check every surface holds --target")
    checker.add_argument("--target", required=True)
    checker.add_argument(
        "--notes-file", type=Path, help="release notes the changelog entry must equal"
    )
    pins = commands.add_parser("update-demo-pins", help="set every demo pin to --commit")
    pins.add_argument("--commit", required=True, help="full demo commit SHA")
    _add_repin_parser(commands)
    return parser


def _add_repin_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    repin = commands.add_parser(
        "repin-demo",
        help="pin the demo's Sandbox Image to release --target by digest",
        description=release_demo.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    repin.add_argument("--target", required=True)
    repin.add_argument("--git-name", required=True, help="commit author and committer name")
    repin.add_argument("--git-email", required=True, help="commit author and committer email")
    repin.add_argument(
        "--push",
        action="store_true",
        help="push the branch and open the pull request; without it nothing remote is written",
    )


def _write_command(args: argparse.Namespace) -> list[str]:
    """Run a command that changes something and return the lines it reports."""
    if args.command == "repin-demo":
        identity = release_demo.Identity(args.git_name, args.git_email)
        return release_demo.repin_demo(args.repo, args.target, identity, push=args.push)
    if args.command == "update-demo-pins":
        return [f"set {path}" for path in update_demo_pins(args.repo, args.commit)]
    return [f"set {path}" for path in set_version(args.repo, args.target)]


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "check-sync":
            return _check_sync(args.repo, args.target, args.notes_file)
        for line in _write_command(args):
            print(line)
    except (ChangelogError, ReleaseError, release_demo.RepinError, OSError, UnicodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
