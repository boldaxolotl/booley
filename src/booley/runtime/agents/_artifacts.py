"""Agent call artifacts: paths, prompt sidecars, and Markdown transcripts.

The transcript renderers share no mutable state with the backends: they only
consume files, strings, and event dicts the backends already produced.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, NamedTuple

from booley.core.directories import make_directories
from booley.core.models import AgentArtifactPaths, AgentCallParams
from booley.core.timefmt import compact_utc_now, utc_now_rfc3339
from booley.runtime.session_paths import RUNTIME_DIR, logs_runtime_dir

logger = logging.getLogger(__name__)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _prompt_base_path(transcript_path: Path) -> Path:
    """Return the sidecar base path for a transcript path."""
    if transcript_path.suffix:
        return transcript_path.with_suffix("")
    return transcript_path


def adjacent_artifact_paths(transcript_path: Path | None) -> AgentArtifactPaths:
    """Default standalone artifacts beside an explicitly supplied transcript."""
    if transcript_path is None:
        return AgentArtifactPaths()
    base = _prompt_base_path(transcript_path)
    return AgentArtifactPaths(
        base.with_suffix(".prompt.json"),
        base.with_suffix(".prompt.md"),
        transcript_path.with_suffix(".md"),
    )


def _format_markdown(record: dict[str, Any]) -> str:
    lines = ["# Actual Prompt Sent", "", "```text", record["full_prompt"], "```", ""]
    return "\n".join(lines)


def write_prompt_artifacts(
    paths: AgentArtifactPaths,
    *,
    system_prompt: str | None,
    user_prompt: str,
    full_prompt: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Write JSON and Markdown prompt sidecars next to a transcript.

    This is deliberately best-effort: prompt logging must never change solver
    behavior or fail an otherwise valid run.
    """
    if paths.prompt_json is None and paths.prompt_markdown is None:
        return

    system_text = system_prompt or ""
    full_text = (
        full_prompt
        if full_prompt is not None
        else (f"{system_text}\n\n---\n\n{user_prompt}" if system_text else user_prompt)
    )
    record = {
        "type": "agent_prompt",
        "timestamp": utc_now_rfc3339(),
        "metadata": metadata or {},
        "system_prompt": system_text,
        "user_prompt": user_prompt,
        "full_prompt": full_text,
        "system_sha256": _sha256(system_text),
        "user_sha256": _sha256(user_prompt),
        "full_sha256": _sha256(full_text),
        "system_chars": len(system_text),
        "user_chars": len(user_prompt),
        "full_chars": len(full_text),
    }

    try:
        if paths.prompt_json is not None:
            make_directories(paths.prompt_json.parent)
            paths.prompt_json.write_text(
                json.dumps(record, indent=2, default=str) + "\n", encoding="utf-8"
            )
        if paths.prompt_markdown is not None:
            make_directories(paths.prompt_markdown.parent)
            paths.prompt_markdown.write_text(_format_markdown(record), encoding="utf-8")
    except OSError:
        logger.warning("Failed to write prompt artifacts for %s", paths.prompt_json)


HUMAN_LOGS_DIR = "human-logs"


def human_readable_sidecar_path(source_path: Path, suffix: str) -> Path:
    """Return the Markdown sidecar path for a runtime artifact.

    Run-time artifacts live under ``.runtime``. Their rendered Markdown
    copies belong under the parallel ``human-logs`` tree so people can browse
    readable logs without digging through machine state.
    """
    source_path = Path(source_path)
    parts = list(source_path.parts)
    try:
        runtime_index = parts.index(RUNTIME_DIR)
    except ValueError:
        return source_path.with_suffix(suffix)

    parts[runtime_index] = HUMAN_LOGS_DIR
    return Path(*parts).with_suffix(suffix)


def _fallback_prompt_path(label: str | None) -> Path | None:
    """Return a fallback prompt path when transcript logging is disabled."""
    logs_dir = os.environ.get("BOOLEY_LOGS_DIR")
    if not logs_dir:
        return None
    runtime_dir = (
        Path(os.environ.get("BOOLEY_RUNTIME_DIR", ""))
        if os.environ.get("BOOLEY_RUNTIME_DIR")
        else logs_runtime_dir(logs_dir)
    )
    label = label or "agent"
    safe_label = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in label)
    stamp = compact_utc_now(microseconds=True)
    return runtime_dir / "prompts" / f"{safe_label}-{stamp}.jsonl"


def resolve_agent_artifacts(
    transcript_path: Path | None, *, label: str | None = None
) -> AgentArtifactPaths:
    """Resolve canonical machine and human log destinations for one attempt."""
    prompt_source = transcript_path or _fallback_prompt_path(label)
    paths = adjacent_artifact_paths(prompt_source)
    if prompt_source is None:
        return paths
    base = prompt_source.with_suffix("") if prompt_source.suffix else prompt_source
    return replace(
        paths,
        prompt_markdown=human_readable_sidecar_path(base, ".prompt.md"),
        transcript_markdown=(
            human_readable_sidecar_path(transcript_path, ".md") if transcript_path else None
        ),
    )


def configure_agent_call(params: AgentCallParams) -> AgentCallParams:
    """Bind Booley execution policy without mutating a shared backend instance."""
    return replace(params, artifact_paths=partial(resolve_agent_artifacts, label=params.label))


def transcript_path_for_attempt(base_path: Path | None, attempt: int) -> Path | None:
    """Return transcript path with -retryN suffix for retries."""
    if base_path is None:
        return None
    if attempt <= 1:
        return base_path
    return base_path.with_name(f"{base_path.stem}-retry{attempt}{base_path.suffix}")


# Run-indexed transcript stems produced by developer crash-recovery rotation
# (developer.py::_detect_crash_recovery): run_NNN, optionally with -retryN.
_RUN_INDEXED_STEM_RE = re.compile(r"^(?P<run>run_\d+)(?P<retry>-retry\d+)?$")


def transcript_path_for_label(base_path: Path | None, label: str | None) -> Path | None:
    """Derive per-invocation transcript path from label.

    Multi-invocation specialists (e.g. reviewer's per-category labels)
    pass different labels so their
    transcripts don't overwrite each other.
    Preserves any -retryN suffix already present in the base path.

    Run-indexed base paths (``run_NNN[-retryN].jsonl``) keep their run tag so
    crash-recovery rotation survives relabeling: ``run_003.jsonl`` + label
    ``developer`` -> ``developer.run_003.jsonl`` (previously the label replaced
    the stem, so every run overwrote ``developer.jsonl``).
    """
    if base_path is None or not label:
        return base_path
    stem = base_path.stem
    run_match = _RUN_INDEXED_STEM_RE.match(stem)
    if run_match:
        run_tag = run_match.group("run")
        retry_tag = run_match.group("retry") or ""
        return base_path.parent / f"{label}.{run_tag}{retry_tag}{base_path.suffix}"
    retry_tag = ""
    if "-retry" in stem:
        retry_tag = stem[stem.index("-retry") :]
    return base_path.parent / f"{label}{retry_tag}{base_path.suffix}"


def _claude_md_prompt_lines(entry: dict) -> list[str]:
    """Markdown for a ``prompt`` transcript entry (system + user prompts)."""
    lines: list[str] = []
    sys_prompt = entry.get("system_prompt", "")
    usr_prompt = entry.get("user_prompt", "")
    if sys_prompt:
        lines.append("# System Prompt\n")
        lines.append(f"```\n{sys_prompt}\n```\n")
    if usr_prompt:
        lines.append("# User Prompt\n")
        lines.append(f"```\n{usr_prompt}\n```\n")
    lines.append("---\n")
    return lines


def _claude_md_block_lines(block: dict) -> list[str]:
    """Markdown for a single assistant content block, keyed on its type."""
    lines: list[str] = []
    btype = block.get("type", "")
    if btype == "TextBlock":
        text = block.get("text", "")
        if text:
            for text_line in text.splitlines():
                lines.append(f"> {text_line}")
            lines.append("")
    elif btype == "ToolUseBlock":
        name = block.get("name", "?")
        inp = block.get("input", {})
        if isinstance(inp, dict):
            short_keys = {
                k: (v[:200] + "..." if isinstance(v, str) and len(v) > 200 else v)
                for k, v in inp.items()
            }
            inp_str = json.dumps(short_keys, indent=2, default=str)
        else:
            inp_str = str(inp)
        lines.append(f"**Claude capability: {name}**\n```json\n{inp_str}\n```\n")
    elif btype == "ToolResultBlock":
        content = block.get("content", "")
        if isinstance(content, str) and content:
            preview = content[:500]
            if len(content) > 500:
                preview += f"\n... ({len(content)} chars total)"
            lines.append(f"```\n{preview}\n```\n")
    elif btype == "ThinkingBlock":
        thinking = block.get("thinking", "")
        if thinking:
            preview = thinking[:300]
            if len(thinking) > 300:
                preview += "..."
            lines.append(f"*Thinking: {preview}*\n")
    return lines


def _claude_md_usage_lines(usage: dict) -> list[str]:
    """Markdown token-usage footer for an assistant turn (empty if no usage)."""
    if not usage:
        return []
    parts = [f"{usage.get('input_tokens', 0):,} in"]
    cached = usage.get("cache_read_input_tokens", 0)
    if cached:
        parts.append(f"{cached:,} cached")
    parts.append(f"{usage.get('output_tokens', 0):,} out")
    return [f"---\n*Tokens: {', '.join(parts)}*\n"]


def write_claude_markdown(
    transcript_path: Path | None, *, markdown_path: Path | None = None
) -> None:
    """Read back JSONL and write human-readable Markdown to the human log tree."""
    if transcript_path is None or not transcript_path.exists():
        return
    md_path = markdown_path or transcript_path.with_suffix(".md")
    lines: list[str] = []
    turn_num = 0

    with transcript_path.open("r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue

            if entry.get("type") == "prompt":
                lines.extend(_claude_md_prompt_lines(entry))
                continue

            # Assistant turn
            turn_num += 1
            lines.append(f"## Turn {turn_num}\n")

            for block in entry.get("content", []):
                lines.extend(_claude_md_block_lines(block))

            lines.extend(_claude_md_usage_lines(entry.get("usage", {})))

    make_directories(md_path.parent)
    with md_path.open("w", encoding="utf-8") as f:
        f.write("\n".join(lines).lstrip("\n"))


def _is_structured_only_agent_text(text: str) -> bool:
    """Return true for bare structured-output JSON chatter."""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return False
    return isinstance(payload, dict) and set(payload) <= {"commit_message"}


def _mcp_result_text(result: Any) -> str:
    """Extract readable text content from a Codex MCP tool result object."""
    if not isinstance(result, dict):
        return ""
    chunks: list[str] = []
    for item in result.get("content", []):
        if isinstance(item, dict) and item.get("type") == "text":
            text = item.get("text", "")
            if text:
                chunks.append(str(text))
    return "\n\n".join(chunks)


def _truncate_transcript_block(text: str, *, limit: int = 4000) -> str:
    """Keep Markdown transcripts readable while preserving useful MCP tool output."""
    if len(text) <= limit:
        return text
    return f"{text[:limit].rstrip()}\n... ({len(text)} chars total)"


class CodexParsedEvents(NamedTuple):
    """Result of parsing Codex JSONL output.

    Tuple-compatible (NamedTuple) so existing positional destructures keep
    working, while new callers can read fields by name.
    """

    output: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    error_msg: str | None
    events: list[dict]


def parse_codex_events(raw_output: str) -> CodexParsedEvents:
    """Parse Codex JSONL output into a :class:`CodexParsedEvents`."""
    output_parts: list[str] = []
    input_tokens = 0
    output_tokens = 0
    cached_tokens = 0
    error_msg: str | None = None
    events: list[dict] = []

    for raw_line in raw_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        # Codex may emit bare strings/numbers/lists as JSONL lines; only dicts carry "type".
        if not isinstance(event, dict):
            continue
        events.append(event)

        etype = event.get("type", "")
        if etype == "item.completed":
            item = event.get("item", {})
            if item.get("type") == "agent_message":
                text = item.get("text", "")
                if text:
                    output_parts.append(text)
        elif etype == "turn.completed":
            usage = event.get("usage", {})
            input_tokens += usage.get("input_tokens", 0)
            output_tokens += usage.get("output_tokens", 0)
            cached_tokens += usage.get("cached_input_tokens", 0)
        elif etype == "error":
            error_msg = event.get("message", str(event))
        elif etype == "turn.failed":
            err = event.get("error", {})
            error_msg = err.get("message", str(err))

    output = "\n\n".join(output_parts)
    return CodexParsedEvents(output, input_tokens, output_tokens, cached_tokens, error_msg, events)


def _strip_bash_wrapper(cmd: str) -> str:
    """Strip ``/bin/bash -lc '...'`` wrapper for display."""
    prefix = "/bin/bash -lc "
    if not cmd.startswith(prefix):
        return cmd
    inner = cmd[len(prefix) :]
    if len(inner) >= 2 and inner[0] in ('"', "'") and inner[-1] == inner[0]:
        inner = inner[1:-1]
    return inner


def _codex_md_item_lines(item: dict) -> list[str]:
    """Markdown for one completed Codex ``item`` (message/command/file/MCP)."""
    lines: list[str] = []
    itype = item.get("type", "")

    if itype == "agent_message":
        text = item.get("text", "")
        if text and not _is_structured_only_agent_text(text):
            for text_line in text.splitlines():
                lines.append(f"> {text_line}")
            lines.append("")

    elif itype == "command_execution":
        cmd_display = _strip_bash_wrapper(item.get("command", ""))
        exit_code = item.get("exit_code")
        output = item.get("aggregated_output", "")

        block = [f"$ {cmd_display}"]
        if output.strip():
            block.append(output.rstrip())
        if exit_code:
            block.append(f"# exit code: {exit_code}")
        lines.append("```console\n" + "\n".join(block) + "\n```\n")

    elif itype == "file_change":
        for change in item.get("changes", []):
            kind = change.get("kind", "?")
            path = change.get("path", "?")
            lines.append(f"**{kind.capitalize()}:** `{path}`\n")

    elif itype == "mcp_tool_call" and item.get("status") == "completed":
        server = item.get("server", "?")
        mcp_tool = item.get("tool", "?")
        args = item.get("arguments", {})
        lines.append(f"**MCP Tool:** `{server}.{mcp_tool}`\n")
        if args:
            args_text = json.dumps(args, indent=2, default=str)
            lines.append(f"```json\n{args_text}\n```\n")
        result_text = _mcp_result_text(item.get("result"))
        if result_text:
            result_text = _truncate_transcript_block(result_text)
            lines.append(f"```\n{result_text}\n```\n")
        error = item.get("error")
        if error:
            error_text = _truncate_transcript_block(str(error))
            lines.append(f"```\nERROR: {error_text}\n```\n")

    return lines


def _codex_md_usage_lines(usage: dict) -> list[str]:
    """Markdown token-usage footer for a completed Codex turn."""
    parts = [f"{usage.get('input_tokens', 0):,} in"]
    cached = usage.get("cached_input_tokens", 0)
    if cached:
        parts.append(f"{cached:,} cached")
    parts.append(f"{usage.get('output_tokens', 0):,} out")
    reasoning = usage.get("reasoning_output_tokens", 0)
    if reasoning:
        parts.append(f"{reasoning:,} reasoning")
    return [f"---\n*Tokens: {', '.join(parts)}*\n"]


def write_codex_markdown(
    events: list[dict],
    transcript_path: Path | None,
    *,
    markdown_path: Path | None = None,
    actual_prompt: str | None = None,
) -> None:
    """Write a human-readable Markdown transcript in the human log tree."""
    if transcript_path is None or not events:
        return
    md_path = markdown_path or transcript_path.with_suffix(".md")

    lines: list[str] = []

    if actual_prompt:
        lines.append("# Actual Prompt Sent\n")
        lines.append(f"```\n{actual_prompt}\n```\n")
        lines.append("---\n")

    turn_num = 0

    for event in events:
        etype = event.get("type", "")

        if etype == "turn.started":
            turn_num += 1
            lines.append(f"\n## Turn {turn_num}\n")
        elif etype == "item.completed":
            lines.extend(_codex_md_item_lines(event.get("item", {})))
        elif etype == "turn.completed":
            lines.extend(_codex_md_usage_lines(event.get("usage", {})))

    make_directories(md_path.parent)
    with md_path.open("w", encoding="utf-8") as f:
        f.write("\n".join(lines).lstrip("\n"))
