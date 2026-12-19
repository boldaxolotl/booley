"""Collapsed ``<details markdown>`` callouts in docs/user/ have valid markup and resolving links.

Rule 26 of docs/internals/USER_DOCS_PRINCIPLES.md keeps short variant
differences inline and lets longer variant-specific blocks use an optional
collapsed ``<details markdown>`` callout. This guard checks every remaining
collapsed callout for block formatting, closure, non-empty summary/body, and
link resolution without enforcing mandatory variant placement or fixed labels.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
from markdown_it import MarkdownIt
from tests.docs import test_links as _doc_links

ROOT = Path(__file__).resolve().parents[2]
USER_DOC_DIR = ROOT / "docs/user"

_SUMMARY = re.compile(r"^\s*<summary>(.*)</summary>\s*$")
_FENCE = re.compile(r"^ *(```+|~~~+)(.*)$")
_DETAILS = "<details markdown>"


def _check_link(href: str, text: str, doc: str) -> str | None:
    parts = urlsplit(href)
    if not parts.scheme and not parts.netloc and not parts.path:
        fragment = unquote(parts.fragment)
        if fragment and fragment not in _doc_links._text_anchors(text):
            return f"unresolved link '{href}' (missing anchor #{fragment})"
        return None
    try:
        target = _doc_links._repository_path(USER_DOC_DIR / doc, href)
    except ValueError as exc:
        return f"unresolved link '{href}' ({exc})"
    if target is not None and (reason := _doc_links._destination_failure(target, href)):
        return f"unresolved link '{href}' ({reason})"
    return None


def _unresolved_links(body: str, text: str, doc: str) -> list[str]:
    md = MarkdownIt()
    env: dict[str, object] = {}
    md.parse(text, env)
    problems: list[str] = []
    for token in md.parse(body, env):
        for child in token.children or []:
            if child.type != "link_open":
                continue
            href = child.attrGet("href")
            if isinstance(href, str) and (error := _check_link(href, text, doc)):
                problems.append(error)
    return problems


def _advance_fence(line: str, fence: str | None) -> tuple[str | None, bool]:
    """Update fence state for ``line`` and report whether ``line`` is inside/on a fence."""
    match = _FENCE.match(line)
    if fence:
        closes = bool(match and match.group(1).startswith(fence) and not match.group(2).strip())
        return (None if closes else fence), True
    if match:
        return match.group(1), True
    return None, False


def _find_closing_details(lines: list[str], start: int) -> int | None:
    """Return the index of the closing ``</details>`` outside fenced code blocks."""
    fence: str | None = None
    for index in range(start, len(lines)):
        fence, in_fence = _advance_fence(lines[index], fence)
        if in_fence:
            continue
        if "<details" in lines[index]:
            return None
        if lines[index].strip() == "</details>":
            return index
    return None


def _formatting_problems(lines: list[str], start: int, end: int) -> list[str]:
    """Return block-formatting problems of the callout on ``lines[start:end + 1]``."""
    problems: list[str] = []
    details = start - 1
    if details < 0 or lines[details] != _DETAILS:
        problems.append(f"put '{_DETAILS}' at column 0 on the line before the summary")
        return problems
    if details > 0 and lines[details - 1].strip():
        problems.append(f"leave a blank line before '{_DETAILS}'")
    if start + 1 >= end or lines[start + 1].strip():
        problems.append("leave a blank line after the summary")
    if not "\n".join(lines[start + 1 : end]).strip():
        problems.append("callout body must not be empty")
    if end - 1 > start and lines[end - 1].strip():
        problems.append("leave a blank line before '</details>'")
    if lines[end] != "</details>":
        problems.append("put '</details>' at column 0")
    if end + 1 < len(lines) and lines[end + 1].strip():
        problems.append("leave a blank line after '</details>'")
    return problems


def _check_summary_callout(
    lines: list[str], index: int, label: str, text: str, doc: str
) -> list[str]:
    where = f"docs/user/{doc}:{index + 1}"
    if not label:
        return [f"{where}: summary label must not be empty"]
    end = _find_closing_details(lines, index + 1)
    if end is None:
        return [f"{where}: '{label}' callout has no closing '</details>'"]
    body = "\n".join(lines[index + 1 : end])
    issues = [*_formatting_problems(lines, index, end), *_unresolved_links(body, text, doc)]
    return [f"{where}: '{label}' callout: {issue}" for issue in issues]


def callout_problems(text: str, doc: str) -> list[str]:
    """Return one message per collapsed-callout defect in ``text`` (``docs/user/<doc>``)."""
    lines = text.splitlines()
    problems: list[str] = []
    fence: str | None = None
    for index, line in enumerate(lines):
        fence, in_fence = _advance_fence(line, fence)
        if in_fence:
            continue
        where = f"docs/user/{doc}:{index + 1}"
        summary = _SUMMARY.match(line)
        if summary:
            problems.extend(
                _check_summary_callout(lines, index, summary.group(1).strip(), text, doc)
            )
            continue
        if "<summary" in line:
            problems.append(f"{where}: put '<summary>label</summary>' alone on its line")
            continue
        if "<details" in line:
            next_line = lines[index + 1] if index + 1 < len(lines) else ""
            if not _SUMMARY.match(next_line) and "<summary" not in next_line:
                problems.append(
                    f"{where}: '<details>' must be followed by '<summary>label</summary>'"
                )
    return problems


def _callout(label: str, body: str, *, indent: str = "") -> str:
    """Return a well-formed callout document around ``body``."""
    return (
        f"Baseline text.\n\n{indent}{_DETAILS}\n{indent}<summary>{label}</summary>\n\n"
        f"{body}\n\n</details>\n\nMore text.\n"
    )


@pytest.mark.parametrize(
    "link",
    [
        "[Commercial EDA](SANDBOX.md#commercial-eda-provisioning)",
        "[Commercial EDA](https://booley.dev/docs/sandbox/#commercial-eda-provisioning)",
        "[Here](#baseline-section)",
        "[External](https://example.com/path)",
    ],
)
def test_variant_link_forms_resolve(link: str) -> None:
    text = "# Baseline section\n\n" + _callout("Notes", f"Text. {link}")
    assert callout_problems(text, "X.md") == []


def test_indented_callout_fails() -> None:
    text = _callout("On Windows", "Text.", indent="    ")
    [problem] = callout_problems(text, "X.md")
    assert "put '<details markdown>' at column 0" in problem


def test_callout_without_blank_lines_fails() -> None:
    text = (
        "Baseline.\n\n<details markdown>\n<summary>On Windows</summary>\n"
        "Text.\n</details>\n\nMore.\n"
    )
    problems = callout_problems(text, "X.md")
    assert any("blank line after the summary" in problem for problem in problems)
    assert any("blank line before '</details>'" in problem for problem in problems)


def test_callout_without_outer_blank_lines_fails() -> None:
    text = (
        "Baseline.\n<details markdown>\n<summary>On Windows</summary>\n\n"
        "Text.\n\n</details>\nMore.\n"
    )
    problems = callout_problems(text, "X.md")
    assert any("blank line before '<details markdown>'" in problem for problem in problems)
    assert any("blank line after '</details>'" in problem for problem in problems)


def test_unclosed_callout_fails() -> None:
    text = "Baseline.\n\n<details markdown>\n<summary>On Windows</summary>\n\nText.\n"
    [problem] = callout_problems(text, "X.md")
    assert "no closing '</details>'" in problem


def test_unclosed_callout_before_closed_callout_fails() -> None:
    text = "Baseline.\n\n<details markdown>\n<summary>First</summary>\n\nUnclosed.\n\n" + _callout(
        "Second", "Closed."
    )
    [problem] = callout_problems(text, "X.md")
    assert "'First' callout has no closing '</details>'" in problem


def test_empty_callout_body_fails() -> None:
    text = "Baseline.\n\n<details markdown>\n<summary>Notes</summary>\n\n</details>\n"
    [problem] = callout_problems(text, "X.md")
    assert "callout body must not be empty" in problem


def test_reference_link_defined_outside_callout_is_checked() -> None:
    bad = _callout("Notes", "See [guide][missing].") + "\n[missing]: NOPE.md\n"
    [problem] = callout_problems(bad, "X.md")
    assert "unresolved link 'NOPE.md'" in problem
    good = _callout("Notes", "See [guide][sandbox].") + "\n[sandbox]: SANDBOX.md\n"
    assert callout_problems(good, "X.md") == []


def test_empty_summary_label_fails() -> None:
    [problem] = callout_problems(_callout("", "Text."), "X.md")
    assert "summary label must not be empty" in problem


def test_callout_example_inside_a_code_fence_is_ignored() -> None:
    text = "```markdown\n<details markdown>\n<summary>On windows</summary>\n```\n"
    assert callout_problems(text, "X.md") == []


def test_fence_with_info_string_does_not_end_a_code_block() -> None:
    text = "```markdown\n```text\n<summary>On windows</summary>\n```\n"
    assert callout_problems(text, "X.md") == []


def test_closing_details_inside_code_fence_is_ignored() -> None:
    body = "Example:\n\n```markdown\n</details>\n```"
    assert callout_problems(_callout("Example", body), "X.md") == []


@pytest.mark.parametrize(
    "line",
    ["<details markdown><summary>On windows</summary>", '<summary class="x">On windows</summary>'],
)
def test_summary_not_alone_on_its_line_fails(line: str) -> None:
    [problem] = callout_problems(f"Baseline.\n\n{line}\n", "X.md")
    assert problem == "docs/user/X.md:3: put '<summary>label</summary>' alone on its line"


@pytest.mark.parametrize("doc", sorted(USER_DOC_DIR.glob("*.md")), ids=lambda path: path.name)
def test_user_doc_variant_callouts(doc: Path) -> None:
    assert callout_problems(doc.read_text(encoding="utf-8"), doc.name) == []


def test_any_summary_label_without_variant_link_passes() -> None:
    for label in ("With Yosys", "On Windows", "Notes"):
        assert callout_problems(_callout(label, "Short note without links."), "X.md") == []


def test_broken_link_inside_callout_fails() -> None:
    cases = [
        "See [missing](NOPE.md).",
        "See [bad anchor](SANDBOX.md#no-such-anchor).",
        "See [bad same-page](#no-such-anchor).",
        "See [bad site](https://booley.dev/docs/nope/).",
        "See [bad site anchor](https://booley.dev/docs/sandbox/#no-such-anchor).",
        "See [escape](../../../outside.md).",
    ]
    for body in cases:
        problems = callout_problems(_callout("With Verilator", body), "X.md")
        assert problems, f"expected broken-link failure for: {body}"
        assert all("unresolved link" in problem for problem in problems)


def test_details_without_summary_fails() -> None:
    text = "Baseline.\n\n<details markdown>\n\nBody.\n\n</details>\n"
    problems = callout_problems(text, "X.md")
    assert len(problems) == 1, f"expected missing-summary failure, got: {problems}"
    assert "<summary>" in problems[0]
