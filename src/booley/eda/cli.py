"""Host-only ``booley eda`` administration CLI."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Protocol, cast

from booley.core.checkout_role import SourceCheckoutProjectError, require_project_checkout

from .provisioning import authority

_Record = dict[str, object]
_Records = list[_Record]
_Result = _Record | _Records


class GrantMutator(Protocol):
    """Outer-composition interface for coordinated grant mutations."""

    def add(
        self, project: Path, kind: str, *, installation: str | None, license_profile: str | None
    ) -> authority.ProjectGrant: ...

    def revoke(self, project: Path, kind: str) -> authority.ProjectGrant: ...


class RecordView(Protocol):
    """Outer-composition interface for the human view of registered records."""

    def table(
        self,
        records: _Records,
        columns: Sequence[tuple[str, str]],
        *,
        empty: str,
        caps: Mapping[int, int],
    ) -> str: ...

    def fields(self, title: str, record: _Record) -> str: ...


#: ``(header, record field)`` columns of the ``list`` tables.
_INSTALLATION_COLUMNS = (
    ("Name", "name"),
    ("Kind", "kind"),
    ("Version", "version"),
    ("Arch", "architecture"),
    ("Source", "source"),
)
_LICENSE_COLUMNS = (
    ("Name", "name"),
    ("Kind", "kind"),
    ("Server", "server_ipv4"),
    ("Host ID", "server_hostid"),
    ("lmgrd port", "lmgrd_port"),
    ("Vendor port", "vendor_port"),
)
#: Visible-character cap on the installation ``Source`` column (index 4).
_SOURCE_CAPS = {4: 48}


def add_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Add the grouped EDA authority command tree."""
    parser = subparsers.add_parser("eda", help="Manage host commercial-EDA authority")
    groups = parser.add_subparsers(dest="eda_group", required=True)
    _installation_parser(groups)
    _license_parser(groups)
    _grant_parser(groups)


def _installation_parser(groups: argparse._SubParsersAction) -> None:
    parser = groups.add_parser("installation", help="Manage EDA installations")
    actions = parser.add_subparsers(dest="eda_action", required=True)
    register = actions.add_parser("register", help="Register an installed EDA tool")
    register.add_argument("name", help="Name to register the installation under")
    register.add_argument("--kind", choices=("vivado",), required=True, help="EDA tool")
    register.add_argument(
        "--source", type=Path, required=True, help="Release root directory of the installation"
    )
    _add_json_option(register)
    remove = actions.add_parser("remove", help="Remove an installation that no Grant uses")
    remove.add_argument("name", help="Registered installation name")
    _add_json_option(remove)
    _add_json_option(actions.add_parser("list", help="List registered installations"))
    show = actions.add_parser("show", help="Show one registered installation")
    show.add_argument("name", help="Registered installation name")
    _add_json_option(show)


def _license_parser(groups: argparse._SubParsersAction) -> None:
    parser = groups.add_parser("license", help="Manage fixed License Profiles")
    actions = parser.add_subparsers(dest="eda_action", required=True)
    register = actions.add_parser("register", help="Register a FlexNet license server")
    register.add_argument("name", help="Name to register the License Profile under")
    register.add_argument("--server-ipv4", required=True, help="License server IPv4 address")
    register.add_argument("--server-hostid", required=True, help="License server host ID")
    register.add_argument("--lmgrd-port", type=int, required=True, help="lmgrd TCP port")
    register.add_argument("--vendor-port", type=int, required=True, help="Vendor daemon TCP port")
    _add_json_option(register)
    remove = actions.add_parser("remove", help="Remove a License Profile that no Grant uses")
    remove.add_argument("name", help="Registered License Profile name")
    _add_json_option(remove)
    _add_json_option(actions.add_parser("list", help="List registered License Profiles"))
    show = actions.add_parser("show", help="Show one registered License Profile")
    show.add_argument("name", help="Registered License Profile name")
    _add_json_option(show)


def _grant_parser(groups: argparse._SubParsersAction) -> None:
    parser = groups.add_parser("grant", help="Manage exact Project grants")
    actions = parser.add_subparsers(dest="eda_action", required=True, metavar="{add,revoke}")
    add = actions.add_parser("add", help="Grant one Project use of an EDA tool")
    add.add_argument("project", type=Path, help="Project folder")
    add.add_argument("--kind", choices=("vivado",), required=True, help="EDA tool")
    add.add_argument("--installation", help="Registered installation the Project may use")
    add.add_argument("--license-profile", help="Registered License Profile the Project may use")
    _add_json_option(add)
    revoke = actions.add_parser("revoke", help="Revoke a Project's Grant")
    revoke.add_argument("project", type=Path, help="Project folder of the Grant")
    revoke.add_argument("--kind", choices=("vivado",), required=True, help="EDA tool")
    _add_json_option(revoke)


def _add_json_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="Print the result as JSON")


def run(
    args: argparse.Namespace,
    _project_root: Path,
    *,
    grant_mutator: GrantMutator,
    record_view: RecordView,
) -> int:
    """Execute one authority operation with human output or explicit JSON."""
    try:
        value = _dispatch(args, grant_mutator=grant_mutator)
    except (authority.AuthorityError, SourceCheckoutProjectError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if value is not None and getattr(args, "json", False):
        print(json.dumps(value, indent=2, sort_keys=True))
    elif value is not None:
        _render_human(args, value, record_view)
    return 0


def _dispatch(args: argparse.Namespace, *, grant_mutator: GrantMutator) -> _Result:
    group = args.eda_group
    action = args.eda_action
    if group == "installation":
        return _installation_action(args, action)
    if group == "license":
        return _license_action(args, action)
    if group == "grant":
        return _grant_action(args, action, grant_mutator=grant_mutator)
    raise authority.AuthorityError(f"unknown EDA authority group: {group}")


def _installation_action(args: argparse.Namespace, action: str) -> _Result:
    if action == "register":
        return asdict(authority.register_installation(args.name, args.kind, args.source))
    if action == "remove":
        authority.remove_installation(args.name)
        return {"removed": args.name}
    state = authority.load_state()
    if action == "show":
        record = state.installations.get(args.name)
        if record is None:
            raise authority.AuthorityError(f"EDA installation {args.name!r} is not registered")
        return asdict(record)
    return [asdict(item) for _, item in sorted(state.installations.items())]


def _license_action(args: argparse.Namespace, action: str) -> _Result:
    if action == "register":
        profile = authority.register_license(
            args.name,
            server_ipv4=args.server_ipv4,
            server_hostid=args.server_hostid,
            lmgrd_port=args.lmgrd_port,
            vendor_port=args.vendor_port,
        )
        return asdict(profile)
    if action == "remove":
        authority.remove_license(args.name)
        return {"removed": args.name}
    state = authority.load_state()
    if action == "show":
        profile = state.licenses.get(args.name)
        if profile is None:
            raise authority.AuthorityError(f"License Profile {args.name!r} is not registered")
        return asdict(profile)
    return [asdict(item) for _, item in sorted(state.licenses.items())]


def _grant_action(
    args: argparse.Namespace, action: str, *, grant_mutator: GrantMutator
) -> _Result:
    # Missing revoke targets retain the authority's exact recorded-identity
    # recovery; their former checkout boundary can no longer be inspected.
    role_targets = (
        (args.project,)
        if action == "add"
        else (Path(os.path.normpath(str(args.project.absolute()))), args.project)
    )
    for target in role_targets:
        _require_grant_checkout(target, allow_missing=action == "revoke")
    if action == "add":
        grant = grant_mutator.add(
            args.project,
            args.kind,
            installation=args.installation,
            license_profile=args.license_profile,
        )
        return asdict(grant)
    grant = grant_mutator.revoke(args.project, args.kind)
    result = asdict(grant)
    result["residual_resources"] = []
    return result


def _require_grant_checkout(project: Path, *, allow_missing: bool) -> None:
    """Inspect checkout role without treating denied access as missing state."""
    try:
        if allow_missing:
            try:
                project.stat()
            except (FileNotFoundError, NotADirectoryError):
                return
        require_project_checkout(project)
    except PermissionError as exc:
        raise authority.AuthorityError(f"cannot inspect Project Root {project}: {exc}") from exc


def _render_human(args: argparse.Namespace, value: _Result, record_view: RecordView) -> None:
    if args.eda_group == "installation":
        _render_installation(args.eda_action, value, record_view)
    elif args.eda_group == "license":
        _render_license(args.eda_action, value, record_view)
    else:
        _render_grant(args.eda_action, value)


def _render_installation(action: str, value: _Result, record_view: RecordView) -> None:
    if action == "register":
        item = cast(_Record, value)
        print(
            f"Registered {item['kind']} EDA installation {item['name']!r} from {item['source']}."
        )
    elif action == "remove":
        print(f"Removed EDA installation {cast(_Record, value)['removed']!r}.")
    elif action == "show":
        print(record_view.fields("EDA installation", cast(_Record, value)))
    else:
        print(
            record_view.table(
                cast(_Records, value),
                _INSTALLATION_COLUMNS,
                empty="No EDA installations registered.",
                caps=_SOURCE_CAPS,
            )
        )


def _render_license(action: str, value: _Result, record_view: RecordView) -> None:
    if action == "register":
        item = cast(_Record, value)
        print(
            f"Registered License Profile {item['name']!r} for "
            f"{item['server_ipv4']}:{item['lmgrd_port']}."
        )
    elif action == "remove":
        print(f"Removed License Profile {cast(_Record, value)['removed']!r}.")
    elif action == "show":
        print(record_view.fields("License Profile", cast(_Record, value)))
    else:
        print(
            record_view.table(
                cast(_Records, value),
                _LICENSE_COLUMNS,
                empty="No License Profiles registered.",
                caps={},
            )
        )


def _render_grant(action: str, value: _Result) -> None:
    item = cast(_Record, value)
    if action == "add":
        print(
            f"Granted {item['kind']} EDA access to {item['project_root']} "
            f"using {_grant_authority_summary(item)}."
        )
    else:
        print(f"Revoked {item['kind']} EDA access for {item['project_root']}.")


def _grant_authority_summary(item: _Record) -> str:
    selected = []
    if item.get("installation"):
        selected.append(f"installation {item['installation']!r}")
    if item.get("license_profile"):
        selected.append(f"License Profile {item['license_profile']!r}")
    return " and ".join(selected) or "no installation or License Profile"
