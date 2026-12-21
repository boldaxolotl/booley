"""The Declared Reviews of a ``reviews.toml``, read without a checkout (issue #3271).

The reviews a Target declares live in ``<Booley Directory>/reviews.toml``::

    [defaults.review]  # fills the keys a Target's table leaves out
    resolve = "minor"

    [sim_core.review]
    rtl = ["spec", "bugs"]
    spec = "docs/spec.md"
    exclude = ["rtl/gen/*.sv"]

    [[sim_core.review.paths]]  # adds reviews over the files its globs match
    paths = ["rtl/*.sv"]
    rtl = ["security"]

This module checks everything that needs no checkout; the checks against the
Target catalog and the files are in :mod:`booley.review.review_resolution`.
"""

from __future__ import annotations

import posixpath
import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, ClassVar, Final, Literal, cast, get_args

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError
from pydantic_core import ErrorDetails, PydanticCustomError

from booley.core import booley_dir_parts
from booley.core.booley_dir import BOOLEY_DIR_NAME
from booley.measurement.metrics_file import table_header
from booley.runtime.pinned_history import FileCommitError, commit_config_dir, commit_file, raw_git
from booley.specialists.reviewer import RTL_FOCUSES, TB_FOCUS_CATEGORIES

REVIEWS_FILE = PurePosixPath(booley_dir_parts.REVIEWS_TOML.pattern).name

Role = Literal["rtl", "tb"]
Resolve = Literal["critical", "major", "minor"]

DEFAULT_RESOLVE: Final[Resolve] = "major"
_RESOLVES: Final[tuple[str, ...]] = get_args(Resolve)
_FOCUSES: Final[Mapping[str, tuple[str, ...]]] = {
    "rtl": RTL_FOCUSES,
    "tb": tuple(sorted(TB_FOCUS_CATEGORIES)),
}
_ROLE_PHRASE: Final[Mapping[str, str]] = {"rtl": "an RTL", "tb": "a testbench"}


@dataclass(frozen=True)
class PathReviews:
    """One ``[[<target>.review.paths]]`` entry, after it took ``spec`` and ``resolve``."""

    paths: tuple[str, ...]
    rtl: tuple[str, ...]
    tb: tuple[str, ...]
    spec: str | None
    resolve: Resolve
    inherited: frozenset[str]  # of "spec", "resolve": the keys taken from the Target's table


@dataclass(frozen=True)
class TargetReviews:
    """One ``[<target>.review]`` table after ``[defaults.review]`` filled its missing keys."""

    target: str  # the key as written
    rtl: tuple[str, ...]
    tb: tuple[str, ...]
    spec: str | None
    resolve: Resolve
    exclude: tuple[str, ...]
    paths: tuple[PathReviews, ...]
    inherited: frozenset[str]  # the keys filled from [defaults.review]


@dataclass(frozen=True)
class ReviewsLoadError:
    """One problem in the file, naming its table and key where it has them."""

    table: str  # "[sim_core.review]"; "" for the file or a top-level key
    key: str | None
    message: str

    def render(self) -> str:
        """The error as printed: ``[table] key: message``."""
        where = " ".join(part for part in (self.table, f"{self.key}:" if self.key else "") if part)
        return f"{where} {self.message}" if where else self.message


class ReviewsFileError(ValueError):
    """``reviews.toml`` has load errors; ``errors`` holds every one."""

    def __init__(self, errors: tuple[ReviewsLoadError, ...]) -> None:
        super().__init__(f"{REVIEWS_FILE} has {len(errors)} load error{'s' * (len(errors) != 1)}")
        self.errors = errors


def entry_header(target: str, number: int) -> str:
    """The name of the *number*-th (1-based) ``paths`` entry of *target* in an error."""
    return f"[{table_header(target, 'review', 'paths')}] #{number}"


def _focus_list(role: str) -> str:
    return ", ".join(_FOCUSES[role])


_FOCUS_ERROR: Final = "focus"
_REQUIRED: Final = {
    "missing": "is required: list the globs the entry covers",
    "too_short": "must not be empty",
}


def _focus_check(role: str) -> AfterValidator:
    """A validator that accepts only the focuses of *role*; the other role's get their own message."""
    other = "tb" if role == "rtl" else "rtl"

    def check(item: str) -> str:
        if item in _FOCUSES[role]:
            return item
        if item in _FOCUSES[other]:
            message = (
                f"{item!r} is {_ROLE_PHRASE[other]} focus, not {_ROLE_PHRASE[role]} focus; "
                f"use one of: {_focus_list(role)}"
            )
        else:
            message = f"unknown focus {item!r}; use one of: {_focus_list(role)}"
        raise PydanticCustomError(_FOCUS_ERROR, "{message}", {"message": message})

    return AfterValidator(check)


def _non_blank(path: str) -> str:
    if not path.strip():  # not a ``pattern``: str.strip() also strips U+001C to U+001F
        raise ValueError("blank")
    return path


_RtlFocus = Annotated[str, _focus_check("rtl")]
_TbFocus = Annotated[str, _focus_check("tb")]
_Spec = Annotated[str, AfterValidator(_non_blank)]
_STRINGS: Final = "must be a list of strings"
_SHARED_MESSAGES: Final[Mapping[str, str]] = {
    "rtl": _STRINGS,
    "tb": _STRINGS,
    "exclude": _STRINGS,
    "spec": "must be a non-empty path string",
    "resolve": f"must be one of: {', '.join(_RESOLVES)}",
}


class _Holder(BaseModel):
    """A ``[defaults]`` or ``[<target>]`` table: it holds only ``review``."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    messages: ClassVar[Mapping[str, str]] = {}

    review: object = None


class _Review(BaseModel):
    """The keys of ``[defaults.review]``; the field defaults are the built-in values."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    messages: ClassVar[Mapping[str, str]] = _SHARED_MESSAGES

    rtl: list[_RtlFocus] = []
    tb: list[_TbFocus] = []
    spec: _Spec | None = None
    resolve: Resolve = DEFAULT_RESOLVE
    exclude: list[str] = []


class _TargetReview(_Review):
    """The keys of ``[<target>.review]``; each ``paths`` item is read as a ``_PathEntry``."""

    messages: ClassVar[Mapping[str, str]] = {
        **_SHARED_MESSAGES,
        "paths": "must be an array of tables",
    }

    paths: list[object] = []


class _PathEntry(BaseModel):
    """One ``[[<target>.review.paths]]`` entry; a key it leaves out reads from the Target."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    messages: ClassVar[Mapping[str, str]] = {**_SHARED_MESSAGES, "paths": _STRINGS}

    paths: Annotated[list[str], Field(min_length=1)]
    rtl: list[_RtlFocus] = []
    tb: list[_TbFocus] = []
    spec: _Spec | None = None
    resolve: Resolve = DEFAULT_RESOLVE


_ModelT = type[_Holder] | type[_Review] | type[_PathEntry]


@dataclass(frozen=True)
class _Checked:
    """The keys of a table that passed, and its errors grouped by report phase."""

    kept: dict[str, Any]  # focus lists without their bad items; a key with another error is out
    unknown: list[ReviewsLoadError]
    invalid: list[ReviewsLoadError]  # by the key's position in the file
    required: list[ReviewsLoadError]  # entry ``paths`` missing or empty, after every value

    def errors(self) -> list[ReviewsLoadError]:
        return [*self.unknown, *self.invalid, *self.required]


def _check(
    model: _ModelT, header: str, raw: object, errors: list[ReviewsLoadError]
) -> _Checked | None:
    """Validate *raw* as *model*; ``None`` after a "must be a table" error appended to *errors*."""
    try:
        model.model_validate(raw)
    except ValidationError as exc:
        found = exc.errors()
        if not found[0]["loc"]:
            errors.append(ReviewsLoadError(header, None, "must be a table"))
            return None
        return _problems(model, header, cast(dict[str, Any], raw), found)
    return _Checked(dict(cast(dict[str, Any], raw)), [], [], [])


def _problems(
    model: _ModelT, header: str, raw: dict[str, Any], found: list[ErrorDetails]
) -> _Checked:
    """Turn Pydantic's errors into the errors ``reviews.toml`` reports, in their order."""
    position = {key: index for index, key in enumerate(raw)}
    by_key: dict[str, list[ErrorDetails]] = {}
    for error in found:
        by_key.setdefault(str(error["loc"][0]), []).append(error)
    fields = ", ".join(model.model_fields)
    unknown: list[ReviewsLoadError] = []
    invalid: list[ReviewsLoadError] = []
    required: list[ReviewsLoadError] = []
    kept = {key: value for key, value in raw.items() if key in model.model_fields}
    for key in sorted(by_key, key=lambda name: position.get(name, len(position))):
        group = by_key[key]
        kinds = {error["type"] for error in group}
        if kinds == {"extra_forbidden"}:
            unknown.append(ReviewsLoadError(header, key, f"unknown key; use one of: {fields}"))
        elif kinds <= _REQUIRED.keys():
            required.append(ReviewsLoadError(header, key, _REQUIRED[group[0]["type"]]))
            kept.pop(key, None)
        elif kinds == {_FOCUS_ERROR}:
            messages = dict.fromkeys(error["msg"] for error in group)
            invalid.extend(ReviewsLoadError(header, key, message) for message in messages)
            bad = {cast(int, error["loc"][1]) for error in group}
            kept[key] = [item for index, item in enumerate(raw[key]) if index not in bad]
        else:
            invalid.append(ReviewsLoadError(header, key, model.messages[key]))
            del kept[key]
    return _Checked(kept, unknown, invalid, required)


def _unique(values: object) -> tuple[str, ...]:
    """The strings of a list read from the file, each once, in written order."""
    return tuple(dict.fromkeys(cast(list[str], values)))


def _check_focus(
    header: str,
    rtl: tuple[str, ...],
    tb: tuple[str, ...],
    spec: str | None,
    suppressed: bool,
    errors: list[ReviewsLoadError],
) -> None:
    """Report a ``spec`` focus without a spec, or no focus at all (unless *suppressed*)."""
    if "spec" in rtl and spec is None:
        errors.append(
            ReviewsLoadError(header, "spec", "the 'spec' focus needs a spec path; set spec")
        )
    if not rtl and not tb and not suppressed:
        errors.append(ReviewsLoadError(header, "rtl", "declares no focus; set rtl or tb"))


def _held(header: str, raw: object, errors: list[ReviewsLoadError]) -> dict[str, Any] | None:
    """The ``review`` key of a ``[defaults]`` or ``[<target>]`` table, when it holds one."""
    checked = _check(_Holder, header, raw, errors)
    if checked is None:
        return None
    errors.extend(checked.errors())
    return checked.kept if "review" in checked.kept else None


def _read_defaults(data: Mapping[str, Any], errors: list[ReviewsLoadError]) -> dict[str, Any]:
    if "defaults" not in data:
        return {}
    held = _held("[defaults]", data["defaults"], errors)
    if held is None:
        return {}
    checked = _check(_Review, "[defaults.review]", held["review"], errors)
    if checked is None:
        return {}
    errors.extend(checked.errors())
    return checked.kept


def _read_target(
    key: str, value: object, defaults: Mapping[str, Any], errors: list[ReviewsLoadError]
) -> TargetReviews | None:
    held = _held(table_header(key), value, errors)
    if held is None:
        return None
    header = table_header(key, "review")
    checked = _check(_TargetReview, header, held["review"], errors)
    if checked is None:
        return None
    errors.extend(checked.unknown)
    own = checked.kept
    paths_errors = [error for error in checked.invalid if error.key == "paths"]
    values_errors = [error for error in checked.invalid if error.key != "paths"]
    errors.extend(values_errors)
    inherited = {name for name in _Review.model_fields if name not in own and name in defaults}
    effective = {**_Review().model_dump(), **{name: defaults[name] for name in inherited}, **own}
    rtl, tb = _unique(effective["rtl"]), _unique(effective["tb"])
    _check_focus(header, rtl, tb, effective["spec"], bool(values_errors), errors)
    errors.extend(paths_errors)
    entries = tuple(
        entry
        for number, item in enumerate(own.get("paths", []), 1)
        if (entry := _read_entry(entry_header(key, number), item, effective, errors)) is not None
    )
    return TargetReviews(
        key,
        rtl,
        tb,
        effective["spec"],
        effective["resolve"],
        _unique(effective["exclude"]),
        entries,
        frozenset(inherited),
    )


def _read_entry(
    header: str, item: object, target: Mapping[str, Any], errors: list[ReviewsLoadError]
) -> PathReviews | None:
    before = len(errors)
    checked = _check(_PathEntry, header, item, errors)
    if checked is None:
        return None
    errors.extend(checked.errors())
    own = checked.kept
    rtl, tb = _unique(own.get("rtl", [])), _unique(own.get("tb", []))
    spec, resolve = own.get("spec", target["spec"]), own.get("resolve", target["resolve"])
    _check_focus(header, rtl, tb, spec, len(errors) != before, errors)
    if len(errors) != before:
        return None
    inherited = frozenset(name for name in ("spec", "resolve") if name not in own)
    return PathReviews(_unique(own["paths"]), rtl, tb, spec, resolve, inherited)


def _read_reviews(
    data: Mapping[str, Any], errors: list[ReviewsLoadError]
) -> tuple[TargetReviews, ...]:
    defaults = _read_defaults(data, errors)
    tables = (
        _read_target(key, value, defaults, errors)
        for key, value in data.items()
        if key != "defaults"
    )
    return tuple(table for table in tables if table is not None)


def parse_reviews_as_written(raw: bytes) -> tuple[TargetReviews, ...]:
    """The effective Declared Reviews of ``reviews.toml`` content *raw*, read without a checkout.

    ``[defaults.review]`` fills each key a Target's table leaves out, key by key
    (the Target's value replaces the default whole; lists are not merged), and
    a Target without a table gets none. Target keys stay as written, and the
    checks that need the Target catalog or the files are skipped.
    Raises :class:`ReviewsFileError` holding every load error.
    """
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise ReviewsFileError((ReviewsLoadError("", None, f"is not UTF-8: {exc}"),)) from exc
    except tomllib.TOMLDecodeError as exc:
        raise ReviewsFileError((ReviewsLoadError("", None, f"is not valid TOML: {exc}"),)) from exc
    errors: list[ReviewsLoadError] = []
    tables = _read_reviews(data, errors)
    if errors:
        raise ReviewsFileError(tuple(errors))
    return tables


def declared_reviews_at(repository: Path, commit: str) -> tuple[TargetReviews, ...]:
    """The effective Declared Reviews of *commit*, read from Git objects.

    Reads ``reviews.toml`` from the folder where the commit keeps its Booley Config
    (``.booley`` when it holds none). A missing file declares nothing. No review runs
    and no checkout is made.

    Raises:
        ReviewsFileError: the file has load errors.
    """
    config_dir = commit_config_dir(repository, commit) or BOOLEY_DIR_NAME
    path = (PurePosixPath(config_dir) / REVIEWS_FILE).as_posix()
    raw = _resolved_file(repository, commit, path)
    return () if raw is None else parse_reviews_as_written(raw)


_GITLINK_MODE: Final = "160000"
_SYMLINK_MODE: Final = "120000"
_MAX_LINK_HOPS: Final = 8


def _tree_entry(repository: Path, commit: str, path: str) -> tuple[str, str] | None:
    """The (mode, object id) Git records for *path* at *commit*, or None when absent."""
    listing = raw_git(repository, "ls-tree", commit, "--", path).decode().strip()
    if not listing:
        return None
    meta = listing.split("\t", 1)[0].split()
    return meta[0], meta[2]


def _resolved_file(repository: Path, commit: str, path: str, hops: int = 0) -> bytes | None:
    """The content *path* has at *commit* as the Reviewer reads it, or None when absent.

    Follows a symlink at any component of the path inside the commit, and a path inside a
    submodule at the commit its gitlink pins. A link that leaves the repository, or more
    than ``_MAX_LINK_HOPS`` links, raises :class:`FileCommitError`.
    """
    if hops > _MAX_LINK_HOPS:
        raise FileCommitError(f"{path} passes through too many symlinks")
    parts = PurePosixPath(path).parts
    for index in range(1, len(parts) + 1):
        prefix = PurePosixPath(*parts[:index]).as_posix()
        entry = _tree_entry(repository, commit, prefix)
        if entry is None:
            return None
        mode, object_id = entry
        rest = PurePosixPath(*parts[index:]).as_posix() if index < len(parts) else None
        if mode == _GITLINK_MODE:
            if rest is None:
                raise FileCommitError(f"{path} is a submodule, not a file")
            return _resolved_file(repository / prefix, object_id, rest, hops)
        if mode == _SYMLINK_MODE:
            link = raw_git(repository, "cat-file", "blob", object_id).decode()
            parent = PurePosixPath(*parts[: index - 1]).as_posix()
            target = posixpath.normpath(posixpath.join(parent, link))
            if target.startswith("..") or posixpath.isabs(target):
                raise FileCommitError(f"{path} links outside the repository")
            followed = target if rest is None else f"{target}/{rest}"
            return _resolved_file(repository, commit, followed, hops + 1)
    return commit_file(repository, commit, path)


def _spec_paths(declared: tuple[TargetReviews, ...]) -> Iterator[str]:
    for table in declared:
        if table.spec:
            yield table.spec
        yield from (entry.spec for entry in table.paths if entry.spec)


def _spec_changed(repository: Path, commit: str, base: str, spec: str) -> bool:
    """Whether *spec* differs between the Base and the commit; unreadable counts as changed."""
    try:
        return _resolved_file(repository, base, spec) != _resolved_file(repository, commit, spec)
    except (FileCommitError, ValueError):
        return True


def review_rules_changes(repository: Path, commit: str, base: str) -> tuple[str, ...]:
    """What the commit changed in its review rules since *base*: the files, as declared.

    ``reviews.toml`` when the effective Declared Reviews differ (read with
    :func:`declared_reviews_at`; a Base side that cannot be read counts as different), then
    each declared spec path, from either side, whose content differs. Both sides are read
    as the Reviewer reads them: through symlinks, and into submodules at their pinned
    commit. The commit's own declarations are read as :func:`declared_reviews_at` does and
    their errors propagate.
    """
    after = declared_reviews_at(repository, commit)
    before: tuple[TargetReviews, ...] | None
    try:
        before = declared_reviews_at(repository, base)
    except (ReviewsFileError, ValueError, FileCommitError):
        before = None
    changed: list[str] = []
    if before is None or frozenset(before) != frozenset(after):
        changed.append(REVIEWS_FILE)
    specs = sorted({*_spec_paths(after), *_spec_paths(before or ())})
    changed.extend(spec for spec in specs if _spec_changed(repository, commit, base, spec))
    return tuple(changed)
