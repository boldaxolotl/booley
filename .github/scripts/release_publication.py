"""Verify, from a publication evidence record, that a release was published in full.

The record is the JSON object ``gather-publication-evidence`` prints, with exactly these
keys: ``version``, ``tag_commit``, ``publish_run``, ``docker_publish_run``,
``demo_smoke_job``, ``pypi_release``, ``github_release``, ``changelog_entry``,
``checksum_file``, ``bwave_archive``, ``sandbox_image`` and ``sandbox_riscv_image``. An
absent run, job, release, checksum file or archive is null. Nothing here reads a file,
the clock or the network, or changes anything.
"""

from __future__ import annotations

from typing import Any, NamedTuple

import release_readiness

from booley.core.boundary import BoundaryError, require_bool_value, require_list, require_str_value
from booley.runtime.changelog import StableVersion, parse_stable_version

DEMO_JOB = "PicoRV32 demo flows"
CHECKSUMS = "SHA256SUMS"
_PREFIX = "evidence record: "
_KEYS = (
    "version",
    "tag_commit",
    "publish_run",
    "docker_publish_run",
    "demo_smoke_job",
    "pypi_release",
    "github_release",
    "changelog_entry",
    "checksum_file",
    "bwave_archive",
    "sandbox_image",
    "sandbox_riscv_image",
)
_WORKFLOWS = {"publish_run": "Publish to PyPI", "docker_publish_run": "Publish Docker image"}
_IMAGES = ("sandbox_image", "sandbox_riscv_image")


class PublicationError(ValueError):
    """The evidence record cannot be verified."""


class Verdict(NamedTuple):
    """Whether one version is published in full, what exists, and what is wrong."""

    passed: bool
    version: StableVersion
    published: list[str]
    problems: list[str]

    def lines(self) -> list[str]:
        """Return the ``key=value`` lines a workflow step reads."""
        complete = f"every surface of {self.version} is published and matches"
        return [
            f"verdict={'pass' if self.passed else 'fail'}",
            f"version={self.version}",
            f"published={', '.join(self.published)}",
            f"reason={'; '.join(self.problems) or complete}",
        ]


def bwave_archive_name(version: StableVersion) -> str:
    return f"bwave-v{version}-linux-x86_64.tar.gz"


def _required_assets(version: StableVersion) -> tuple[str, ...]:
    return (
        f"booley_rtl-{version}-py3-none-any.whl",
        f"booley_rtl-{version}.tar.gz",
        bwave_archive_name(version),
        CHECKSUMS,
        "THIRD_PARTY_NOTICES.md",
    )


def _text(value: object, name: str) -> str:
    return require_str_value(value, field=_PREFIX + name, allow_empty=True)


def _optional_text(value: object, name: str) -> str | None:
    return None if value is None else _text(value, name)


def _conclusion(value: object, name: str) -> str | None:
    text = _optional_text(value, name)
    if text is not None and release_readiness.CONCLUSION.fullmatch(text) is None:
        raise PublicationError(f"{_PREFIX}{name} is not a conclusion: {text!r}")
    return text


def _object(value: object, name: str, keys: tuple[str, ...]) -> dict[str, Any] | None:
    return None if value is None else release_readiness.record_fields(value, name, keys)


def _commit(value: object, name: str) -> str:
    text = _text(value, name)
    if release_readiness.COMMIT.fullmatch(text) is None:
        raise PublicationError(f"{_PREFIX}{name} is not a commit: {text!r}")
    return text


def _check_types(record: dict[str, Any]) -> None:
    """Refuse a record with any value of the wrong shape, before judging any of it."""
    _commit(record["tag_commit"], "tag_commit")
    for key in _WORKFLOWS:
        release_readiness.read_run(record[key], key)
    job = _object(record["demo_smoke_job"], "demo_smoke_job", ("conclusion",))
    if job is not None:
        _conclusion(job["conclusion"], "demo_smoke_job.conclusion")
    for key in ("pypi_release", *_IMAGES):
        require_bool_value(record[key], field=_PREFIX + key)
    release = _object(record["github_release"], "github_release", ("body", "assets"))
    if release is not None:
        _text(release["body"], "github_release.body")
        field = f"{_PREFIX}github_release.assets"
        for name in require_list(release["assets"], field=field):
            require_str_value(name, field=field)
    _text(record["changelog_entry"], "changelog_entry")
    _optional_text(record["checksum_file"], "checksum_file")
    archive = _object(record["bwave_archive"], "bwave_archive", ("sha256", "reported_version"))
    if archive is not None:
        _text(archive["sha256"], "bwave_archive.sha256")
        _optional_text(archive["reported_version"], "bwave_archive.reported_version")


def _run_problems(record: dict[str, Any], version: StableVersion) -> list[str]:
    problems: list[str] = []
    tag_commit = record["tag_commit"]
    for key, workflow in _WORKFLOWS.items():
        label = f"{workflow} run for tag v{version}"
        run = record[key]
        if run is None:
            problems.append(f"no {label}")
            continue
        problems += release_readiness.unsuccessful(label, run["conclusion"])
        if run["commit"] != tag_commit:
            ran = f"ran on {run['commit'][:12]}, not tag commit {tag_commit[:12]}"
            problems.append(f"{label} {ran}")
    # Without the Docker run, its absence is already the problem.
    if record["docker_publish_run"] is not None:
        job = record["demo_smoke_job"]
        if job is None:
            problems.append(f"no {DEMO_JOB} job in the Publish Docker image run")
        else:
            problems += release_readiness.unsuccessful(f"{DEMO_JOB} job", job["conclusion"])
    return problems


def _archive_problems(record: dict[str, Any], version: StableVersion) -> list[str]:
    """Judge the archive the release lists; one the record could not read fails."""
    assets = record["github_release"]["assets"]
    name = bwave_archive_name(version)
    if name not in assets:
        return []
    problems: list[str] = []
    archive = record["bwave_archive"] or {"sha256": None, "reported_version": None}
    if CHECKSUMS in assets:
        line = f"{archive['sha256']}  {name}"  # The ``sha256sum`` text format.
        if line not in (record["checksum_file"] or "").split("\n"):
            problems.append(f"B-Wave archive {name} does not match {CHECKSUMS}")
    reported = archive["reported_version"]
    if reported is None:
        problems.append(f"B-Wave archive {name} reports no version")
    elif reported != f"bwave {version}":
        # repr(), so a line break in the binary's text cannot add an output line.
        problems.append(f"B-Wave archive {name} reports {reported!r}, not bwave {version}")
    return problems


def _release_problems(record: dict[str, Any], version: StableVersion) -> list[str]:
    release = record["github_release"]
    label = release_readiness.SURFACES["github_release"].format(version)
    if release is None:
        return [f"{label} is missing"]
    problems = [
        f"{label} has no asset {name}"
        for name in _required_assets(version)
        if name not in release["assets"]
    ]
    body, entry = release["body"], record["changelog_entry"]
    if not (body == entry or body + "\n" == entry or body == entry + "\n"):
        problems.append(f"{label} body differs from the changelog entry for {version}")
    return problems + _archive_problems(record, version)


def _published(record: dict[str, Any], version: StableVersion) -> list[str]:
    """What exists, whether or not it matches."""
    surfaces = {key: name.format(version) for key, name in release_readiness.SURFACES.items()}
    published = [surfaces["pypi_release"]] if record["pypi_release"] else []
    release = record["github_release"]
    if release is not None:
        published.append(surfaces["github_release"])
        published += [
            f"GitHub Release asset {name}"
            for name in _required_assets(version)
            if name in release["assets"]
        ]
    return published + [surfaces[key] for key in _IMAGES if record[key]]


def verify(record: object, target: str) -> Verdict:
    """Validate *record* whole, then judge every surface of release *target*."""
    version = parse_stable_version(target)
    try:
        fields = release_readiness.record_fields(record, "", _KEYS)
        if fields["version"] != str(version):
            raise PublicationError(
                f"evidence record was gathered for {fields['version']}, not {version}"
            )
        _check_types(fields)
    except (BoundaryError, release_readiness.ReadinessError) as exc:
        raise PublicationError(str(exc)) from exc
    surfaces = release_readiness.SURFACES
    problems = _run_problems(fields, version)
    if not fields["pypi_release"]:
        problems.append(f"{surfaces['pypi_release'].format(version)} is missing")
    problems += _release_problems(fields, version)
    problems += [
        f"{surfaces[key].format(version)} is missing" for key in _IMAGES if not fields[key]
    ]
    return Verdict(not problems, version, _published(fields, version), problems)
