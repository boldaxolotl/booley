"""In-Sandbox entry of the host's UI controls: ``python -m booley.harness.incontainer_t3``.

The host runs it through the hook shell, so it sees the hook's environment and working
directory. Verbs: ``start`` (the registrar's step for T3 Code and the web Dashboard),
``state`` (``<T3 Code> <Dashboard>``: ``running``, ``off`` or, for T3 Code, ``port-taken``,
then ``running``, ``off`` or, with no Agent CLI to start it for, ``skipped``),
``pair <relay port>`` (T3 Code's pairing reply on stdout, or ``port-taken`` and exit 1 when
another process holds T3 Code's port), and ``post-signin`` (after an in-Sandbox
sign-in, have T3 Code see it and apply Claude's credential-gated first-run settings).
"""

from __future__ import annotations

import argparse
import sys

from booley.config import agent
from booley.harness import incontainer_register
from booley.runtime import session


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="incontainer_t3")
    verbs = parser.add_subparsers(dest="verb", required=True)
    verbs.add_parser("start")
    verbs.add_parser("state")
    verbs.add_parser("pair").add_argument("port", type=int)
    verbs.add_parser("post-signin")
    return parser


def _post_signin() -> int:
    try:
        refreshed = session.finish_signin()
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not refreshed:
        print(
            "Booley UI has not seen the sign-in yet. It checks every 5 minutes; to use "
            "the agent now, open its provider settings and press refresh.",
            file=sys.stderr,
        )
    return 0


def main(argv: list[str]) -> int:
    """Run one verb; the pairing reply goes to stdout only, never to a log or stderr."""
    args = _parser().parse_args(argv)
    if args.verb == "start":
        print(incontainer_register.start_ui(agent.sandbox_agent_clis()))
    elif args.verb == "state":
        print(session.t3_ui_state(bool(agent.sandbox_agent_clis())))
    elif args.verb == "post-signin":
        return _post_signin()
    else:
        code, stdout, stderr = session.pair_t3_ui(args.port)
        if stdout:
            print(stdout)
        if stderr:
            print(stderr, file=sys.stderr)
        return code
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
