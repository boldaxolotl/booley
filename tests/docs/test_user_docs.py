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


_RETIRED_LAYOUT = re.compile(
    r"stealth|versioned booley director|paired checkout|\.booley/cores"
    r"|ignore_native_cores|booley-worktree/",
    re.IGNORECASE,
)
_RETIRED_LAYOUT_SCOPE = (
    "docs/user",
    "website/docs/docs",
    "src/booley/data",
    "qa",
    "docs/GLOSSARY.md",
    "GLOSSARY-MAP.md",
)


def test_user_facing_text_names_no_stealth_layout() -> None:
    """User docs, skills, QA text, glossaries and the site index describe one tracked `.booley/`."""
    hits: list[str] = []
    for path in source_checkout_files(ROOT, *_RETIRED_LAYOUT_SCOPE):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError:
            continue
        hits += [
            f"{path.relative_to(ROOT).as_posix()}:{number}"
            for number, line in enumerate(lines, 1)
            if _RETIRED_LAYOUT.search(line)
        ]

    assert hits == []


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
