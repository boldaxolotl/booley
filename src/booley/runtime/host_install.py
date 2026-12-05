"""Identity and authority for the one canonical Booley host installation."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

from booley.core.boundary import BoundaryError, require_dict, require_int, require_str
from booley.core.differences import format_differences
from booley.core.user_paths import config_dir
from booley.runtime.build_metadata import current_build_metadata
from booley.runtime.platform_paths import run_captured_bounded, same_host_path

_SCHEMA_VERSION = 1
_STATE_FILENAME = "host-installation.json"
_INSTALLED_PACKAGE_DIRS = {"site-packages", "dist-packages"}
_EPHEMERAL_PARTS = {".runtime", ".worktrees", "qa-runs"}
_VERSION_TIMEOUT_S = 5.0
SHADOWED_INSTALL_FIX = (
    "remove or upgrade the installs listed before the one you want, "
    "or run `booley bootstrap --update` to record the running one"
)


class HostInstallationError(RuntimeError):
    """The canonical host-installation identity is absent, invalid, or different."""


class MissingHostInstallationError(HostInstallationError):
    """The canonical registration does not exist."""


@dataclass(frozen=True, slots=True)
class HostInstallationInspection:
    """Read-only registration readiness, independent of mutation authority."""

    pending: bool = False
    error: str | None = None


@dataclass(frozen=True, slots=True)
class HostInstallationIdentity:
    """Persisted identity of the wheel allowed to mutate host-owned state."""

    schema_version: int
    executable: str
    interpreter: str
    distribution_root: str
    version: str
    revision: str
    payload_fingerprint: str


def host_identity_differences(
    recorded: HostInstallationIdentity, actual: HostInstallationIdentity
) -> str:
    """Render every safe canonical-installation identity difference."""
    return format_differences(asdict(recorded), asdict(actual))


def host_installation_path() -> Path:
    """Return the machine-maintained identity path, separate from host policy."""
    return config_dir() / _STATE_FILENAME


def _resolved_executable() -> Path:
    raw = Path(sys.argv[0])
    located = shutil.which(str(raw)) if not raw.is_absolute() else str(raw)
    return Path(located or raw).resolve()


def _tree_fingerprint(root: Path) -> str:
    digest = hashlib.sha256()
    for child in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        if not child.is_file() or "__pycache__" in child.parts or child.suffix == ".pyc":
            continue
        relative = child.relative_to(root).as_posix().encode()
        digest.update(relative + b"\0" + hashlib.sha256(child.read_bytes()).digest())
    return digest.hexdigest()


def current_host_installation(package_resource: Path) -> HostInstallationIdentity:
    """Describe the installed Booley distribution supplying *package_resource*."""
    import booley

    package_root = Path(booley.__file__).resolve().parent
    resolved_resource = package_resource.resolve()
    try:
        resolved_resource.relative_to(package_root)
    except ValueError as exc:
        raise HostInstallationError(
            f"package resource is not owned by the imported Booley distribution: "
            f"{resolved_resource}"
        ) from exc
    metadata = current_build_metadata()
    fingerprint = metadata.payload_fingerprint or _tree_fingerprint(package_root)
    return HostInstallationIdentity(
        schema_version=_SCHEMA_VERSION,
        executable=str(_resolved_executable()),
        interpreter=str(Path(sys.executable).resolve()),
        distribution_root=str(package_root.parent),
        version=metadata.version,
        revision=metadata.revision,
        payload_fingerprint=fingerprint,
    )


def _eligibility_error(package_resource: Path) -> str | None:
    resolved = package_resource.resolve()
    temporary_root = Path(tempfile.gettempdir()).resolve()
    if resolved == temporary_root or resolved.is_relative_to(temporary_root):
        return (
            f"Booley package resource is inside temporary filesystem state: {resolved}; "
            "temporary QA installations cannot manage machine-global resources"
        )
    if not any(part in _INSTALLED_PACKAGE_DIRS for part in resolved.parts):
        return f"Booley package resource is not from an installed wheel: {resolved}"
    if _EPHEMERAL_PARTS.intersection(resolved.parts):
        return (
            f"Booley package resource is inside ephemeral workspace state: {resolved}; "
            "temporary worktrees and QA runs cannot manage machine-global resources"
        )
    return None


def _parse_identity(raw: object) -> HostInstallationIdentity:
    values = require_dict(raw, field="host installation identity")
    schema = require_int(values.get("schema_version"), field="schema_version")
    if schema != _SCHEMA_VERSION:
        raise BoundaryError(f"unsupported host installation schema {schema}")
    return HostInstallationIdentity(
        schema_version=schema,
        executable=require_str(values, "executable"),
        interpreter=require_str(values, "interpreter"),
        distribution_root=require_str(values, "distribution_root"),
        version=require_str(values, "version"),
        revision=require_str(values, "revision"),
        payload_fingerprint=require_str(values, "payload_fingerprint"),
    )


def load_host_installation(path: Path | None = None) -> HostInstallationIdentity:
    """Load and validate the canonical host-installation identity."""
    source = path or host_installation_path()
    try:
        return _parse_identity(json.loads(source.read_text(encoding="utf-8")))
    except FileNotFoundError as exc:
        raise MissingHostInstallationError(
            "canonical host installation is not recorded; run `booley bootstrap` "
            "from the intended installed wheel"
        ) from exc
    except (BoundaryError, json.JSONDecodeError, OSError, UnicodeError) as exc:
        raise HostInstallationError(
            f"cannot read host installation identity {source}: {exc}"
        ) from exc


def _validated_candidate(package_resource: Path) -> HostInstallationIdentity:
    try:
        return _parse_identity(asdict(current_host_installation(package_resource)))
    except BoundaryError as exc:
        remedy = (
            "install a build made from a complete source checkout "
            "(build a development wheel with "
            "`python3 -P .github/scripts/build_development_wheel.py`)"
            if str(exc).startswith("revision ")
            else "reinstall a valid build"
        )
        raise HostInstallationError(f"invalid build identity: {exc}; {remedy}") from exc


def _write_identity(identity: HostInstallationIdentity, path: Path) -> None:
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        content = json.dumps(asdict(identity), indent=2, sort_keys=True) + "\n"
        try:
            temporary.write_text(content, encoding="utf-8")
            if os.name != "nt":
                temporary.chmod(0o600)
            if load_host_installation(temporary) != identity:
                raise HostInstallationError("serialized host installation identity differs")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    except (OSError, UnicodeError) as exc:
        raise HostInstallationError(
            f"cannot write host installation identity {path}: {exc}"
        ) from exc


def _path_executables() -> list[Path]:
    """Resolved `booley` executables on PATH, in order, each file once."""
    name = "booley.exe" if os.name == "nt" else "booley"
    found: list[Path] = []
    for entry in os.get_exec_path():
        candidate = Path(entry) / name
        try:
            if not (candidate.is_file() and os.access(candidate, os.X_OK)):
                continue
            resolved = candidate.resolve()
        except OSError:  # a PATH directory that cannot be searched
            continue
        if not any(same_host_path(resolved, kept) for kept in found):
            found.append(resolved)
    return found


def _executable_version(executable: Path) -> str | None:
    """Version printed by `executable --version`, or None when unreadable."""
    try:
        result = run_captured_bounded(
            [str(executable), "--version"], timeout=_VERSION_TIMEOUT_S, stdin=subprocess.DEVNULL
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    words = result.stdout.split()
    if result.returncode != 0 or len(words) < 2 or words[0] != "booley":
        return None
    return words[1]


def _launcher(identity: HostInstallationIdentity) -> Path:
    """The identity's executable, with the `.exe` Windows launchers drop from argv[0]."""
    path = Path(identity.executable)
    with_suffix = path.with_suffix(".exe")
    if not path.suffix and not path.exists() and with_suffix.exists():
        return with_suffix
    return path


def shadowing_installs(
    recorded: HostInstallationIdentity, running: HostInstallationIdentity
) -> str | None:
    """List every `booley` on PATH when two or more exist, else None."""
    executables = _path_executables()
    if len(executables) < 2:
        return None
    launchers = {"recorded": _launcher(recorded), "running": _launcher(running)}
    entries: list[str] = []
    for executable in executables:
        is_running = same_host_path(executable, launchers["running"])
        version = running.version if is_running else _executable_version(executable)
        marks = "".join(
            f", {label}"
            for label in ("recorded", "running")
            if same_host_path(executable, launchers[label])
        )
        shown = f"v{version}" if version else "version unknown"
        entries.append(f"{executable} ({shown}{marks})")
    return "`booley` executables on PATH, first one runs: " + ", ".join(entries)


def _mismatch_message(
    lead: str, recorded: HostInstallationIdentity, running: HostInstallationIdentity, remedy: str
) -> str:
    listing = shadowing_installs(recorded, running)
    tail = f"{listing}; {SHADOWED_INSTALL_FIX}" if listing else remedy
    return f"{lead} ({host_identity_differences(recorded, running)}); {tail}"


def register_host_installation(
    package_resource: Path, *, update: bool = False, path: Path | None = None
) -> HostInstallationIdentity:
    """Record this eligible wheel as canonical, refusing implicit updates."""
    if error := _eligibility_error(package_resource):
        raise HostInstallationError(error)
    destination = path or host_installation_path()
    candidate = _validated_candidate(package_resource)
    if destination.exists() and not update:
        current = load_host_installation(destination)
        if current != candidate:
            raise HostInstallationError(
                _mismatch_message(
                    "a different canonical host installation is already recorded",
                    current,
                    candidate,
                    "run `booley bootstrap --update` after an intentional upgrade",
                )
            )
        return current
    _write_identity(candidate, destination)
    persisted = load_host_installation(destination)
    if persisted != candidate:
        raise HostInstallationError(
            f"persisted host installation identity {destination} differs from this build"
        )
    return persisted


def host_install_error(package_resource: Path, *, path: Path | None = None) -> str | None:
    """Explain why this process cannot mutate Booley host-owned state."""
    if error := _eligibility_error(package_resource):
        return error + "; run the canonical host `booley bootstrap`"
    try:
        expected = load_host_installation(path)
        actual = current_host_installation(package_resource)
    except HostInstallationError as exc:
        return str(exc)
    if actual != expected:
        return _mismatch_message(
            "this Booley process does not match the canonical host installation",
            expected,
            actual,
            "run the canonical host `booley bootstrap --update` if this upgrade is intentional",
        )
    return None


def inspect_host_installation(package_resource: Path) -> HostInstallationInspection:
    """Distinguish an eligible unregistered wheel from invalid host state."""
    if error := _eligibility_error(package_resource):
        return HostInstallationInspection(
            error=error + "; run the canonical host `booley bootstrap`"
        )
    try:
        candidate = _validated_candidate(package_resource)
        recorded = load_host_installation()
    except MissingHostInstallationError:
        return HostInstallationInspection(pending=True)
    except HostInstallationError as exc:
        return HostInstallationInspection(
            error=f"{exc}; restore the recorded identity or reinstall a valid installed build"
        )
    except OSError as exc:
        return HostInstallationInspection(
            error=f"cannot inspect installed Booley resources at {package_resource}: {exc}; "
            "restore package read access or reinstall a valid build"
        )
    if recorded != candidate:
        return HostInstallationInspection(
            error=_mismatch_message(
                "this Booley process does not match the canonical host installation",
                recorded,
                candidate,
                "run `booley bootstrap --update` if this upgrade is intentional",
            )
        )
    return HostInstallationInspection()
