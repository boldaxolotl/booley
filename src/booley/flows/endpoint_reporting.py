"""Endpoint artifacts, display and completion publication."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from time import monotonic
from typing import IO, TYPE_CHECKING, Any, ClassVar, Protocol

from booley.core.atomic_files import atomic_write_json
from booley.core.booley_dir import create_build_folder
from booley.core.directories import make_directories
from booley.core.timefmt import utc_now_rfc3339
from booley.flows import state_retention
from booley.presentation.colors import strip_ansi
from booley.runtime.endpoint_execution import (
    EXIT_SUCCESS,
    HOST_OOM_KILL_NOTE,
    OOM_KILL_NOTE,
    EndpointOutcome,
    normalize_completion_error,
)

if TYPE_CHECKING:
    from booley.flows.terminal_progress import TerminalProgress


class RunRootEndpoint(Protocol):
    """Endpoint state needed to check whether a run root vanished."""

    _run_roots: tuple[Path, Path | None] | None
    _removed_run_root: Path | None


class ReportRootEndpoint(RunRootEndpoint, Protocol):
    """Endpoint state needed to check whether the report directory vanished."""

    # The Booley Directory whose ``build/`` holds the default report root, if selected.
    _report_build_booley_dir: Path | None

    @property
    def args(self) -> Any: ...


class ReportRunEndpoint(Protocol):
    """Endpoint state holding the run lock of its reserved run folder."""

    # Whether the coordinator runs this invocation, so its run folder gets a lock.
    _holds_report_run: bool
    _report_run_hold: IO[bytes] | None


class ElapsedClockEndpoint(Protocol):
    """Endpoint state needed to track elapsed wall time."""

    _start_time: float


class ReportingEndpoint(ReportRootEndpoint, ElapsedClockEndpoint, ReportRunEndpoint, Protocol):
    """Endpoint state and hooks consumed by artifact and console reporting."""

    endpoint_kind: ClassVar[str]
    report_schema: ClassVar[str | None]

    @property
    def _selected_target(self) -> str: ...

    name: str
    code_modifying: bool
    announce_success_report: bool
    terminal_progress: TerminalProgress | None
    _pre_run_head: str | None
    _raw_argv: list[str] | None
    _reserved_invocation_dir: Path | None
    _skip_report_detail_refresh: bool
    _automatic_target_notice: str
    _automatic_target_notice_published: bool
    _console_publication_requested: bool
    _stdout_witness: StdoutWitness | None
    _eda_tool: str | None
    _eda_tools: dict[str, str | None]

    def refresh_report_detail(self, result: EndpointOutcome) -> None: ...
    def _next_invocation_dir(self, report_dir: Path) -> Path: ...
    def write_report(self, result: EndpointOutcome) -> Path | None: ...
    def _warn_no_report_artifact(self) -> None: ...
    def _stamp_git_diff_stats(self, result: EndpointOutcome) -> None: ...
    def _publish_console_report(self, result: EndpointOutcome) -> None: ...


logger = logging.getLogger(__name__)


def runtime_report_root(endpoint_kind: str) -> Path | None:
    """Report root under ``BOOLEY_RUNTIME_DIR``, or None when the variable is unset."""
    runtime_env = os.environ.get("BOOLEY_RUNTIME_DIR", "")
    if not runtime_env:
        return None
    return Path(runtime_env) / ("flow-reports" if endpoint_kind == "flow" else "mcp-tool-reports")


def automatic_target_notice(flow: str, target: str) -> str:
    """Format the announcement for one implicitly selected canonical Target."""
    return f"{flow}: --target omitted; selected Target {target}."


class _BufferWitness:
    """Byte-level tee for :attr:`StdoutWitness.buffer`.

    ``bwave._safe_print``'s legacy-Windows fallback writes encoded bytes
    straight to ``sys.stdout.buffer``, which bypasses ``write`` entirely.
    Decoding them back into the text witness keeps "did the endpoint already print
    this?" honest on that path instead of silently answering no.
    """

    def __init__(self, wrapped: Any, witness: StdoutWitness) -> None:
        self.wrapped = wrapped
        self._witness = witness

    def _record(self, data: Any) -> None:
        if isinstance(data, (bytes, bytearray, memoryview)):
            encoding = getattr(self._witness.wrapped, "encoding", None) or "utf-8"
            self._witness._record(bytes(data).decode(encoding, errors="replace"))

    def write(self, data: Any) -> Any:
        self._record(data)
        return self.wrapped.write(data)

    def writelines(self, lines: Any) -> None:
        chunks = list(lines)
        for chunk in chunks:
            self._record(chunk)
        self.wrapped.writelines(chunks)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.wrapped, name)


class StdoutWitness:
    """A tee that remembers the tail of what a endpoint wrote to ``sys.stdout``.

    Several Booley Flows end ``_run()`` with ``print(report_text)`` — the verdict
    block belongs on stdout, where a human running ``booley flow`` and an MCP
    wrapper both see it. Completion publication also emits an otherwise unseen
    failure ``report_text`` on stderr, so its reason is never trapped in a
    report.json that may not exist.
    On any console that merges the two streams every FAIL path therefore
    rendered its whole verdict block twice (fpu F-28).

    Fixing that per endpoint would need every one of them to cooperate with a flag
    and would silently regress the moment a new endpoint printed its own report.
    Instead the base layer observes what actually reached stdout and skips the
    echo when the text is already there — one fix, all endpoints, no contract to
    remember. This also covers callers that capture stdout/stderr separately
    and merge them afterward. Only the tail is retained: enough to cover any
    report_text an endpoint could plausibly print, bounded so a chatty Specialist
    cannot grow it.

    Every path stdout offers is teed — ``write``, ``writelines`` and the
    byte-level ``buffer`` — because an unwitnessed write reads as "the endpoint
    never printed this", and the wrong answer there costs a diagnostic.
    """

    _MAX_CHARS = 1 << 20  # 1 MiB of stdout tail

    def __init__(self, wrapped: Any) -> None:
        self.wrapped = wrapped
        self._chunks: list[str] = []
        self._size = 0
        # True once the ring buffer has dropped a chunk: the retained text no
        # longer starts at a line boundary, so `saw` must stop trusting
        # position 0 as one.
        self._truncated = False
        self._buffer: _BufferWitness | None = None

    def _record(self, text: str) -> None:
        """Remember *text* in the bounded tail (no forwarding)."""
        self._chunks.append(text)
        self._size += len(text)
        while self._size > self._MAX_CHARS and len(self._chunks) > 1:
            self._size -= len(self._chunks.pop(0))
            self._truncated = True

    def write(self, text: str) -> int:
        self._record(text)
        return self.wrapped.write(text)

    def writelines(self, lines: Any) -> None:
        # Not covered by ``write``: file objects implement writelines natively,
        # so delegating it through __getattr__ would let a whole verdict block
        # reach the terminal unwitnessed.
        chunks = list(lines)
        for chunk in chunks:
            self._record(chunk)
        self.wrapped.writelines(chunks)

    @property
    def buffer(self) -> Any:
        """The byte-level stream, teed — see :class:`_BufferWitness`.

        A real attribute so it wins over ``__getattr__``; raises
        ``AttributeError`` like the wrapped stream would when there is no
        binary layer (``hasattr(sys.stdout, "buffer")`` must stay truthful).
        """
        wrapped_buffer = getattr(self.wrapped, "buffer", None)
        if wrapped_buffer is None:
            raise AttributeError("buffer")
        if self._buffer is None or self._buffer.wrapped is not wrapped_buffer:
            self._buffer = _BufferWitness(wrapped_buffer, self)
        return self._buffer

    def __getattr__(self, name: str) -> Any:
        # flush/fileno/encoding/isatty/... belong to the real stream.
        return getattr(self.wrapped, name)

    def saw(self, text: str) -> bool:
        """Whether *text* was printed to stdout as a block of whole lines.

        Line-anchored on purpose. An unanchored substring scan over a megabyte
        of stdout tail is far too eager: a short report_text — a bare
        ``"BLOCKED"``, or any ``str(exc)`` — matches the moment those
        characters appear anywhere inside a streamed agent log, and then the
        stderr echo, the only place that failure reason exists, disappears.
        Requiring the text to occupy whole lines still recognises the
        ``print(report_text)`` this exists for (F-28), while a mention inside a
        longer line no longer silences the diagnostic.

        The stdout tail is compared without ANSI codes: a Flow may print a
        coloured console copy of its plain report on a terminal, and that copy
        still counts as the report having been shown.
        """
        return contains_whole_line_block(
            strip_ansi("".join(self._chunks)), text, leading_truncated=self._truncated
        )


def contains_whole_line_block(blob: str, text: str, *, leading_truncated: bool = False) -> bool:
    """Return whether *text* appears in *blob* as complete lines.

    Leading indentation belongs to the needle: a block that begins with an
    indented line (a table header) matches only where that exact indentation
    starts a line, so an indented echo of a one-line verdict never counts.
    """
    needle = (text or "").lstrip("\r\n").rstrip()
    if not needle:
        return False
    start = 0
    while (idx := blob.find(needle, start)) >= 0:
        starts_line = blob[idx - 1] == "\n" if idx else not leading_truncated
        end = idx + len(needle)
        ends_line = end == len(blob) or blob[end] == "\n"
        if starts_line and ends_line:
            return True
        start = idx + 1
    return False


def emit_progress(endpoint: ReportingEndpoint, line: str) -> None:
    """Show one progress line on the optional CLI sink."""
    observer = endpoint.terminal_progress
    if observer is not None:
        observer.stage_changed(line)


def emit_completion(
    endpoint: ReportingEndpoint, line: str, *, repeats_at_end: bool = False
) -> None:
    """Render one completed unit immediately inside the open endpoint box."""
    observer = endpoint.terminal_progress
    if observer is not None and not repeats_at_end:
        observer.stage_changed(line)


def next_invocation_dir(endpoint: ReportingEndpoint, report_dir: Path) -> Path:
    """Atomically reserve the next numbered ``{endpoint_name}/{N}`` directory."""
    endpoint_dir = report_dir / endpoint.name
    make_directories(endpoint_dir)
    while True:
        # `.pruned-<N>` directories keep their number reserved.
        existing = (
            int(d.name.removeprefix(".pruned-"))
            for d in endpoint_dir.iterdir()
            if d.name.removeprefix(".pruned-").isdigit()
        )
        inv_dir = endpoint_dir / str(max(existing, default=0) + 1)
        try:
            # mkdir without exist_ok is the cross-process reservation.
            inv_dir.mkdir()
        except FileExistsError:
            # A concurrent same-endpoint writer claimed this number after our
            # scan. Re-scan and reserve the next one instead of failing.
            continue
        if endpoint.endpoint_kind == "flow" and endpoint._holds_report_run:
            # The held lock marks the run folder live for the Flow-start cleanup.
            state_retention.release_report_run(endpoint._report_run_hold)
            endpoint._report_run_hold = state_retention.hold_report_run(inv_dir)
        return inv_dir


def make_report_dir(endpoint: ReportRootEndpoint, directory: Path) -> None:
    """Create *directory* at or below the report root, ``mkdir -p`` style.

    Under the default report root, ``build/`` is first created holding its
    ``.gitignore`` (ADR 0111); selecting that root creates nothing, so a refused
    or dry run leaves the Booley Directory as it was.
    """
    if endpoint._report_build_booley_dir is not None:
        create_build_folder(endpoint._report_build_booley_dir)
    make_directories(directory)


def reserve_invocation_dir(endpoint: ReportingEndpoint) -> Path | None:
    """Reserve the numbered report directory before ``write_report()``.

    A endpoint may stage artifacts (per-run logs, intermediate outputs) before
    the final EndpointOutcome exists. Reserving lets those artifacts and
    report.json live under the same ``flow-reports/<endpoint>/<N>/`` directory.
    """
    report_dir = endpoint.args.report_dir
    if report_dir is None:
        return None
    make_report_dir(endpoint, report_dir)
    if endpoint._reserved_invocation_dir is None:
        endpoint._reserved_invocation_dir = endpoint._next_invocation_dir(report_dir)
    return endpoint._reserved_invocation_dir


def write_report(endpoint: ReportingEndpoint, result: EndpointOutcome) -> Path | None:
    """Write structured JSON report to report_dir/{endpoint_name}/{N}/report.json.

    Also writes a flat ``{endpoint_name}.json`` copy for backward compatibility
    (developer prompt rule 11, MCP ``_try_read_report``).
    """
    report_dir = endpoint.args.report_dir
    if report_dir is None:
        return None
    make_report_dir(endpoint, report_dir)
    if not endpoint._skip_report_detail_refresh:
        endpoint.refresh_report_detail(result)
    report = _report_document(endpoint, result)
    inv_dir = endpoint._reserved_invocation_dir
    if inv_dir is None:
        inv_dir = endpoint._next_invocation_dir(report_dir)
        endpoint._reserved_invocation_dir = inv_dir
    inv_path = inv_dir / "report.json"
    atomic_write_json(inv_path, report)
    flat_path = report_dir / f"{endpoint.name}.json"
    atomic_write_json(flat_path, report)
    endpoint._reserved_invocation_dir = None
    release_report_run(endpoint)
    return inv_path


def release_report_run(endpoint: ReportRunEndpoint, *, invocation_ended: bool = False) -> None:
    """Release the run lock of the endpoint's run folder, if it holds one.

    Once the invocation has ended, a later run folder of this endpoint gets no lock
    until the coordinator runs it again.
    """
    state_retention.release_report_run(endpoint._report_run_hold)
    endpoint._report_run_hold = None
    if invocation_ended:
        endpoint._holds_report_run = False


def _process_resources() -> dict[str, float] | None:
    """Snapshot process-lifetime CPU and largest reaped process RSS in MiB."""
    try:
        import resource
    except ImportError:
        return None
    try:
        own = resource.getrusage(resource.RUSAGE_SELF)
        children = resource.getrusage(resource.RUSAGE_CHILDREN)
    except OSError:
        logger.warning("Process resource accounting unavailable", exc_info=True)
        return None
    divisor = 1024**2 if sys.platform == "darwin" else 1024
    return {
        "cpu_user_s": own.ru_utime + children.ru_utime,
        "cpu_sys_s": own.ru_stime + children.ru_stime,
        "peak_rss_mb": max(own.ru_maxrss, children.ru_maxrss) / divisor,
    }


def start_elapsed_clock(endpoint: ElapsedClockEndpoint) -> None:
    """Start counting ``elapsed_s`` at the beginning of this invocation's preparation.

    A report written at any later stage (Target selection, admission, the
    finish) measures this invocation only.
    """
    endpoint._start_time = monotonic()


def _report_document(endpoint: ReportingEndpoint, result: EndpointOutcome) -> dict[str, Any]:
    elapsed_s = round(monotonic() - endpoint._start_time, 2)
    passed = result.exit_code == EXIT_SUCCESS
    identity_key = "flow" if endpoint.endpoint_kind == "flow" else "mcp_tool"
    report: dict[str, Any] = {
        identity_key: endpoint.name,
        "slug": endpoint.args.slug or "",
        "target": endpoint._selected_target,
        "exit_code": result.exit_code,
        "detail": result.detail,
        "timestamp": utc_now_rfc3339(),
        "elapsed_s": elapsed_s,
        "passed": passed,
    }
    if endpoint.report_schema is not None:
        report["$schema"] = endpoint.report_schema
    mode = result.detail.get("mode")
    if isinstance(mode, str) and mode:
        report["mode"] = mode
    tools = endpoint._eda_tools
    if len(tools) > 1 and (endpoint.endpoint_kind == "flow" or any(tools.values())):
        report["eda_tools"] = dict(tools)
    elif endpoint._eda_tool:
        report["eda_tool"] = endpoint._eda_tool
    resources = _process_resources()
    if resources is not None:
        report["resources"] = resources
    # Job identity (ADR 0027): the MCP dispatch layer exports the run_id
    # it handed the agent, so a poll can match this report to ITS run
    # instead of trusting the last-writer-wins flat copy — concurrent
    # runs of the same endpoint (Specialists, Flows) would
    # otherwise cross-attribute results.
    run_id = os.environ.get("BOOLEY_RUN_ID", "")
    if run_id:
        report["run_id"] = run_id
    if endpoint._raw_argv is not None:
        report["argv"] = endpoint._raw_argv
    if result.input_tokens or result.output_tokens:
        report["usage"] = _report_usage(result)
    if result.report_text:
        report["report_text"] = result.report_text
    report.update(json.loads(result.cycle_report_json))
    return report


def _report_usage(result: EndpointOutcome) -> dict[str, object]:
    return {
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        "cached_tokens": result.cached_tokens,
        "cache_create_tokens": result.cache_create_tokens,
        "cost_usd": round(result.cost_usd, 4),
    }


def warn_no_report_artifact(endpoint: ReportingEndpoint) -> None:
    """Say, once per run, that this run persisted no verdict artifact.

    Without ``--report-dir`` (outside a ticket, where the runtime fills it
    in) the verdict lives only in this process's stdout: no
    ``report.json``, nothing for a later poll or a triage sweep to read.
    The reviewer learned this the expensive way — a standalone review
    looked recorded when nothing was written (SETUP-F-39) — but the gap is
    every endpoint's, so the notice belongs here rather than in one endpoint.

    stderr, not stdout: the verdict block on stdout is the endpoint's product
    and may be piped/parsed; this is an operator note about the run.

    One channel, deliberately. ``logger.warning`` also lands on stderr (via
    ``cli()``'s basicConfig, or logging's last-resort handler when nothing
    configured it), so emitting both printed this same sentence twice —
    the exact defect the F-28 work above set out to remove. The plain
    ``print`` wins because it carries the operator wording verbatim and
    does not depend on how logging happens to be configured.
    """
    print(
        f"WARN: no --report-dir — this {endpoint.name} verdict is printed only "
        "(no report.json is written for this run)",
        file=sys.stderr,
        flush=True,
    )


def get_head_sha(endpoint: ReportingEndpoint) -> str | None:
    """Return current HEAD SHA, or None on failure."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=endpoint.args.work_dir,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass
    return None


def finalize_result(endpoint: ReportingEndpoint, result: EndpointOutcome) -> None:
    """Hook for subclasses to enrich an EndpointOutcome before reporting.

    Called after _run() completes. Base implementation stamps git diff
    stats for code-modifying endpoints. Specialist overrides this to also
    stamp accumulated token/cost data from sub-agent calls.
    """
    if endpoint.code_modifying:
        endpoint._stamp_git_diff_stats(result)


def stamp_git_diff_stats(endpoint: ReportingEndpoint, result: EndpointOutcome) -> None:
    """Compute lines_added/lines_removed from git diff --numstat."""
    ref = endpoint._pre_run_head
    if not ref:
        return
    try:
        proc = subprocess.run(
            ["git", "diff", "--numstat", ref, "HEAD"],
            cwd=endpoint.args.work_dir,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            return
        for line in proc.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                try:
                    result.lines_added += int(parts[0])
                    result.lines_removed += int(parts[1])
                except ValueError:
                    pass
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass


def _publish_report(endpoint: ReportingEndpoint, result: EndpointOutcome) -> None:
    if endpoint.write_report(result) is None:
        endpoint._warn_no_report_artifact()


def publish_console_report(endpoint: ReportingEndpoint, result: EndpointOutcome) -> None:
    """Publish one CLI verdict without coupling it to durable persistence."""
    if not endpoint._console_publication_requested:
        return
    _publish_console_verdict(endpoint, result)
    notice = endpoint._automatic_target_notice
    if notice and not endpoint._automatic_target_notice_published:
        print(notice, file=sys.stderr, flush=True)
        endpoint._automatic_target_notice_published = True


def _publish_console_verdict(endpoint: ReportingEndpoint, result: EndpointOutcome) -> None:
    """Publish the original verdict body before any invocation notice."""
    if not result.report_text:
        return
    witness = endpoint._stdout_witness
    # The OOM kill lines lead the result; the Flow's own verdict, printed while it ran, follows them.
    kill_lines, text = _split_oom_kill_lines(result.report_text)
    if witness is not None and witness.saw(text):
        if kill_lines:
            print(kill_lines, file=sys.stderr, flush=True)
        return
    if witness is not None:
        suffix = _strip_witnessed_base(text, result.detail, witness.saw)
        if suffix is not None:
            unseen = "\n".join(filter(None, (kill_lines, suffix)))
            if result.exit_code != EXIT_SUCCESS or kill_lines:
                print(unseen, file=sys.stderr, flush=True)
            elif endpoint.endpoint_kind == "flow" or endpoint.announce_success_report:
                print(unseen, flush=True)
            return
    if result.exit_code != EXIT_SUCCESS:
        print(result.report_text, file=sys.stderr, flush=True)
        return
    if endpoint.endpoint_kind == "flow" or endpoint.announce_success_report:
        print(result.report_text, flush=True)


def report_text_shown_in_streams(
    report_text: str,
    detail: Mapping[str, Any] | None,
    *,
    shown_stdout: str,
    stdout_truncated: bool = False,
    shown_stderr: str,
    stderr_truncated: bool = False,
) -> bool:
    """Return whether *report_text* is already shown in the displayed stream tails."""
    if contains_whole_line_block(
        shown_stdout, report_text, leading_truncated=stdout_truncated
    ) or contains_whole_line_block(shown_stderr, report_text, leading_truncated=stderr_truncated):
        return True
    kill_lines, text = _split_oom_kill_lines(report_text)

    def saw_stdout(block: str) -> bool:
        return contains_whole_line_block(shown_stdout, block, leading_truncated=stdout_truncated)

    suffix = "" if saw_stdout(text) else _strip_witnessed_base(text, detail or {}, saw_stdout)
    if suffix is None:
        return False
    unseen = "\n".join(filter(None, (kill_lines, suffix)))
    return contains_whole_line_block(
        shown_stderr, unseen, leading_truncated=stderr_truncated
    ) or contains_whole_line_block(shown_stdout, unseen, leading_truncated=stdout_truncated)


def _strip_witnessed_base(
    text: str, detail: Mapping[str, Any], saw: Callable[[str], bool]
) -> str | None:
    """Peel post-execution suffixes from *text* until *saw* matches the base verdict."""
    candidates = _detail_report_suffixes(detail)
    remaining = text
    stripped: list[str] = []
    while remaining:
        matched = _peel_suffix(remaining, candidates)
        if matched is None:
            break
        remaining, piece = matched
        stripped.append(piece)
        if saw(remaining):
            return "\n".join(reversed(stripped))
    return None


def _peel_suffix(remaining: str, candidates: list[str]) -> tuple[str, str] | None:
    for index in range(len(candidates) - 1, -1, -1):
        suffix = candidates[index]
        marker = f"\n{suffix}"
        if remaining.endswith(marker):
            candidates.pop(index)
            return remaining[: -len(marker)], suffix
    if "\nCompletion failure (" in remaining:
        head, tail = remaining.rsplit("\nCompletion failure (", 1)
        return head, f"Completion failure ({tail}"
    return None


def _detail_report_suffixes(detail: Mapping[str, Any]) -> list[str]:
    suffixes: list[str] = []
    warning = detail.get("memory_admission_warning")
    if isinstance(warning, str) and warning:
        suffixes.append(warning)
    fallback = _specialist_fallback_summary(detail)
    if fallback is not None:
        suffixes.append(fallback)
    return suffixes


def _specialist_fallback_summary(detail: Mapping[str, Any]) -> str | None:
    model_note = detail.get("specialist_model")
    if not isinstance(model_note, Mapping):
        return None
    fallback = model_note.get("fallback")
    model = model_note.get("model")
    if not isinstance(fallback, Mapping) or not isinstance(model, str):
        return None
    first_choice = fallback.get("first_choice")
    skipped = fallback.get("skipped")
    if not isinstance(first_choice, str) or not isinstance(skipped, list):
        return None
    reasons = [
        f"{item['model']}: {item['reason']}"
        for item in skipped
        if isinstance(item, Mapping)
        and isinstance(item.get("model"), str)
        and isinstance(item.get("reason"), str)
    ]
    return f"Ran on {model} instead of {first_choice} ({'; '.join(reasons)})."


def _split_oom_kill_lines(report_text: str) -> tuple[str, str]:
    """The OOM kill lines a result leads with, and the rest of it."""
    lines = report_text.split("\n")
    count = 0
    while count < len(lines) and lines[count].startswith((HOST_OOM_KILL_NOTE, OOM_KILL_NOTE)):
        count += 1
    return "\n".join(lines[:count]), "\n".join(lines[count:])


def removed_root(endpoint: RunRootEndpoint) -> str | None:
    """Name the checkout or Booley Directory that vanished since the run started.

    The first one found stays named: a directory recreated at its path is not the run's.
    """
    if endpoint._run_roots is None:
        return None
    root = endpoint._removed_run_root
    if root is None:
        root = next((r for r in endpoint._run_roots if r is not None and not r.is_dir()), None)
        if root is None:
            return None
        endpoint._removed_run_root = root
    kind = "checkout" if root == endpoint._run_roots[0] else "Booley Directory"
    return f"{kind} {root}"


def report_root_removed(endpoint: ReportRootEndpoint) -> bool:
    """Whether the report directory lies under a checkout or Booley Directory that vanished."""
    report_dir = endpoint.args.report_dir
    if report_dir is None or endpoint._run_roots is None:
        return False
    report_dir = Path(report_dir).absolute()
    return any(
        root is not None
        and (root == endpoint._removed_run_root or not root.is_dir())
        and report_dir.is_relative_to(root)
        for root in endpoint._run_roots
    )


def finish_main(
    endpoint: ReportingEndpoint, result: EndpointOutcome, *, persist_report: bool
) -> int:
    """Post-run bookkeeping shared by every exit path."""
    try:
        if persist_report:
            _publish_report_with_recovery(endpoint, result)
    finally:
        try:
            observer = endpoint.terminal_progress
            if observer is not None:
                observer.close()
            endpoint._publish_console_report(result)
            if observer is not None:
                sys.stdout.flush()
                observer.footer()
        except OSError as exc:
            logger.debug("Endpoint console publication failed", exc_info=True)
            normalize_completion_error(result, exc, "publish console diagnosis")
            _recover_report_publication(endpoint, result)
    return result.exit_code


def _publish_report_with_recovery(endpoint: ReportingEndpoint, result: EndpointOutcome) -> None:
    try:
        _publish_report(endpoint, result)
    except Exception as exc:
        logger.debug("Endpoint report publication failed", exc_info=True)
        normalize_completion_error(result, exc, "publish report.json")
        _recover_report_publication(endpoint, result)


def _recover_report_publication(endpoint: ReportingEndpoint, result: EndpointOutcome) -> None:
    previous = endpoint._skip_report_detail_refresh
    endpoint._skip_report_detail_refresh = True
    try:
        _publish_report(endpoint, result)
    except Exception as exc:
        logger.debug("Endpoint recovery report publication failed", exc_info=True)
        normalize_completion_error(result, exc, "publish report.json")
        endpoint._reserved_invocation_dir = None
    finally:
        endpoint._skip_report_detail_refresh = previous
