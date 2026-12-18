#!/usr/bin/env python3
"""Prepare and version Booley's release, move demo pins, decide readiness and tags, verify it.

``prepare --target X.Y.Z --notes-file PATH`` cuts the changelog entry, sets the version,
writes the entry's release notes to PATH and checks the result; with ``--dry-run`` in
place of ``--notes-file`` it does so on a scratch copy and prints the version, the diff
and the notes. A failure names its step.
``set-version --target X.Y.Z`` rewrites the version text on every surface.
``check-sync --target X.Y.Z`` reports each surface that does not hold the target and,
with ``--notes-file``, also validates the changelog against those release notes.
``update-demo-pins --commit SHA`` rewrites every Booley pin of the demo commit.
``repin-demo --target X.Y.Z`` commits, in a temporary clone of the demo
repository, a pin of the Fly demo image's Sandbox Image to that release by
digest; only with ``--push`` does it push that branch and open a pull request
(see ``release_demo``).
``open-release-pr --target X.Y.Z [--cutoff RFC3339]`` pushes the release commit at HEAD
to ``release/X.Y.Z`` and opens its pull request, described by the changelog entry followed
by the Docs post-review section; ``notify`` opens an issue
for a release stage that failed or skipped for cause, or comments on the open one with
that title (see ``release_github``).
``gather-readiness-evidence --event E [--requested-version V]`` prints the evidence
record of the checkout and the published state, as JSON, and writes nothing (see
``release_readiness_evidence``).
``gather-publication-evidence --target X.Y.Z`` prints, as JSON, what release X.Y.Z
published (see ``release_publication_evidence``).
``gather-tag-evidence``, ``decide-tag`` and ``check-foreign-commits`` record and decide
whether a merged release pull request may be tagged (see ``release_tag``); they exit 0 on
every decided outcome.
Only ``repin-demo``, the gather commands, ``open-release-pr`` and ``notify`` need the network.
``decide-readiness --event E [--requested-version V] --evidence FILE`` selects the
version from the trigger and prints the outcome the evidence record in FILE decides
(see ``release_readiness``).
``verify-publication --target X.Y.Z --evidence FILE`` prints the verdict on the
publication record in FILE (see ``release_publication``).
Exit status 0 on success, including every decided readiness outcome (``fail`` too) and
both publication verdicts, 2 on any failure.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import difflib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))
# A dry run writes nothing in the checkout, not even the bytecode of these imports.
sys.dont_write_bytecode = True

import release_candidate
import release_changelog
import release_demo
import release_github
import release_publication
import release_publication_evidence
import release_readiness
import release_readiness_evidence
import release_tag
import release_tag_evidence

from booley.core.atomic_files import atomic_replace_bytes
from booley.core.boundary import as_str, parse_positive_int_arg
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
_FUZZ_CARGO_LOCK = "crates/bwave/fuzz/Cargo.lock"
_CARGO_LOCKS = (_CARGO_LOCK, _FUZZ_CARGO_LOCK)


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


def _locked_version(path: str) -> Callable[[str], object]:
    def reader(text: str) -> object:
        packages = _local_bwave(_parse_toml(text, path))
        return packages[0].get("version") if packages else None

    return reader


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
        _locked_version(_CARGO_LOCK),
    ),
    Surface(
        "bwave fuzz lockfile entry",
        _FUZZ_CARGO_LOCK,
        re.compile(r'^name = "bwave"\r?\nversion = "(?P<version>[^"]*)"', re.MULTILINE),
        _locked_version(_FUZZ_CARGO_LOCK),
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

# QA's pins of the upstream PicoRV32 commit. Each must equal the demo contract's
# ``upstream_ref``, which Renovate bumps alone; ``tests/ci/test_release.py`` checks it.
UPSTREAM_PINS = (
    Surface(
        "QA mission upstream RTL pin",
        "qa/missions/picorv32/MISSION.md",
        re.compile(r"YosysHQ/picorv32 @\s+`(?P<version>[0-9a-f]{40})`"),
    ),
    Surface(
        "QA runbook upstream RTL checkout",
        "qa/shared/t3/RUNBOOK.md",
        re.compile(r"switch -q -c qa/<short> (?P<version>[0-9a-f]{40})$", re.MULTILINE),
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


def _require_only_bwave_changes(path: str, before: str, after: str, target: str) -> None:
    """Refuse a lockfile edit that changes anything but the local ``bwave`` version."""
    original = _parse_toml(before, path)
    expected = copy.deepcopy(original)
    for package in _local_bwave(expected):
        package["version"] = target
    updated = _parse_toml(after, path)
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
        f"{path}: setting version {target} would change a dependency: "
        + (", ".join(changed) or "content outside [[package]]")
    )


def _version_updates(repo: Path, target: str, surfaces: list[Surface]) -> dict[str, str]:
    """Check ``target`` and return the new text of every file it changes, ``VERSION`` last."""
    version = parse_stable_version(target)
    current = parse_stable_version(_read(repo / "VERSION").strip())
    if version <= current:
        raise ReleaseError(f"target {version} is not greater than VERSION {current}")
    originals: dict[str, str] = {}
    updated: dict[str, str] = {}
    for surface in surfaces:
        if surface.path not in originals:
            originals[surface.path] = updated[surface.path] = _read(repo / surface.path)
        updated[surface.path] = surface.set_to(updated[surface.path], target)
    for lockfile in _CARGO_LOCKS:
        _require_only_bwave_changes(lockfile, originals[lockfile], updated[lockfile], target)
    changed = [path for path in updated if updated[path] != originals[path]]
    changed.sort(key=lambda path: path == "VERSION")
    return {path: updated[path] for path in changed}


def _write_updates(repo: Path, updates: dict[str, str]) -> None:
    for path, text in updates.items():
        atomic_replace_bytes(repo / path, text.encode("utf-8"), keep_mode=True)


def set_version(repo: Path, target: str) -> list[str]:
    """Set every surface to ``target`` and return the paths written.

    Every check runs before the first write, so a refusal changes no file. ``VERSION``
    is written last: after a failed write it still names the old release, so the same
    command can be run again.
    """
    updates = _version_updates(repo, target, _surfaces(repo))
    _write_updates(repo, updates)
    return list(updates)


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
    _write_updates(repo, {path: updated[path] for path in changed})
    return changed


def disagreements(repo: Path, target: str, surfaces: list[Surface]) -> list[str]:
    """Describe every surface that does not hold exactly ``target``."""
    problems: list[str] = []
    for surface in surfaces:
        values = surface.holds(_read(repo / surface.path))
        if not values or any(value != target for value in values):
            held = ", ".join(values) or "nothing"
            problems.append(f"{surface.label} ({surface.path}) holds {held}, not {target}")
    return problems


def _check_sync(repo: Path, target: str, notes_file: Path | None) -> int:
    parse_stable_version(target)
    problems = disagreements(repo, target, _surfaces(repo))
    for problem in problems:
        print(problem, file=sys.stderr)
    if notes_file is not None:
        release_changelog.validate(repo / "CHANGELOG.md", target=target, notes_file=notes_file)
    return 2 if problems else 0


@contextlib.contextmanager
def _step(name: str, after_failure: str = "") -> Iterator[None]:
    """Name the prepare step in any failure raised inside the block."""
    try:
        yield
    except (OSError, ValueError) as exc:
        raise ReleaseError(f"prepare step {name!r} failed: {exc}{after_failure}") from exc


def _check_notes_destination(repo: Path, notes_file: Path, surfaces: list[Surface]) -> None:
    """Refuse, before any write, a notes path that cannot or must not be written."""
    destination = notes_file.resolve()
    if destination.is_dir():
        raise ReleaseError(f"notes file {notes_file} is a directory")
    ancestor = next((path for path in destination.parents if path.exists()), None)
    if ancestor is None or not ancestor.is_dir():
        raise ReleaseError(f"notes file {notes_file} has no directory it can be created in")
    if not os.access(ancestor, os.W_OK | os.X_OK):
        raise ReleaseError(f"notes file {notes_file}: directory {ancestor} is not writable")
    names = ["VERSION", "CHANGELOG.md", *(surface.path for surface in surfaces)]
    own = {(repo / name).resolve() for name in names}
    if destination in own or destination.is_relative_to((repo / "changelog.d").resolve()):
        raise ReleaseError(f"notes file {notes_file} is a file that prepare reads or writes")


def _restore_advice(repo: Path) -> str:
    return (
        f"; {repo} is partly prepared: restore CHANGELOG.md, changelog.d and the version "
        "surfaces from Git before preparing again (a used fragment that was never "
        "committed is lost)"
    )


def prepare(
    repo: Path, target: str, notes_file: Path, surfaces: list[Surface], partly: str
) -> list[str]:
    """Prepare ``repo`` for the ``target`` release and report each file touched.

    The version surfaces and the notes destination are checked first, then ``cut`` runs
    its own checks before its first write, so a failed check changes nothing. A failure
    after the cut leaves the tree partly prepared, and the error ends with ``partly``;
    a filesystem error inside ``cut`` carries ``cut``'s own restore advice.
    """
    changelog = repo / "CHANGELOG.md"
    with _step("set-version"):
        updates = _version_updates(repo, target, surfaces)
    with _step("extract"):
        _check_notes_destination(repo, notes_file, surfaces)
    with _step("cut"):
        used = release_changelog.cut(changelog, target=target)
        if not used:
            raise ReleaseError(f"no changelog fragments selected for {target}")
    with _step("set-version", partly):
        _write_updates(repo, updates)
    with _step("extract", partly):
        body = release_changelog.extract(changelog, target)
        atomic_replace_bytes(notes_file, body.encode("utf-8"), mode=None)
    with _step("check-sync", partly):
        problems = disagreements(repo, target, surfaces)
        if problems:
            raise ReleaseError("; ".join(problems))
    with _step("validate", partly):
        release_changelog.validate(changelog, target=target, notes_file=notes_file)
    return [
        *(f"cut {path}" for path in used),
        *(f"set {path}" for path in updates),
        f"notes {notes_file}",
    ]


def _copy_release_files(repo: Path, tree: Path, surfaces: list[Surface]) -> list[str]:
    """Copy every file ``prepare`` reads or writes into ``tree``; return their paths."""
    for name in {"VERSION", "CHANGELOG.md", *(surface.path for surface in surfaces)}:
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(repo / name, tree / name)
    if (repo / "changelog.d").exists():
        shutil.copytree(repo / "changelog.d", tree / "changelog.d")
    return sorted(path.relative_to(tree).as_posix() for path in tree.rglob("*") if path.is_file())


def _diff(repo: Path, tree: Path, names: list[str]) -> Iterator[bytes]:
    """The unified diff from each of ``names`` in ``repo`` to its state in ``tree``."""
    for name in names:
        before = (repo / name).read_bytes()
        after = (tree / name).read_bytes() if (tree / name).exists() else None
        if before == after:
            continue
        label = os.fsencode(name)
        lines = difflib.diff_bytes(
            difflib.unified_diff,
            io.BytesIO(before).readlines(),
            io.BytesIO(after or b"").readlines(),
            b"a/" + label,
            b"/dev/null" if after is None else b"b/" + label,
        )
        for line in lines:
            yield line if line.endswith(b"\n") else line + b"\n\\ No newline at end of file\n"


def _dry_run(repo: Path, target: str) -> None:
    """Prepare a scratch copy of ``repo``'s release files and print what would change."""
    with _step("set-version"):
        surfaces = _surfaces(repo)  # the copy is not a Git repository to search
    # A leftover scratch file (held open on Windows) must not fail a finished dry run.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as scratch:
        tree = Path(scratch) / "tree"
        notes_file = Path(scratch) / "notes.md"
        try:
            with _step("copy"):
                names = _copy_release_files(repo, tree, surfaces)
            # No restore advice: only the scratch copy is ever partly prepared.
            prepare(tree, target, notes_file, surfaces, partly="")
            # Bytes, so no console encoding or newline translation can alter the report.
            with _step("report"):
                output = [f"version {target}\n".encode(), *_diff(repo, tree, names)]
                output += [b"notes:\n", notes_file.read_bytes()]
        except ReleaseError as exc:
            # A cause raised by ``cut`` may still advise restoring files from Git.
            raise ReleaseError(
                f"{exc} (dry run on a scratch copy: {repo} was not changed, restore nothing there)"
            ) from exc
    sys.stdout.buffer.write(b"".join(output))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--repo", type=Path, default=REPOSITORY_ROOT, metavar="DIR", help="repository directory"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    preparer = commands.add_parser("prepare", help="prepare the release tree for --target")
    preparer.add_argument("--target", required=True)
    output = preparer.add_mutually_exclusive_group(required=True)
    output.add_argument("--notes-file", type=Path, help="where to write the release notes")
    output.add_argument(
        "--dry-run", action="store_true", help="print the diff and notes; change no file"
    )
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
    _add_readiness_parser(commands)
    _add_candidate_parser(commands)
    _add_tag_parser(commands)
    _add_publication_parser(commands)
    _add_github_parsers(commands)
    return parser


def _parse_optional_run_id(value: str) -> int | None:
    return None if not value.strip() else parse_positive_int_arg(value.strip())


def _add_candidate_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    run_flags = ("--tests-run-id", "--confidential-content-run-id", "--docker-publish-run-id")
    waiter = commands.add_parser("wait-candidate-validation", help="poll validation runs")
    gatherer = commands.add_parser("gather-candidate-evidence", help="print candidate evidence")
    decider = commands.add_parser(
        "decide-candidate-validation", help="decide candidate validation"
    )
    for sub in (waiter, gatherer, decider):
        sub.add_argument("--candidate", required=True)
    for flag in run_flags:
        waiter.add_argument(flag, type=parse_positive_int_arg, required=True)
        gatherer.add_argument(flag, type=_parse_optional_run_id, default=None)
    waiter.add_argument("--poll-interval", type=float, default=30.0)
    waiter.add_argument("--timeout-seconds", type=float, default=13800.0)
    gatherer.add_argument("--wait-result", default="success")
    gatherer.add_argument("--wait-output", default="completed")
    gatherer.add_argument(
        "--allow-read-only-token",
        action="store_true",
        help="skip draft-release token proof for dry runs",
    )
    decider.add_argument("--evidence", type=Path, required=True, help="evidence record JSON file")


def _add_publication_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    waiter = commands.add_parser("wait-publication", help="poll tag-triggered publication runs")
    waiter.add_argument("--target", required=True)
    waiter.add_argument("--commit", required=True)
    waiter.add_argument("--poll-interval", type=float, default=30.0)
    waiter.add_argument("--timeout-seconds", type=float, default=13200.0)
    gatherer = commands.add_parser(
        "gather-publication-evidence",
        help="print the evidence record verify-publication reads",
        description=release_publication_evidence.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    verifier = commands.add_parser(
        "verify-publication",
        help="verify that release --target is published in full",
        description=release_publication.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    for command in (gatherer, verifier):
        command.add_argument("--target", required=True)
    verifier.add_argument("--evidence", type=Path, required=True, help="evidence record JSON file")


def _add_post_merge_parsers(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    prep = commands.add_parser("prepare-tag", help="create local annotated release tag")
    prep.add_argument("--target", required=True)
    prep.add_argument("--commit", required=True)
    pusher = commands.add_parser("push-tag", help="push annotated tag once or reconcile remote")
    pusher.add_argument("--target", required=True)
    pusher.add_argument("--commit", required=True)
    pusher.add_argument("--reconcile-only", action="store_true")
    deleter = commands.add_parser("delete-branch", help="delete workflow-created release branch")
    deleter.add_argument("--pull-request", type=parse_positive_int_arg, required=True)
    deleter.add_argument("--branch", required=True)
    deleter.add_argument("--head-sha", required=True)
    deleter.add_argument("--repository", default=release_demo.BOOLEY_REPOSITORY)
    deleter.add_argument("--allow-open", action="store_true")
    merger = commands.add_parser(
        "wait-and-merge-demo-pr", help="wait for demo checks and merge the repin pull request"
    )
    merger.add_argument("--pull-request", type=parse_positive_int_arg, required=True)
    merger.add_argument("--commit", required=True)
    merger.add_argument("--poll-interval", type=float, default=30.0)
    merger.add_argument("--timeout-seconds", type=float, default=1800.0)
    demo_pins = commands.add_parser(
        "open-demo-pins-pr", help="push demo-pins branch and open its Booley pull request"
    )
    demo_pins.add_argument("--target", required=True)
    demo_pins.add_argument("--demo-commit", required=True)


def _add_github_parsers(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    opener = commands.add_parser("open-release-pr", help="push and open the release pull request")
    opener.add_argument("--target", required=True)
    opener.add_argument("--cutoff", default=None, help="Docs post-review cut-off, RFC 3339 UTC")
    notifier = commands.add_parser("notify", help="report a failed or skipped stage in an issue")
    notifier.add_argument("--stage", required=True, help="release stage, such as prepare")
    notifier.add_argument(
        "--job-result", required=True, choices=["success", "failure", "cancelled", "skipped"]
    )
    notifier.add_argument("--outcome", default="", help="readiness outcome of a successful job")
    notifier.add_argument("--reason", default="", help="reason for that outcome")
    notifier.add_argument("--version", default="", help="release version, when one was decided")
    notifier.add_argument("--run-url", required=True)
    notifier.add_argument("--assignee", required=True, help="maintainer assigned to a new issue")
    notifier.add_argument("--blocker", action="store_true", help="file as a release-blocker issue")
    notifier.add_argument("--published", default=None, help="comma-separated published surfaces")
    dispatcher = commands.add_parser(
        "dispatch-candidate-validation",
        help="verify release/<target> and dispatch validation runs",
    )
    dispatcher.add_argument("--target", required=True)
    dispatcher.add_argument("--candidate", required=True)
    status = commands.add_parser(
        "set-candidate-status", help="set a booley-release/* commit status"
    )
    status.add_argument("--candidate", required=True)
    status.add_argument("--state", required=True, choices=["success", "failure"])
    status.add_argument("--description", required=True)
    status.add_argument("--target-url", required=True)
    status.add_argument("--context", default=release_tag.CANDIDATE_STATUS)
    invalidator = commands.add_parser(
        "invalidate-release", help="mark commits failed on branch-guard and approval"
    )
    invalidator.add_argument("--commit", action="append", default=[])
    invalidator.add_argument("--description", required=True)
    invalidator.add_argument("--target-url", required=True)
    publisher = commands.add_parser(
        "publish-approval", help="revalidate and publish booley-release/approval"
    )
    publisher.add_argument("--evidence", type=Path, required=True, help="guard evidence JSON file")
    publisher.add_argument("--maintainer", required=True, help="login whose approval counts")
    publisher.add_argument("--target-url", required=True)
    _add_post_merge_parsers(commands)


def _add_readiness_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    decider = commands.add_parser("decide-readiness", help="decide whether a release proceeds")
    gatherer = commands.add_parser(
        "gather-readiness-evidence",
        help="print the evidence record decide-readiness reads",
        description=release_readiness_evidence.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    for trigger in (decider, gatherer):
        trigger.add_argument("--event", required=True, choices=["schedule", "workflow_dispatch"])
        trigger.add_argument(
            "--requested-version",
            default="",
            help="dispatched version; empty selects the next patch",
        )
    gatherer.add_argument(
        "--allow-read-only-token",
        action="store_true",
        help="skip draft-release token proof for dry runs",
    )
    decider.add_argument("--evidence", type=Path, required=True, help="evidence record JSON file")


def _add_tag_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    gatherer = commands.add_parser(
        "gather-tag-evidence",
        help="print the evidence record decide-tag reads",
        description=release_tag_evidence.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    gatherer.add_argument("--pull-request", type=parse_positive_int_arg, required=True)
    gatherer.add_argument("--version", required=True, help="the release version, X.Y.Z")
    guard_gatherer = commands.add_parser(
        "gather-guard-evidence", help="print the guard evidence record for an open release PR"
    )
    guard_gatherer.add_argument("--pull-request", type=parse_positive_int_arg, default=None)
    guard_gatherer.add_argument("--version", default=None, help="the release version, X.Y.Z")
    guard_gatherer.add_argument("--head-branch", default=None, help="release/<version> or empty")
    guard_gatherer.add_argument("--event-commit", action="append", default=[])
    decider = commands.add_parser("decide-tag", help="decide whether a release may be tagged")
    decider.add_argument("--maintainer", required=True, help="login whose approval counts")
    approval = commands.add_parser("decide-approval", help="decide booley-release/approval status")
    approval.add_argument("--maintainer", required=True, help="login whose approval counts")
    checker = commands.add_parser("check-foreign-commits", help="report non-Mergify commits")
    guard_checker = commands.add_parser(
        "decide-foreign-commits",
        help="decide foreign commits and branch tampering on a release PR",
    )
    for reader in (decider, approval, checker, guard_checker):
        reader.add_argument("--evidence", type=Path, required=True, help="evidence JSON file")


def _add_repin_parser(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    repin = commands.add_parser(
        "repin-demo",
        help="pin the Fly demo image's Sandbox Image to release --target by digest",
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


def _post_merge_write(
    args: argparse.Namespace, opener: release_readiness_evidence.Opener | None
) -> list[str] | None:
    if args.command == "prepare-tag":
        return release_github.prepare_tag(args.repo, args.target, args.commit)
    if args.command == "push-tag":
        return release_github.push_tag(
            args.repo, args.target, args.commit, reconcile_only=args.reconcile_only
        )
    if args.command == "delete-branch":
        return release_github.delete_branch(
            args.repo,
            args.pull_request,
            args.branch,
            args.head_sha,
            repository=args.repository,
            allow_open=args.allow_open,
        )
    if args.command == "wait-and-merge-demo-pr":
        return release_github.wait_and_merge_demo_pr(
            args.repo,
            args.pull_request,
            args.commit,
            poll_interval=args.poll_interval,
            timeout_seconds=args.timeout_seconds,
            opener=opener,
        )
    if args.command == "open-demo-pins-pr":
        return release_github.open_demo_pins_pr(args.repo, args.target, args.demo_commit)
    return None


def _write_command(
    args: argparse.Namespace, opener: release_readiness_evidence.Opener | None
) -> list[str]:
    """Run a command that changes something and return the lines it reports."""
    post_merge = _post_merge_write(args, opener)
    if post_merge is not None:
        return post_merge
    if args.command == "repin-demo":
        identity = release_demo.Identity(args.git_name, args.git_email)
        lines = release_demo.repin_demo(args.repo, args.target, identity, push=args.push)
    elif args.command == "open-release-pr":
        lines = release_github.open_release_pr(args.repo, args.target, cutoff=args.cutoff)
    elif args.command == "dispatch-candidate-validation":
        lines = release_github.dispatch_candidate_validation(
            args.repo, args.target, args.candidate
        )
    elif args.command == "set-candidate-status":
        lines = release_github.set_candidate_status(
            args.repo,
            args.candidate,
            args.state,
            args.description,
            args.target_url,
            context=args.context,
        )
    elif args.command == "invalidate-release":
        lines = release_github.invalidate_release_commits(
            args.repo, args.commit, args.description, args.target_url
        )
    elif args.command == "publish-approval":
        lines = release_github.publish_approval(
            args.repo, _read_record(args.evidence), args.maintainer, args.target_url, opener=opener
        )
    elif args.command == "notify":
        lines = release_github.notify(
            args.repo,
            args.stage,
            args.job_result,
            args.outcome,
            args.reason,
            args.version,
            args.run_url,
            args.assignee,
            blocker=args.blocker,
            published=args.published,
        )
    elif args.command == "update-demo-pins":
        lines = [f"set {path}" for path in update_demo_pins(args.repo, args.commit)]
    else:
        lines = [f"set {path}" for path in set_version(args.repo, args.target)]
    return lines


def _run_prepare(args: argparse.Namespace) -> None:
    if args.dry_run:
        _dry_run(args.repo, args.target)
        return
    with _step("set-version"):
        surfaces = _surfaces(args.repo)
    partly = _restore_advice(args.repo)
    for line in prepare(args.repo, args.target, args.notes_file, surfaces, partly):
        print(line)


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Build a JSON object, refusing a key whose earlier value would be lost."""
    fields: dict[str, object] = {}
    for key, value in pairs:
        if key in fields:
            raise ReleaseError(f"repeated key {key!r}")
        fields[key] = value
    return fields


def _read_record(evidence: Path) -> object:
    """Read an evidence record, refusing a repeated key."""
    text = _read(evidence)
    try:
        record = json.loads(text, object_pairs_hook=_unique_keys)
    except ReleaseError as exc:
        raise ReleaseError(f"{evidence}: {exc}") from exc
    except (ValueError, RecursionError) as exc:
        raise ReleaseError(f"{evidence}: not valid JSON ({exc})") from exc
    return record


def _decide_readiness(evidence: Path, event: str, requested: str) -> int:
    record = _read_record(evidence)
    decision = release_readiness.decide(record, event, requested, datetime.now(UTC))
    for line in decision.lines():
        print(line)
    return 0


def _gather_readiness_evidence(
    args: argparse.Namespace, opener: release_readiness_evidence.Opener | None
) -> int:
    record = release_readiness_evidence.gather(
        args.repo,
        args.event,
        args.requested_version,
        opener,
        require_draft_access=not args.allow_read_only_token,
    )
    print(json.dumps(record, indent=2))
    return 0


def _tag_command(
    args: argparse.Namespace, opener: release_readiness_evidence.Opener | None
) -> int:
    if args.command == "gather-tag-evidence":
        record = release_tag_evidence.gather(args.pull_request, args.version, opener)
        lines = [json.dumps(record, indent=2)]
    elif args.command == "gather-guard-evidence":
        record = release_tag_evidence.gather_guard(
            args.pull_request,
            args.version,
            head_branch=args.head_branch,
            event_commits=args.event_commit,
            opener=opener,
        )
        lines = [json.dumps(record, indent=2)]
    elif args.command == "decide-tag":
        lines = release_tag.decide(_read_record(args.evidence), args.maintainer).lines()
    elif args.command == "decide-approval":
        lines = release_tag.decide_approval(_read_record(args.evidence), args.maintainer).lines()
    elif args.command == "decide-foreign-commits":
        lines = release_tag.decide_foreign_guard(_read_record(args.evidence))
    else:
        lines = release_tag.check_foreign(_read_record(args.evidence))
    print("\n".join(lines))
    return 0


def _publication_command(
    args: argparse.Namespace,
    opener: release_readiness_evidence.Opener | None,
    run: release_publication_evidence.Runner | None,
) -> int:
    if args.command == "wait-publication":
        lines = release_publication_evidence.wait(
            args.target,
            args.commit,
            poll_interval=args.poll_interval,
            timeout_seconds=args.timeout_seconds,
            opener=opener,
        )
        print("\n".join(lines))
    elif args.command == "verify-publication":
        verdict = release_publication.verify(_read_record(args.evidence), args.target)
        print("\n".join(verdict.lines()))
    else:
        record = release_publication_evidence.gather(args.target, opener, run)
        print(json.dumps(record, indent=2))
    return 0


def _candidate_command(
    args: argparse.Namespace, opener: release_readiness_evidence.Opener | None
) -> int:
    run_ids = {
        "tests_run": getattr(args, "tests_run_id", None),
        "confidential_content_run": getattr(args, "confidential_content_run_id", None),
        "docker_publish_run": getattr(args, "docker_publish_run_id", None),
    }
    if args.command == "wait-candidate-validation":
        lines = release_candidate.wait(
            args.candidate,
            run_ids,
            poll_interval=args.poll_interval,
            timeout_seconds=args.timeout_seconds,
            opener=opener,
        )
    elif args.command == "gather-candidate-evidence":
        wait_status = release_candidate.wait_status_from_job(args.wait_result, args.wait_output)
        record = release_candidate.gather(
            args.candidate, run_ids, wait_status=wait_status, opener=opener
        )
        lines = [json.dumps(record, indent=2)]
    else:
        lines = release_candidate.decide(_read_record(args.evidence), args.candidate).lines()
    print("\n".join(lines))
    return 0


_CANDIDATE_COMMANDS = (
    "wait-candidate-validation",
    "gather-candidate-evidence",
    "decide-candidate-validation",
)
_TAG_COMMANDS = (
    "gather-tag-evidence",
    "gather-guard-evidence",
    "decide-tag",
    "decide-approval",
    "check-foreign-commits",
    "decide-foreign-commits",
)
_RECORD_COMMANDS = (
    *_CANDIDATE_COMMANDS,
    *_TAG_COMMANDS,
    "wait-publication",
    "gather-publication-evidence",
    "verify-publication",
)


def _record_command(
    args: argparse.Namespace,
    opener: release_readiness_evidence.Opener | None,
    run: release_publication_evidence.Runner | None,
) -> int:
    if args.command in _CANDIDATE_COMMANDS:
        return _candidate_command(args, opener)
    if args.command in _TAG_COMMANDS:
        return _tag_command(args, opener)
    return _publication_command(args, opener, run)


def main(
    argv: list[str] | None = None,
    *,
    opener: release_readiness_evidence.Opener | None = None,
    run: release_publication_evidence.Runner | None = None,
) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "check-sync":
            return _check_sync(args.repo, args.target, args.notes_file)
        if args.command == "decide-readiness":
            return _decide_readiness(args.evidence, args.event, args.requested_version)
        if args.command == "gather-readiness-evidence":
            return _gather_readiness_evidence(args, opener)
        if args.command in _RECORD_COMMANDS:
            return _record_command(args, opener, run)
        if args.command == "prepare":
            _run_prepare(args)
        else:
            for line in _write_command(args, opener):
                print(line)
    except (
        ChangelogError,
        ReleaseError,
        release_demo.RepinError,
        release_github.GitHubWriteError,
        release_publication.PublicationError,
        release_readiness.ReadinessError,
        release_readiness_evidence.EvidenceError,
        OSError,
        UnicodeError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
