"""``booley dashboard``: each worktree's Jobs as a page and JSON on the loopback interface.

``GET /api/snapshot?worktree=<absolute path>[&results_limit=<N|all>]`` answers for the main
checkout or one registered linked worktree (``results_limit`` defaults to 50; malformed values
get 400); ``GET /report/job?...`` renders a human-readable HTML Job report page,
``GET /api/report?...`` serves the raw JSON Job report the snapshot links to,
``GET /report?worktree=&kind=&report=`` renders the worktree's Markdown Measurement or
Review report as an HTML page (with ``Content-Security-Policy: default-src 'self'``),
``GET /view/file?worktree=<path>&path=<path>[&raw=0|1][&download=0|1]`` renders or
streams an allowlisted Job log or side artifact of that worktree,
``GET /view/transcripts?worktree=<path>&dir=<path>`` lists regular files in an owned
Specialist transcript directory,
``GET /view/transcript?worktree=<path>&dir=<path>&entry=<name>[&raw=0|1][&download=0|1]``
renders or streams one transcript file, and ``GET /view/artifacts?worktree=<path>&job=<key>``
lists all trusted side artifacts for an owned Job.
Every error is ``{"error": "<sentence>"}`` and carries no Jobs. ``GET /?worktree=<path>``
serves the page that polls the snapshot, and its assets come from ``/assets/``. Without a
worktree, ``GET /`` asks which one: the main checkout or one of T3 Code's worktrees; when
the main checkout is the only choice it redirects there.

``GET /api/run/entries``, ``/api/run/targets``, ``/api/run/tests`` and ``/api/run/form`` answer
the Run form's choices for the same ``?worktree=``, with the same refusals.
``POST /api/run/command``, ``/check`` and ``/submit`` take a JSON body
``{"kind", "name", "values", "extra"}``: the equivalent CLI command, the review screen's lines
and refusal, and the start of a Standalone Job. Each requires a page of this server (an ``Origin``
of ``http://`` and the Host's own ``127.0.0.1:<port>`` or ``localhost:<port>``) and a JSON body,
so no other site can launch; errors are 403, 415, 400 (a bad body), 404 (an unknown Flow or
Specialist), 422 (the form or the parser refuses; on submit, also the Agent CLI's sign-in check)
and 500 (the argument check itself failed, or the Job record cannot be written).

``GET /waveform`` serves the scoped Waveform Viewer page (with
``Content-Security-Policy: default-src 'self'``),
``GET /waveform/open?worktree=&trace=`` redirects to ``/waveform`` with the trace's default view
selection (spilling over to a view record when needed),
``GET /api/waveform/record?worktree=&record=<id>`` resolves a stored view record of the worktree
(returning ``{"record", "selection", "trace_changed"}``),
``GET /api/waveform/info?worktree=&trace=&row=...`` (or ``?worktree=&record=<id>``)
answers ``{"time_unit", "end_tick", "trace_name", "rows": [{"name", "width"}]}`` for a trace one of the worktree's
own B-Wave sessions, view records, or finished Simulation Jobs names, with a ``null`` width for a
row the trace lacks.
``GET /api/waveform/window`` and ``GET /api/waveform/point`` accept the same inline parameters or
``?record=<id>``, plus ``view=`` and ``ticks=``/``columns=`` or ``tick=``; ``row`` and ``ticks``
are spelled as in a view URL, and ``view`` is any non-empty name the page gives one view. All
waveform routes accept at most 256 rows, and window/point routes cap engine output at 16 MiB
(window ``columns`` up to 8192). A newer window or point request for a view supersedes the older
request of that kind (stopping its engine process immediately in one-shot mode, or after a brief
grace period in persistent mode so a fast warm worker stays reusable). ``GET /api/waveform/jump``
takes ``?worktree=&trace=&view=&row=NAME%RADIX&tick=&direction=next|previous`` and optionally
``&match=change|LITERAL``; it answers the engine's ``{"change": null | {"tick", "bits", "value"}, ...}``
for the next or previous change of that one row, with the window route's named-trace rule, engine
cap, deadline, and output cap, and a newer jump of a view supersedes the older one. The Host of
these routes must be
``127.0.0.1`` or ``localhost``, as for the
POST routes; errors are 400, 403, 404, 409 (no built store, or a superseded request), 413 (output
over 16 MiB), 429 (too many engine processes running), 500 and 503 (no native B-Wave binary, or an
engine process past its deadline). ``GET /waveform`` also offers a hierarchy browser and a Copy link action for the changed view:
``GET /api/waveform/scope`` lists one scope's direct children with the same Host, named-trace, and
load limits, and ``POST /api/waveform/link`` builds an inline or view-record URL behind the POST
guard.
"""

from __future__ import annotations

import contextlib
import sys
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import QueryParams
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from booley.bwave import view_url
from booley.config.feature_flags import enabled_features
from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths, resolve_main_checkout_root
from booley.core.booley_layout import BooleyLayoutError, git_common_directory
from booley.core.boundary import require_dict
from booley.core.resources import package_data_dir
from booley.harness.dashboard import (
    card_links,
    web_files,
    web_job_report,
    web_report,
    web_run,
    web_templates,
    web_waveform,
)
from booley.harness.dashboard.git_worktrees import (
    Registration,
    WorktreeGitError,
    worktree_registrations,
)
from booley.harness.dashboard.jobs import JobReader, JobView
from booley.harness.dashboard.launch import Launcher
from booley.harness.dashboard.model import read_occupants
from booley.harness.dashboard.resources import ProcessSampler, ResourceSampler
from booley.harness.dashboard.review import Occupants
from booley.harness.dashboard.specialist_form import SimRun
from booley.harness.dashboard.targets import TargetsReader
from booley.harness.dashboard.thread_titles import ThreadTitles
from booley.harness.dashboard.web_snapshot import (
    MAX_RESULTS,
    find_report_job,
    finished_sim_runs,
    raw_report_url,
    read_snapshot,
    worktree_jobs,
)
from booley.runtime import job_slots, loopback_http

if TYPE_CHECKING:
    from booley.flows.base import BuiltinFlow

HOST = "127.0.0.1"
# T3 Code's preview panel names this server ``localhost``; any other name may be rebound.
_OWN_HOSTS = frozenset({HOST, "localhost"})
# The browser refuses any load from outside this server.
_PAGE_HEADERS = {"Content-Security-Policy": "default-src 'self'"}


class _RefusalError(Exception):
    """A request the server answers with a JSON error."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


async def _refuse(_request: Request, exc: Exception) -> Response:
    assert isinstance(exc, _RefusalError)
    return JSONResponse({"error": exc.message}, status_code=exc.status)


def _registrations(main: Path) -> list[Registration]:
    """Every registered worktree, the main checkout first; 503 when Git cannot list them."""
    try:
        return worktree_registrations(main)
    except WorktreeGitError as exc:
        raise _RefusalError(503, f"Git could not list the worktrees: {exc}") from exc


def _branch_name(registration: Registration) -> str | None:
    branch = registration.branch
    return None if branch is None else branch.removeprefix("refs/heads/")


def _accepted_worktree_with_registrations(
    main: Path, value: str | None
) -> tuple[Path, str | None, list[Registration]]:
    """The resolved checkout *value* names, its branch, and all Git worktree registrations.

    Raises ``_RefusalError``: 400 for a missing or relative path, 404 for any path that is
    not a registered worktree whose directory is still its checkout, 503 when Git cannot list them.
    """
    if not value:
        raise _RefusalError(400, "worktree is required: pass an absolute path as ?worktree=")
    if not Path(value).is_absolute():
        raise _RefusalError(400, "worktree must be an absolute path")
    registrations = _registrations(main)
    try:
        real = Path(value).resolve()
        for registration in registrations:
            # A directory recreated over a deleted worktree is not that worktree: it must
            # still be a checkout of this repository.
            if (
                real.is_dir()
                and registration.path.resolve() == real
                and git_common_directory(real) == git_common_directory(main)
            ):
                return real, _branch_name(registration), registrations
    except (OSError, ValueError, RuntimeError, BooleyLayoutError):
        pass
    raise _RefusalError(404, "worktree is not the main checkout or a worktree of this Project")


def _accepted_worktree(main: Path, value: str | None) -> tuple[Path, str | None]:
    real, branch, _ = _accepted_worktree_with_registrations(main, value)
    return real, branch


def _selectable_worktrees(
    registrations: list[Registration], booley_dir: Path
) -> list[tuple[Path, str | None]]:
    """The main checkout, then each T3 Code worktree whose directory exists, with branches."""
    first, *linked = registrations
    t3_worktrees = booley_dir_parts.T3_WORKTREES.under(booley_dir).resolve()
    chosen: list[tuple[Path, str | None]] = [(first.path.resolve(), _branch_name(first))]
    for entry in linked:
        try:
            if not entry.path.is_dir():
                continue
            real = entry.path.resolve()
        except OSError:
            continue
        if real.is_relative_to(t3_worktrees):
            chosen.append((real, _branch_name(entry)))
    return chosen


def _snapshot_worktree(
    main: Path, booley_dir: Path, request: Request
) -> tuple[Path, str | None, int, list[Registration]]:
    real, branch, regs = _accepted_worktree_with_registrations(
        main, request.query_params.get("worktree")
    )
    return real, branch, len(_selectable_worktrees(regs, booley_dir)), regs


def _choices(main: Path, booley_dir: Path) -> list[tuple[Path, str | None]]:
    """The main checkout, then each T3 Code worktree whose directory exists, with branches."""
    return _selectable_worktrees(_registrations(main), booley_dir)


def _page_link(worktree: Path) -> str:
    return "/?" + urlencode({"worktree": str(worktree)}, errors="replace")


def _picker(choices: list[tuple[Path, str | None]]) -> Response:
    """The page that asks which worktree to show: one styled card link per choice."""
    cards = [
        {
            "href": _page_link(path),
            "branch_class": "wt-branch" if branch is not None else "wt-branch muted",
            "branch_text": branch or "detached HEAD",
            "is_main": index == 0,
            "path_text": str(path),
        }
        for index, (path, branch) in enumerate(choices)
    ]
    page = web_templates.render_template(
        "picker.html", title="Booley Dashboard", main_class="picker", cards=cards
    )
    return HTMLResponse(page, headers=_PAGE_HEADERS)


def _page(main: Path, booley_dir: Path, assets: Path) -> Callable[[Request], Response]:
    """The handler of ``GET /``: the static page of one worktree, or the choice of one.

    Neither carries Jobs. The static page shows the snapshot's own refusal for a bad worktree.
    """

    def page(request: Request) -> Response:
        if request.query_params.get("worktree"):
            return FileResponse(assets / "index.html", headers=_PAGE_HEADERS)
        choices = _choices(main, booley_dir)
        if len(choices) == 1:
            return RedirectResponse(_page_link(choices[0][0]))
        return _picker(choices)

    return page


def _page_routes(main: Path, booley_dir: Path) -> list[Route | Mount]:
    """``GET /`` and the page's assets, which ship in the package."""
    assets = package_data_dir() / "dashboard_web"
    return [
        Route("/", _page(main, booley_dir, assets)),
        Mount("/assets", StaticFiles(directory=assets)),
    ]


def _required(query: Mapping[str, str], name: str, meaning: str) -> str:
    value = query.get(name)
    if not value:
        raise _RefusalError(400, f"{name} is required: {meaning}")
    return value


def _run_form(
    launcher: Launcher,
    records: Callable[[Path], tuple[SimRun, ...]],
    worktree: Path,
    query: Mapping[str, str],
) -> dict[str, Any]:
    """The form route's answer: the values given are every parameter that is not the route's own."""
    kind = _required(query, "kind", "flow or specialist")
    name = _required(query, "name", "name a built-in Flow or Specialist")
    given = {key: value for key, value in query.items() if key not in {"worktree", "kind", "name"}}
    return web_run.form(launcher, worktree, kind, name, given, lambda: records(worktree))


def _require_own_host(request: Request, refusal: str) -> str:
    """The Host of *request* when its name is this server's own, else a 403 saying *refusal*."""
    host = request.headers.get("host", "")
    if host.split(":")[0] not in _OWN_HOSTS:
        raise _RefusalError(403, refusal)
    return host


async def _guarded_json(request: Request, *, noun: str = "a launch") -> tuple[str, dict[str, Any]]:
    """The Host and JSON object of a guarded POST from this server's own page, else a refusal.

    Refused before any Git or disk read: 403 unless the ``Origin`` is ``http://`` and the
    Host, whose name is ``127.0.0.1`` (the address the server binds) or ``localhost`` (T3
    Code's preview panel's name for it), so a rebound name is refused too; 415 for another
    content type, 400 for a body that is not a JSON object.
    """
    host = _require_own_host(request, f"{noun} must come from this Dashboard's own page")
    if request.headers.get("origin") != f"http://{host}":
        raise _RefusalError(403, f"{noun} must come from this Dashboard's own page")
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise _RefusalError(415, f"{noun} takes a JSON body")
    try:
        body: object = await request.json()
    except ValueError as exc:
        raise _RefusalError(400, f"the body is not JSON: {exc}") from exc
    if not isinstance(body, dict):
        raise _RefusalError(400, "the body must be a JSON object")
    return host, require_dict(body, field="body")


def _run_posts(
    main: Path, booley_dir: Path, launcher: Launcher, reader: JobReader, lock: threading.Lock
) -> list[Route]:
    """``POST /api/run/{command,check,submit}``: the guard, the worktree, then the run's own refusals."""

    def occupants_of(worktree: Path) -> Callable[[], Occupants]:
        def read() -> Occupants:
            with lock:  # the Job reader's artifact cache is shared
                return read_occupants(reader, worktree)

        return read

    def submit(worktree: Path, run: web_run.RunRequest) -> dict[str, Any]:
        try:
            return web_run.submit(launcher, booley_dir, worktree, run)
        except OSError as exc:
            raise _RefusalError(500, f"Could not start the Job: {exc}") from exc

    works: dict[str, Callable[[Path, web_run.RunRequest], dict[str, Any]]] = {
        "command": lambda worktree, run: web_run.command(launcher, worktree, run),
        "check": lambda worktree, run: web_run.check(
            launcher, worktree, run, occupants_of(worktree)
        ),
        "submit": submit,
    }
    statuses = {
        web_run.InvalidRunError: 400,
        web_run.UnknownEntryError: 404,
        web_run.RunRefusedError: 422,
        web_run.CheckFailedError: 500,
    }

    def posted(
        work: Callable[[Path, web_run.RunRequest], dict[str, Any]],
    ) -> Callable[[Request], Awaitable[Response]]:
        async def route(request: Request) -> Response:
            _host, body = await _guarded_json(request)

            def answer() -> dict[str, Any]:
                worktree, _branch = _accepted_worktree(main, request.query_params.get("worktree"))
                try:
                    return work(worktree, web_run.run_request(body))
                except tuple(statuses) as exc:
                    raise _RefusalError(statuses[type(exc)], str(exc)) from exc

            return JSONResponse(await run_in_threadpool(answer))

        return route

    return [
        Route(f"/api/run/{name}", posted(work), methods=["POST"]) for name, work in works.items()
    ]


def _run_routes(
    main: Path, booley_dir: Path, reader: JobReader, lock: threading.Lock
) -> list[Route]:
    """The ``/api/run/*`` routes.

    Each accepts the worktree first, so its refusals are the snapshot's, then reads its own
    parameters.
    """
    launcher = Launcher(booley_dir)
    targets = TargetsReader()

    def records(worktree: Path) -> tuple[SimRun, ...]:
        with lock:  # the Job reader's artifact cache is shared
            return finished_sim_runs(reader, worktree)

    reads: dict[str, Callable[[Path, Mapping[str, str]], dict[str, Any]]] = {
        "entries": lambda worktree, _query: web_run.entries(launcher, worktree),
        "targets": lambda worktree, query: web_run.targets(
            launcher, targets, worktree, _required(query, "flow", "name a built-in Flow")
        ),
        "tests": lambda worktree, query: web_run.tests(
            targets, worktree, _required(query, "target", "pass a Target selector")
        ),
        "form": lambda worktree, query: _run_form(launcher, records, worktree, query),
    }

    def served(
        read: Callable[[Path, Mapping[str, str]], dict[str, Any]],
    ) -> Callable[[Request], Response]:
        def route(request: Request) -> Response:
            worktree, _branch = _accepted_worktree(main, request.query_params.get("worktree"))
            try:
                return JSONResponse(read(worktree, request.query_params))
            except web_run.UnknownEntryError as exc:
                raise _RefusalError(404, str(exc)) from exc

        return route

    return [
        *(Route(f"/api/run/{name}", served(read)) for name, read in reads.items()),
        *_run_posts(main, booley_dir, launcher, reader, lock),
    ]


def _waveform_open_route(
    main: Path, queries: web_waveform.EngineQueries, recorded: web_waveform.RecordedTraces
) -> Callable[[Request], Response]:
    def route(request: Request) -> Response:
        host = _require_own_host(request, "a waveform request must name this Dashboard's own host")
        worktree, _branch = _accepted_worktree(main, request.query_params.get("worktree"))
        try:
            target = web_waveform.default_view_target(
                queries, recorded, worktree, request.query_params, origin=f"http://{host}"
            )
        except web_waveform.WaveformRefusedError as exc:
            raise _RefusalError(exc.status, str(exc)) from exc
        return RedirectResponse(target, status_code=307)

    return route


def _waveform_link_route(
    main: Path, recorded: web_waveform.RecordedTraces
) -> Callable[[Request], Awaitable[Response]]:
    async def route(request: Request) -> Response:
        host, body = await _guarded_json(request, noun="a waveform link request")

        def answer() -> dict[str, Any]:
            worktree, _branch = _accepted_worktree(main, request.query_params.get("worktree"))
            try:
                return web_waveform.view_link(recorded, worktree, body, origin=f"http://{host}")
            except web_waveform.WaveformRefusedError as exc:
                raise _RefusalError(exc.status, str(exc)) from exc

        return JSONResponse(await run_in_threadpool(answer))

    return route


def _waveform_picker_routes(
    main: Path,
    queries: web_waveform.EngineQueries,
    recorded: web_waveform.RecordedTraces,
    served: Callable[[Callable[[Path, QueryParams], Response]], Callable[[Request], Response]],
) -> list[Route]:
    return [
        Route(
            "/api/waveform/scope",
            served(
                lambda wt, q: Response(
                    web_waveform.scope(queries, recorded, wt, q), media_type="application/json"
                )
            ),
        ),
        Route("/api/waveform/link", _waveform_link_route(main, recorded), methods=["POST"]),
    ]


def _waveform_routes(
    main: Path,
    booley_dir: Path,
    slots: Path | None,
    proc_root: Path,
    *,
    queries: web_waveform.EngineQueries,
) -> list[Route]:
    """``GET /waveform``, ``/waveform/open``, and ``/api/waveform/*`` routes."""
    assets = package_data_dir() / "dashboard_web"
    recorded = web_waveform.RecordedTraces(
        JobReader(booley_dir, main=main, slots_root=slots, proc_root=proc_root)
    )

    def waveform_page(_request: Request) -> Response:
        return FileResponse(assets / "waveform.html", headers=_PAGE_HEADERS)

    def served(read: Callable[[Path, QueryParams], Response]) -> Callable[[Request], Response]:
        def route(request: Request) -> Response:
            _require_own_host(request, "a waveform request must name this Dashboard's own host")
            worktree, _branch = _accepted_worktree(main, request.query_params.get("worktree"))
            try:
                return read(worktree, request.query_params)
            except web_waveform.WaveformRefusedError as exc:
                raise _RefusalError(exc.status, str(exc)) from exc

        return route

    return [
        Route("/waveform", waveform_page),
        Route(view_url.VIEW_OPEN_PATH, _waveform_open_route(main, queries, recorded)),
        Route(
            "/api/waveform/record",
            served(lambda wt, q: JSONResponse(web_waveform.view_record(wt, q))),
        ),
        Route(
            "/api/waveform/info",
            served(lambda wt, q: JSONResponse(web_waveform.trace_info(queries, recorded, wt, q))),
        ),
        Route(
            "/api/waveform/window",
            served(
                lambda wt, q: Response(
                    web_waveform.window(queries, recorded, wt, q), media_type="application/json"
                )
            ),
        ),
        Route(
            "/api/waveform/point",
            served(lambda wt, q: JSONResponse(web_waveform.point(queries, recorded, wt, q))),
        ),
        Route(
            "/api/waveform/jump",
            served(
                lambda wt, q: Response(
                    web_waveform.jump(queries, recorded, wt, q), media_type="application/json"
                )
            ),
        ),
        *_waveform_picker_routes(main, queries, recorded, served),
    ]


def _parse_results_limit(value: str | None) -> int | None:
    """Parse ``results_limit``: omitted defaults to 50, ``all`` is uncapped, else a positive int."""
    if value is None:
        return MAX_RESULTS
    if value == "all":
        return None
    if value.isascii() and value.isdigit():
        try:
            limit = int(value)
        except ValueError:
            limit = 0
        if limit >= 1:
            return limit
    raise _RefusalError(400, "results_limit must be a positive integer or 'all'")


def _resolve_report(
    main: Path, reader: JobReader, lock: threading.Lock, request: Request
) -> tuple[Path, JobView, bytes]:
    worktree, _branch = _accepted_worktree(main, request.query_params.get("worktree"))
    wanted = request.query_params.get("report")
    if not wanted:
        raise _RefusalError(400, "report is required: use the report_url of a snapshot Job")
    with lock:
        job = find_report_job(reader, worktree, wanted)
    try:
        data = None if job is None or job.report_path is None else job.report_path.read_bytes()
    except OSError:
        data = None
    if job is None or data is None:
        raise _RefusalError(404, "no such report in this worktree")
    return worktree, job, data


def _report_response(
    main: Path, reader: JobReader, lock: threading.Lock, request: Request
) -> Response:
    _worktree, _job, data = _resolve_report(main, reader, lock, request)
    return Response(data, media_type="application/json")


def _report_page_response(
    main: Path, reader: JobReader, lock: threading.Lock, request: Request
) -> Response:
    worktree, job, data = _resolve_report(main, reader, lock, request)
    raw_url = raw_report_url(worktree, job)
    assert raw_url is not None
    page = web_job_report.render_report_page(
        job, data, dashboard_url=_page_link(worktree), raw_report_url=raw_url
    )
    return HTMLResponse(page, headers=_PAGE_HEADERS)


def _markdown_report_response(main: Path, booley_dir: Path, request: Request) -> Response:
    worktree, branch = _accepted_worktree(main, request.query_params.get("worktree"))
    kind_hint, kind_error = web_report.kind_error_detail(worktree)
    kind = _required(request.query_params, "kind", kind_hint)
    if kind not in web_report.REPORT_KINDS:
        raise _RefusalError(400, kind_error)
    wanted = _required(request.query_params, "report", "use a report link from the Dashboard")
    path = web_report.resolve_markdown_report(worktree, kind, wanted, main_booley_dir=booley_dir)
    try:
        data = None if path is None else path.read_bytes()
    except OSError:
        data = None
    if data is None:
        raise _RefusalError(404, "no such report in this worktree")
    page = web_report.render_report_page(
        worktree, branch, kind, data.decode("utf-8", errors="replace")
    )
    return HTMLResponse(page, headers=_PAGE_HEADERS)


def _parse_bool_flag(query: Mapping[str, str], name: str) -> bool:
    raw = query.get(name)
    if raw is None:
        return False
    if raw in {"0", "1"}:
        return raw == "1"
    raise _RefusalError(400, f"{name} must be 0 or 1")


def _clean_abs_param(query: Mapping[str, str], name: str, meaning: str) -> str:
    wanted = query.get(name)
    if not wanted:
        raise _RefusalError(400, f"{name} is required: {meaning}")
    if "\x00" in wanted or not Path(wanted).is_absolute() or ".." in Path(wanted).parts:
        raise _RefusalError(400, f"{name} must be a clean absolute path")
    return wanted


def _raw_file_response(target: web_files.ViewableFile, *, download: bool) -> Response | None:
    try:
        return web_files.file_raw_response(target, download=download)
    except OSError as exc:
        raise _RefusalError(500, f"Could not copy the running Job's file: {exc}") from exc


def _file_view_response(
    main: Path, booley_dir: Path, reader: JobReader, lock: threading.Lock, request: Request
) -> Response:
    worktree, _branch, registrations = _accepted_worktree_with_registrations(
        main, request.query_params.get("worktree")
    )
    wanted = _clean_abs_param(request.query_params, "path", "pass an absolute file path as ?path=")
    raw = _parse_bool_flag(request.query_params, "raw")
    download = _parse_bool_flag(request.query_params, "download")
    with lock:
        jobs = worktree_jobs(reader, worktree)
    resolved = web_files.resolve_viewable_file(jobs, worktree, registrations, booley_dir, wanted)
    if resolved is None:
        raise _RefusalError(404, "no such file in this worktree")
    response = (
        _raw_file_response(resolved, download=download)
        if raw or download
        else web_files.render_file_response(resolved, worktree)
    )
    if response is None:
        raise _RefusalError(404, "no such file in this worktree")
    return response


def _transcript_dir_response(
    main: Path, booley_dir: Path, reader: JobReader, lock: threading.Lock, request: Request
) -> Response:
    worktree, _branch = _accepted_worktree(main, request.query_params.get("worktree"))
    wanted_dir = _clean_abs_param(
        request.query_params, "dir", "pass an absolute transcript directory as ?dir="
    )
    with lock:
        jobs = worktree_jobs(reader, worktree)
    listed = web_files.resolve_and_list_transcript_dir(jobs, worktree, booley_dir, wanted_dir)
    if listed is None:
        raise _RefusalError(404, "no such transcript directory in this worktree")
    entries, list_truncated, scan_truncated = listed
    return web_files.render_transcript_dir_response(
        worktree, wanted_dir, entries, list_truncated=list_truncated, scan_truncated=scan_truncated
    )


def _transcript_entry_response(
    main: Path, booley_dir: Path, reader: JobReader, lock: threading.Lock, request: Request
) -> Response:
    worktree, _branch = _accepted_worktree(main, request.query_params.get("worktree"))
    wanted_dir = _clean_abs_param(
        request.query_params, "dir", "pass an absolute transcript directory as ?dir="
    )
    entry = request.query_params.get("entry")
    if not entry or not web_files.is_valid_entry_name(entry):
        raise _RefusalError(400, "entry must be a single filename without path separators")
    raw = _parse_bool_flag(request.query_params, "raw")
    download = _parse_bool_flag(request.query_params, "download")
    with lock:
        jobs = worktree_jobs(reader, worktree)
    resolved = web_files.resolve_transcript_entry(jobs, worktree, booley_dir, wanted_dir, entry)
    if resolved is None:
        raise _RefusalError(404, "no such transcript file in this worktree")
    response = (
        _raw_file_response(resolved, download=download)
        if raw or download
        else web_files.render_file_response(
            resolved,
            worktree,
            raw_url=web_files.transcript_entry_url(worktree, wanted_dir, entry, raw=True),
            dl_url=web_files.transcript_entry_url(
                worktree, wanted_dir, entry, raw=True, download=True
            ),
            extra_back=("Back to Transcripts", web_files.transcript_dir_url(worktree, wanted_dir)),
        )
    )
    if response is None:
        raise _RefusalError(404, "no such transcript file in this worktree")
    return response


def _artifacts_index_response(
    main: Path, booley_dir: Path, reader: JobReader, lock: threading.Lock, request: Request
) -> Response:
    worktree, _branch, registrations = _accepted_worktree_with_registrations(
        main, request.query_params.get("worktree")
    )
    job_key = request.query_params.get("job")
    if not job_key or not web_files.is_valid_card_key(job_key):
        raise _RefusalError(400, "job must be a valid Job card key")
    with lock:
        jobs = worktree_jobs(reader, worktree)
    resolved = web_files.resolve_job_artifacts(jobs, worktree, registrations, booley_dir, job_key)
    if resolved is None:
        raise _RefusalError(404, "no side artifacts for that Job in this worktree")
    job, artifacts = resolved
    return web_files.render_artifacts_index_response(
        worktree, job, artifacts, card_links.artifact_labels(artifacts)
    )


def _view_routes(
    main: Path, booley_dir: Path, reader: JobReader, lock: threading.Lock
) -> list[Route]:
    return [
        Route("/view/file", lambda req: _file_view_response(main, booley_dir, reader, lock, req)),
        Route(
            "/view/transcripts",
            lambda req: _transcript_dir_response(main, booley_dir, reader, lock, req),
        ),
        Route(
            "/view/transcript",
            lambda req: _transcript_entry_response(main, booley_dir, reader, lock, req),
        ),
        Route(
            "/view/artifacts",
            lambda req: _artifacts_index_response(main, booley_dir, reader, lock, req),
        ),
    ]


def _report_routes(
    main: Path, booley_dir: Path, reader: JobReader, lock: threading.Lock
) -> list[Route]:
    """``GET /report``, ``/report/job``, and ``/api/report``."""
    return [
        Route("/report", lambda req: _markdown_report_response(main, booley_dir, req)),
        Route("/report/job", lambda req: _report_page_response(main, reader, lock, req)),
        Route("/api/report", lambda req: _report_response(main, reader, lock, req)),
    ]


def create_app(
    main: Path,
    booley_dir: Path,
    *,
    proc_root: Path = Path("/proc"),
    cgroup: Path = Path("/sys/fs/cgroup"),
    features: frozenset[str] = frozenset(),
    flow_classes: Mapping[str, type[BuiltinFlow[Any]]] | None = None,
    persistent_engine: bool = False,
) -> Starlette:
    """The page and JSON application of the Project whose main checkout is *main*.

    The Jobs feed reads Jobs one request at a time: its Job reader's artifact cache and
    the CPU sampler keep state between reads. The waveform routes read Jobs through a
    reader and lock of their own.
    """
    slots = job_slots.slots_dir(booley_dir)
    reader = JobReader(booley_dir, main=main, slots_root=slots, proc_root=proc_root)
    sampler, processes = ResourceSampler(cgroup), ProcessSampler(proc_root)
    titles, lock = ThreadTitles(), threading.Lock()
    queries = web_waveform.EngineQueries(persistent=persistent_engine)

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        try:
            yield
        finally:
            queries.close()

    def snapshot(request: Request) -> Response:
        wt, branch, count, regs = _snapshot_worktree(main, booley_dir, request)
        results_limit = _parse_results_limit(request.query_params.get("results_limit"))
        with lock:
            body = read_snapshot(
                reader,
                sampler,
                processes=processes,
                slots=slots,
                proc_root=proc_root,
                worktree=wt,
                branch=branch,
                titles=titles,
                worktree_count=count,
                results_limit=results_limit,
                registrations=regs,
                booley_dir=booley_dir,
                features=features,
                flow_classes=flow_classes,
            )
        return JSONResponse(body)

    return Starlette(
        routes=[
            *_page_routes(main, booley_dir),
            *_report_routes(main, booley_dir, reader, lock),
            Route("/api/snapshot", snapshot),
            *_view_routes(main, booley_dir, reader, lock),
            *_run_routes(main, booley_dir, reader, lock),
            *_waveform_routes(main, booley_dir, slots, proc_root, queries=queries),
        ],
        exception_handlers={_RefusalError: _refuse},
        lifespan=lifespan,
    )


def serve(project_root: Path, port: int) -> int:
    """Serve the Project's Jobs on ``127.0.0.1:<port>`` until stopped."""
    try:
        features = enabled_features(project_root)
    except ValueError:  # An unparsable booley.toml: the page still serves, without gated routes.
        features = frozenset()
    app = create_app(
        resolve_main_checkout_root(project_root),
        BooleyPaths.from_ambient(project_root).common_dir,
        features=features,
        persistent_engine=True,
    )
    try:
        sock = loopback_http.listen(HOST, port)
    except loopback_http.PortUnavailableError as exc:
        print(f"booley dashboard: {exc}; choose another port with --port", file=sys.stderr)
        return 2
    print(f"Booley Dashboard (web): http://{HOST}:{sock.getsockname()[1]}", flush=True)
    loopback_http.serve(app, sock)
    return 0
