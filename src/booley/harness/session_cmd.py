"""``booley session``: the Sandbox lifecycle handlers, loaded only when the command runs."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from booley.core.booley_dir import BooleyPaths
from booley.harness import upgrade_cli
from booley.harness.cli_interrupt import CancelledRun
from booley.runtime.lifecycle_lock import LifecycleLockError

if TYPE_CHECKING:
    from booley.runtime.session import PairingLink, RelayStart, Sandbox


def _report_session_health(
    project_root: Path, *, startup_due_reason: str | None = None, started: bool = True
) -> None:
    """Surface the result, or the scheduled check, after Sandbox start."""
    from booley.runtime import health, health_presentation

    due_reason = startup_due_reason or health.due_reason(project_root)
    if due_reason is not None:
        timing = "from before startup " if started else ""
        print(
            f"Automatic Doctor is {'running' if started else 'due'} in the Sandbox ({due_reason}); "
            f"persisted findings {timing}will not be reported as current.",
            file=sys.stderr,
        )
        return
    snapshot = health.consume_changed_snapshot(project_root, channel="session-up")
    if snapshot is not None:
        prefix = "" if snapshot.assessment.clean else "warning: "
        print(f"{prefix}{health_presentation.brief_message(snapshot)}", file=sys.stderr)
        return


def _session_up(args: argparse.Namespace, project_root: Path) -> int:
    """Create or resume the headless Sandbox."""
    from booley.runtime import health
    from booley.runtime import session as sr

    _report_upgrade_before_session(project_root)
    startup_due_reason = health.due_reason(project_root)
    result = sr.ensure(
        project_root,
        rebuild=getattr(args, "rebuild", False),
        ui=not getattr(args, "no_ui", False),
        before_stop=_warn_standalone_jobs,
    )
    name = result.name
    _report_session_health(
        project_root, startup_due_reason=startup_due_reason, started=result.started
    )
    from booley.harness.doctor_deep import observe_deep_status

    print(observe_deep_status(project_root, container=name).render())
    print(f"Sandbox ready: {name}")
    if result.relay is not None:
        _report_relay(result.relay)
        _report_pairing(name, result.relay.port)
        print(
            "  work in a Booley UI thread and its terminal; from a host shell: booley session enter"
        )
    else:
        print("  enter it with: booley session enter")
    return 0


def _print_pairing(link: PairingLink) -> None:
    """Print a pairing link, which holds a one-time token."""
    from booley.runtime.session import PAIRING_TTL

    print(f"  pair a browser (link valid {PAIRING_TTL}): {link.url}")


def _report_pairing(name: str, port: int) -> None:
    """Print a pairing link; the Sandbox is up either way, so a failure only warns."""
    from booley.runtime import session as sr

    try:
        _print_pairing(sr.create_pairing_link(name, port))
    except sr.SessionError as exc:
        print(f"warning: no Booley UI pairing link: {exc}", file=sys.stderr)


def _report_relay(relay: RelayStart) -> None:
    """Print the host address of the T3 Code relay, warning when its port moved."""
    if relay.moved_from is not None:
        print(
            f"warning: 127.0.0.1:{relay.moved_from} is held by another process; the T3 Code "
            f"relay moved to 127.0.0.1:{relay.port}, so paired browsers must pair again.",
            file=sys.stderr,
        )
    print(f"  T3 Code relay: 127.0.0.1:{relay.port}")


def _report_upgrade_before_session(project_root: Path) -> None:
    """Observe host version state and advise before starting a Sandbox."""
    # Imported before the `try` so an import failure is not swallowed as advisory noise.
    from booley.harness import upgrade_review

    try:
        status = upgrade_review.observe(BooleyPaths.from_ambient(project_root).common_dir)
    except Exception:  # noqa: BLE001 — advisory state must never block Session startup
        return
    if status.condition is upgrade_review.ReviewCondition.CURRENT:
        return
    print(f"warning: {upgrade_cli.render_status(status)}", file=sys.stderr)


def _session_refresh(args: argparse.Namespace, project_root: Path) -> int:
    """Reconcile the Sandbox Image and replace its Sandbox."""
    from booley.harness.session_refresh import refresh
    from booley.harness.setup.common import configure_progress_output
    from booley.runtime import health

    configure_progress_output()

    verbose = getattr(args, "verbose", False)
    result = refresh(project_root, verbose=verbose, before_stop=_warn_standalone_jobs)
    _report_session_health(project_root, startup_due_reason=health.due_reason(project_root))
    print(result.message)
    return 0


def _session_enter(args: argparse.Namespace, project_root: Path) -> int:
    from booley.runtime import session as sr

    raw = list(getattr(args, "exec_cmd", []) or [])
    if raw and raw[0] == "--":
        raw = raw[1:]
    try:
        return sr.enter(
            project_root,
            raw or None,
            tty=sys.stdin.isatty() and sys.stdout.isatty(),
            cwd=getattr(args, "_session_cwd", None),
        )
    except KeyboardInterrupt:
        print("interrupted; session enter cancelled", file=sys.stderr)
        raise CancelledRun from None


def _warn_standalone_jobs(sandbox: Sandbox | None) -> None:
    """Tell the user which Standalone Jobs die with the Sandbox about to be stopped."""
    from booley.harness.sandbox_stop_warning import standalone_job_warnings

    for line in standalone_job_warnings(sandbox):
        print(line, file=sys.stderr)


def _session_down(_args: argparse.Namespace, project_root: Path) -> int:
    from booley.runtime import session as sr

    result = sr.down(project_root, before_stop=_warn_standalone_jobs)
    if result:
        details = []
        if result.headless:
            details.append(f"removed {sr.session_container_name(project_root)}")
        if result.t3_relay:
            details.append("stopped the T3 Code relay")
        print("; ".join(details) or "removed Sandbox resources")
    else:
        print("no Sandbox container for this Project")
    return 0


def _session_status(_args: argparse.Namespace, project_root: Path) -> int:
    from booley.runtime import session as sr

    print(sr.status(project_root))
    ui = sr.ui_status(project_root)
    if ui is not None:
        print(ui)
    return 0


def _session_pair(_args: argparse.Namespace, project_root: Path) -> int:
    from booley.runtime import session as sr

    _print_pairing(sr.pairing_link(project_root))
    return 0


def _session_validate(_args: argparse.Namespace, project_root: Path) -> int:
    from booley.runtime import session as sr

    print(sr.validate(project_root))
    return 0


def run_session(args: argparse.Namespace, project_root: Path) -> int:
    """Drive the Sandbox lifecycle (``booley session``)."""
    from booley.runtime import session as sr
    from booley.runtime.images import DockerCapacityError

    handlers: dict[str, Callable[[argparse.Namespace, Path], int]] = {
        "up": _session_up,
        "enter": _session_enter,
        "pair": _session_pair,
        "down": _session_down,
        "status": _session_status,
        "validate": _session_validate,
        "refresh": _session_refresh,
    }
    sub = getattr(args, "session_command", None) or "up"
    handler = handlers.get(sub)
    if handler is None:
        print(f"ERROR: unknown session subcommand {sub!r}", file=sys.stderr)
        return 2
    try:
        return handler(args, project_root)
    except DockerCapacityError as exc:
        print(f"ERROR: image-capacity: {exc}", file=sys.stderr)
        return 2
    except sr.SessionError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError:
        print("ERROR: docker not found on PATH.", file=sys.stderr)
        return 2
    except LifecycleLockError:
        raise
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
