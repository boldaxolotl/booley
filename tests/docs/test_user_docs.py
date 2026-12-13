"""docs/user/ Markdown renders the same on GitHub and on the project site.

The site (website/hooks/user_docs.py, ADR 0081) renders the user docs with
Python-Markdown, which needs list-item block content indented four spaces;
GitHub accepts less. The hook also rewrites links so they work on the site.
The Sandbox and reference docs name no VS Code route into the Sandbox (#5374).
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path, PurePosixPath

import pytest
from tests.source_checkout_support import source_checkout_files

from booley.runtime.docs_links import SITE_URL

ROOT = Path(__file__).resolve().parents[2]
_MARKER = re.compile(r"^( *)(?:[-*+]|\d+[.)]) +\S")
_FENCE = re.compile(r"^ *(```+|~~~+)")
_NO_VS_CODE_DOCS = (
    "docs/user/SANDBOX.md",
    "docs/user/DOCTOR.md",
    "docs/user/CONFIG.md",
    "docs/user/CLI-REFERENCE.md",
    "docs/user/FLOW_REFERENCE.md",
    "docs/user/FLOW-SIM.md",
    "src/booley/data/cheatsheet.md",
)


def _shallow_list_blocks(text: str) -> list[int]:
    """Return line numbers of list-item blocks indented under 4 spaces past their marker.

    A block starts after a blank line, or is a fence, table, quote, or nested
    list. Wrapped paragraph lines are lazy continuations and may sit anywhere.
    """
    offenders: list[int] = []
    markers: list[int] = []  # indents of the open list items, innermost last
    fence = None
    after_blank = True
    for number, line in enumerate(text.splitlines(), 1):
        fence_match = _FENCE.match(line)
        if fence:
            fence = None if fence_match and fence_match.group(1).startswith(fence) else fence
            continue
        if not line.strip():
            after_blank = True
            continue
        indent = len(line) - len(line.lstrip(" "))
        marker = _MARKER.match(line)
        block = after_blank or marker or fence_match or line.lstrip()[0] in "|>"
        while block and markers and indent <= markers[-1]:
            markers.pop()
        if block and markers and indent < markers[-1] + 4:
            offenders.append(number)
        if marker:
            markers.append(indent)
        if fence_match:
            fence = fence_match.group(1)
        after_blank = False
    return offenders


def test_detector_flags_shallow_blocks_only() -> None:
    text = (
        "1. step\n"
        "   wrapped line\n"  # lazy continuation: fine
        "\n"
        "   ```bash\n"  # line 4: fence 3 spaces under an ordered item
        "   echo\n"
        "   ```\n"
        "- item\n"
        "    | a |\n"  # 4 spaces: fine
        "  - nested\n"  # line 9: nested list 2 spaces under a bullet
    )

    assert _shallow_list_blocks(text) == [4, 9]


@pytest.mark.parametrize("doc", sorted((ROOT / "docs/user").glob("*.md")), ids=lambda p: p.name)
def test_user_doc_list_blocks_are_indented_four_spaces(doc: Path) -> None:
    assert _shallow_list_blocks(doc.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("doc", _NO_VS_CODE_DOCS)
def test_listed_docs_name_no_vs_code_route(doc: str) -> None:
    # T3 Code's button for opening files in a host editor is host-editor wording.
    text = (ROOT / doc).read_text(encoding="utf-8").replace("**Open in VS Code**", "")

    assert (
        re.findall(r"VS\s?Code|Dev\s+Containers?|Codespaces?|Reopen\s+in\s+Container", text) == []
    )


def test_user_facing_text_names_no_stealth_layout() -> None:
    scope = "docs/user website/docs/docs src/booley/data qa docs/GLOSSARY.md GLOSSARY-MAP.md"
    retired = re.compile(
        r"stealth|versioned booley director|paired checkout|\.booley/cores"
        r"|ignore_native_cores|booley-worktree/",
        re.IGNORECASE,
    )
    hits = [
        path.relative_to(ROOT).as_posix()
        for path in source_checkout_files(ROOT, *scope.split())
        if retired.search(path.read_text(encoding="utf-8", errors="replace"))
    ]
    assert not hits, hits


# Common Booley State paths distinctive enough to flag without a ``.booley/`` prefix.
_DISTINCTIVE_OLD_COMMON = (
    "job_logs",
    "runtime/jobs",
    "runtime/resources",
    "runtime/doctor",
    ".runtime/compiler-cache",
    ".runtime/transcripts",
    "setup-evidence",
    "reviewer-evidence",
    "reviewer-state",
    "result-cache",
)


def _old_booley_dir_path() -> re.Pattern[str]:
    """Match any moved Booley Directory path at its pre-split location (ADR 0111)."""
    from booley.core.booley_dir_parts import MOVED_BOOLEY_DIR_PATHS as MOVED

    moved = "|".join(re.escape(k.rstrip("/")) for k in sorted(MOVED, key=len, reverse=True))
    common = "|".join(re.escape(k.rstrip("/")) for k, n in MOVED.items() if n.part == "common")
    bare = "|".join(re.escape(old) for old in _DISTINCTIVE_OLD_COMMON)
    return re.compile(
        rf"(?:\.booley/|\$\{{?BOOLEY_DIR\}}?/|<booley_dir>/)(?:{moved})(?![\w.-])"
        rf"|(?<=`)(?:{common})/"
        rf"|(?<!common/)(?<![\w.-])(?:{bare})(?![\w-])"
    )


# Lines that intentionally name a pre-move path to test stale-target repair.
_ALLOWED_STALE_PATH_FRAGMENTS = (
    ("qa/missions/uart/MISSION.md", "`.booley/AGENTS.md`, then rerun `booley worktree prepare`"),
)


def test_docs_and_skills_name_no_old_booley_dir_path() -> None:
    """Docs, cheatsheet, skills, templates and QA name moved paths under new folders (#7273)."""
    scope = (
        "docs/user/*.md docs/internals/*.md docs/GLOSSARY.md website/docs/docs/**/*.md"
        " src/booley/data/*.md src/booley/data/**/*.md src/booley/data/**/*.toml"
    )
    old = _old_booley_dir_path()
    hits = [
        f"{rel}:{number}: {line.strip()}"
        for path in source_checkout_files(ROOT, *scope.split(), "qa/*.md", "qa/**/*.md")
        for rel in (path.relative_to(ROOT).as_posix(),)
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if old.search(line)
        and not any(rel == p and frag in line for p, frag in _ALLOWED_STALE_PATH_FRAGMENTS)
    ]
    assert not hits, "\n".join(hits)


_DOCTOR_TEXT = sorted(
    {
        *(ROOT / "docs/user").glob("*.md"),
        ROOT / "src/booley/data/cheatsheet.md",
        *(ROOT / "src/booley/data/skills").rglob("*.md"),
        *(ROOT / "qa").rglob("*.md"),
    }
)
# Doctor is two commands, one per side (ADR 0107): host diagnosis is `booley host doctor`.
_ONE_DOCTOR_FOR_BOTH_SIDES = re.compile(
    r"context-aware|whichever side|\b(?:from|on|works on) (?:each|either|both) sides?\b"
    r"|\beach side checks|host[- ]side (?:`booley doctor`|doctor)"
    r"|(?<!booley )\bhost:? (?:final plain )?(?:`booley doctor|doctor\b)"
    r"|`booley doctor[^`]*`[^.\n]{0,20}\b(?:on|in) (?:the |a )?\**host\b"
    r"|\bdoctor (?:once )?on the \**host|`booley doctor`[^.\n]*checks the host",
    re.IGNORECASE,
)


@pytest.mark.parametrize("doc", _DOCTOR_TEXT, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_doctor_text_names_one_command_per_side(doc: Path) -> None:
    lines = doc.read_text(encoding="utf-8").splitlines()
    # A sentence may wrap, so each line is read with the one before it.
    windows = [f"{before} {line}" for before, line in zip(["", *lines], lines, strict=False)]
    assert [
        line
        for line in windows
        if "doctor" in line.lower() and _ONE_DOCTOR_FOR_BOTH_SIDES.search(line)
    ] == []


def _hook():
    spec = importlib.util.spec_from_file_location(
        "site_user_docs_hook", ROOT / "website/hooks/user_docs.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_USER = "docs/user"
_INTERNALS = "docs/internals"


@pytest.mark.parametrize(
    ("base", "target", "expected"),
    [
        (_USER, "TESTS.md#seeds-seed-default_seed", "TESTS.md#seeds-seed-default_seed"),
        (
            _USER,
            "../internals/CONTRIBUTING.md#getting-set-up",
            "{blob}docs/internals/CONTRIBUTING.md#getting-set-up",
        ),
        (_USER, "../../README.md", "{blob}README.md"),
        (
            _USER,
            "https://github.com/boldaxolotl/Booley/blob/main/docs/user/USAGE.md#a",
            "USAGE.md#a",
        ),
        (_USER, f"{SITE_URL}docs/usage/#a", "USAGE.md#a"),
        (_USER, f"{SITE_URL}docs/assets/x.png", "assets/x.png"),
        (_USER, f"{SITE_URL}#limitations", f"{SITE_URL}#limitations"),  # not a user doc
        # A published contributor doc stays on the site too.
        (_USER, "../internals/ARCHITECTURE.md#overview", "ARCHITECTURE.md#overview"),
        (
            _USER,
            "https://github.com/boldaxolotl/Booley/blob/main/docs/internals/ARCHITECTURE.md#overview",
            "ARCHITECTURE.md#overview",
        ),
        # docs/internals/ARCHITECTURE.md links published files on the site, the rest on GitHub.
        (_INTERNALS, "../user/USAGE.md#a", "USAGE.md#a"),
        (_INTERNALS, "../user/assets/architecture.svg", "assets/architecture.svg"),
        (_INTERNALS, "ARCHITECTURE.md#overview", "ARCHITECTURE.md#overview"),
        (
            _INTERNALS,
            "CONTRIBUTING.md#getting-set-up",
            "{blob}docs/internals/CONTRIBUTING.md#getting-set-up",
        ),
    ],
)
def test_hook_points_doc_links_where_they_work_on_the_site(
    base: str, target: str, expected: str
) -> None:
    hook = _hook()
    expected = expected.format(blob=hook.GITHUB_BLOB)

    rewritten = hook.rewrite_links(f"[x]({target})", PurePosixPath(base))

    assert rewritten == f"[x]({expected})"


def test_hook_leaves_fenced_code_alone() -> None:
    fenced = "```\n[w](../internals/CONTRIBUTING.md)\n```"

    assert _hook().rewrite_links(fenced, PurePosixPath("docs/user")) == fenced


def test_hook_rejects_site_links_to_unpublished_docs() -> None:
    with pytest.raises(ValueError, match="no published user doc"):
        _hook().rewrite_links(f"[x]({SITE_URL}docs/nope/)", None)
