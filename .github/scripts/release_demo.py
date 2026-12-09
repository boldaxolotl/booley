"""Repin the Fly demo image's Dockerfile to a released RISC-V Sandbox Image by digest.

In the demo repository's ``fly/Dockerfile`` it rewrites the image reference of the one
``FROM`` that names the Sandbox Image repository, and nothing else.

Run as ``release.py repin-demo``. The caller provides, in the environment, what
the tools it runs need:

* ``GH_TOKEN`` with write access to the demo repository, for ``gh`` and, through
  the Git credential helper, ``git push``;
* Booley's confidential vocabulary key (``BOOLEY_LEAK_GUARD_KEY_B64``, or the key
  directory ``BOOLEY_LEAK_GUARD_KEY_DIR``), for the pull request text scan and
  fallback unsealing;
* optionally, the demo guard's vocabulary (``BOOLEY_LEAK_GUARD_CONFIG_B64`` or
  ``BOOLEY_LEAK_GUARD_CONFIG``) and an allowlist that admits the commit identity
  (``BOOLEY_LEAK_GUARD_ALLOWED_AUTHORS``, or the vocabulary's own). When neither
  vocabulary variable is set (or is blank), this module unseals Booley's sealed
  vocabulary in memory and passes it as ``BOOLEY_LEAK_GUARD_CONFIG_B64``. The
  demo guard sees only these variables, ``PATH``, and ``HOME`` (never ``GH_TOKEN``
  or Booley's decryption key).

``gh``, ``git`` and ``docker`` come from ``PATH``. Docker reads the registry only;
those calls have no timeout of their own, so the caller bounds the whole run.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

import confidential_content_guard

from booley.core.boundary import require_dict
from booley.runtime.changelog import parse_stable_version
from booley.runtime.images.docker_base_contract import resolve_labeled_image_remote

BOOLEY_REPOSITORY = "boldaxolotl/booley"
DEMO_REPOSITORY = "boldaxolotl/booley-prj-picorv32"
IMAGE_REPOSITORY = "ghcr.io/boldaxolotl/booley-sandbox-riscv"
DEMO_DOCKERFILE = "fly/Dockerfile"
DEMO_GUARD = ".github/scripts/confidential_content_guard.py"
_BOOLEY_GUARD = Path(__file__).resolve().with_name("confidential_content_guard.py")
_VERSION_LABEL = "org.opencontainers.image.version"
# A FROM line whose image names the Sandbox Image repository, after any --flags.
_SANDBOX_FROM = re.compile(
    r"^[ \t]*FROM(?:[ \t]+--\S+)*[ \t]+(?P<image>"
    + re.escape(IMAGE_REPOSITORY)
    + r"(?:[:@]\S*)?)(?=\s|$)",
    re.IGNORECASE | re.MULTILINE,
)
# A FROM line continued onto the next (``\`` or, under ``# escape=``, a backtick).
_CONTINUED_FROM = re.compile(r"^[ \t]*FROM\b[^\r\n]*[\\`][ \t]*\r?$", re.IGNORECASE | re.MULTILINE)
# The demo's image, pinned by a tag, a digest, or both.
_DEMO_IMAGE = re.compile(
    re.escape(IMAGE_REPOSITORY)
    + r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]*(?:@sha256:[0-9a-f]{64})?|@sha256:[0-9a-f]{64})"
)
# All of the environment that the demo repository's own code sees: no token or Booley key.
_DEMO_GUARD_ENV = (
    "PATH",
    "HOME",
    "BOOLEY_LEAK_GUARD_CONFIG_B64",
    "BOOLEY_LEAK_GUARD_CONFIG",
    "BOOLEY_LEAK_GUARD_ALLOWED_AUTHORS",
)
_DEMO_PR_URL = re.compile(
    rf"https://github\.com/{re.escape(DEMO_REPOSITORY)}/pull/(?P<number>[1-9][0-9]*)"
)
_COMMAND_TIMEOUT_S = 600
_DETAIL_CHARS = 2000


class RepinError(ValueError):
    """The demo repin failed; the message names the step."""


class Identity(NamedTuple):
    """Who authors and commits the repin."""

    name: str
    email: str


class _Change(NamedTuple):
    """The repin commit in the temporary clone."""

    clone: Path
    default: str
    base: str
    head: str
    branch: str
    title: str
    old_image: str
    new_image: str


def _detail(exc: Exception) -> str:
    if not isinstance(exc, subprocess.CalledProcessError):
        return str(exc)
    output = exc.stderr or exc.stdout or ""
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace")
    command = " ".join(str(word) for word in exc.cmd)
    return f"{command} exited {exc.returncode}: {output.strip()[-_DETAIL_CHARS:]}"


@contextmanager
def _step(name: str) -> Iterator[None]:
    try:
        yield
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RepinError(f"repin demo failed at {name}: {_detail(exc)}") from exc


def _run(
    argv: list[str],
    *,
    cwd: Path | None = None,
    stdin: str = "",
    env: Mapping[str, str] | None = None,
) -> str:
    """Run one command and return its UTF-8 output with line endings unchanged."""
    result = subprocess.run(
        argv,
        cwd=cwd,
        input=stdin.encode("utf-8"),
        env=env,
        capture_output=True,
        check=True,
        timeout=_COMMAND_TIMEOUT_S,
    )
    return result.stdout.decode("utf-8")


def _git(clone: Path, *args: str, env: Mapping[str, str] | None = None) -> str:
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    return _run(["git", *args], cwd=clone, env=environment)


def require_release(version: str) -> None:
    """Require the published GitHub Release ``v<version>``."""
    tag = f"v{version}"
    endpoint = f"repos/{BOOLEY_REPOSITORY}/releases/tags/{tag}"
    answer = _run(["gh", "api", "--method", "GET", endpoint])
    release = require_dict(json.loads(answer), field="GitHub Release")
    if release.get("tag_name") != tag:
        raise ValueError(f"GitHub did not answer with release {tag}")


def released_image(version: str) -> str:
    """The version tag of the RISC-V Sandbox Image, pinned by the digest it resolves to."""
    tagged = f"{IMAGE_REPOSITORY}:{version}"
    image = resolve_labeled_image_remote(tagged, {_VERSION_LABEL: version})
    return f"{tagged}@{image.digest_reference.rsplit('@', 1)[1]}"


def repin_image(text: str, image: str) -> tuple[str, str]:
    """Return the old reference and *text* with only the Sandbox Image ``FROM`` repinned."""
    # A continued FROM could hide a second Sandbox Image reference from the line match.
    if _CONTINUED_FROM.search(text):
        raise ValueError(
            f"{DEMO_DOCKERFILE} continues a FROM onto another line; write each FROM on one line"
        )
    matches = list(_SANDBOX_FROM.finditer(text))
    if not matches:
        raise ValueError(f"no FROM in {DEMO_DOCKERFILE} names {IMAGE_REPOSITORY}")
    if len(matches) > 1:
        raise ValueError(
            f"{len(matches)} FROM lines in {DEMO_DOCKERFILE} name {IMAGE_REPOSITORY}; expected one"
        )
    old = matches[0]["image"]
    if _DEMO_IMAGE.fullmatch(old) is None:
        raise ValueError(f"image {old!r} is not a pin of {IMAGE_REPOSITORY}")
    if old == image:
        raise ValueError(f"the demo is already pinned to {image}")
    start, end = matches[0].span("image")
    return old, f"{text[:start]}{image}{text[end:]}"


def _clone_demo(directory: Path, branch: str) -> tuple[Path, str, str]:
    """Clone the demo; return the clone, its default branch and that branch's commit."""
    clone = directory / "demo"
    url = f"https://github.com/{DEMO_REPOSITORY}.git"
    # ``clone -c`` stores the setting, so the later ``git add`` keeps line endings too.
    _git(directory, "clone", "--quiet", "-c", "core.autocrlf=false", url, str(clone))
    head = _git(clone, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").strip()
    default = head.removeprefix("origin/")
    base = _git(clone, "rev-parse", "refs/remotes/origin/HEAD").strip()
    # A plain push would fast-forward a branch someone else created at an ancestor.
    if _git(clone, "for-each-ref", f"refs/remotes/origin/{branch}").strip():
        raise ValueError(f"branch {branch} already exists in the demo; delete it first")
    return clone, default, base


def _rewrite(clone: Path, image: str) -> tuple[str, bytes]:
    """Return the old image reference and the new Dockerfile bytes."""
    path = clone / DEMO_DOCKERFILE
    if path.resolve() != clone.resolve() / DEMO_DOCKERFILE:
        raise ValueError(f"{DEMO_DOCKERFILE} is a symbolic link")
    if not path.is_file():
        raise ValueError(f"the demo holds no {DEMO_DOCKERFILE}")
    old, new = repin_image(path.read_bytes().decode("utf-8"), image)
    return old, new.encode("utf-8")


def _commit(
    clone: Path, branch: str, base: str, content: bytes, title: str, identity: Identity
) -> str:
    """Commit *content* on a new branch and return the commit."""
    _git(clone, "switch", "--quiet", "-c", branch)
    (clone / DEMO_DOCKERFILE).write_bytes(content)
    _git(clone, "add", "--", DEMO_DOCKERFILE)
    # Environment variables, which outrank every configured or inherited identity.
    author = {
        "GIT_AUTHOR_NAME": identity.name,
        "GIT_AUTHOR_EMAIL": identity.email,
        "GIT_COMMITTER_NAME": identity.name,
        "GIT_COMMITTER_EMAIL": identity.email,
    }
    _git(clone, "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", title, env=author)
    changed = _git(clone, "diff", "--name-only", base, "HEAD").splitlines()
    committed = _git(clone, "cat-file", "blob", f"HEAD:{DEMO_DOCKERFILE}")
    if changed != [DEMO_DOCKERFILE] or committed.encode("utf-8") != content:
        raise ValueError(f"the commit holds more or other than the new {DEMO_DOCKERFILE}")
    return _git(clone, "rev-parse", "HEAD").strip()


def _demo_guard_environment(repo: Path) -> dict[str, str]:
    environment = {name: os.environ[name] for name in _DEMO_GUARD_ENV if name in os.environ}
    for key in ("BOOLEY_LEAK_GUARD_CONFIG_B64", "BOOLEY_LEAK_GUARD_CONFIG"):
        if key in environment and not environment[key].strip():
            del environment[key]
    if (
        "BOOLEY_LEAK_GUARD_CONFIG_B64" not in environment
        and "BOOLEY_LEAK_GUARD_CONFIG" not in environment
    ):
        try:
            config_bytes = confidential_content_guard.unseal_config_bytes(repo)
        except confidential_content_guard.GuardError as exc:
            raise ValueError(str(exc)) from exc
        environment["BOOLEY_LEAK_GUARD_CONFIG_B64"] = base64.b64encode(config_bytes).decode(
            "ascii"
        )
    return environment


def _scan_commit(repo: Path, change: _Change) -> None:
    """Scan the commit with the demo's own guard, as its CI scans a pull request."""
    guard = change.clone / DEMO_GUARD
    if not guard.is_file():
        raise ValueError(f"the demo holds no {DEMO_GUARD}")
    record = (
        f"refs/heads/{change.branch} {change.head} refs/heads/{change.default} {change.base}\n"
    )
    environment = _demo_guard_environment(repo)
    command = [sys.executable, str(guard), "--repo", str(change.clone), "pre-push"]
    _run(command, stdin=record, env=environment)


def _booley_guard(repo: Path, *args: str) -> str:
    return _run([sys.executable, str(_BOOLEY_GUARD), "--repo", str(repo), *args])


def _pr_files(directory: Path, version: str, change: _Change) -> tuple[Path, Path]:
    body = (
        f"Pin the Sandbox Image that the Fly demo image builds on (`{DEMO_DOCKERFILE}`) to the "
        f"release https://github.com/{BOOLEY_REPOSITORY}/releases/tag/v{version} by digest.\n\n"
        f"- Old image: `{change.old_image}`\n"
        f"- New image: `{change.new_image}`\n"
    )
    title_file, body_file = directory / "pr-title.txt", directory / "pr-body.md"
    title_file.write_bytes(f"{change.title}\n".encode())
    body_file.write_bytes(body.encode("utf-8"))
    return title_file, body_file


def _push(change: _Change) -> None:
    ref = f"refs/heads/{change.branch}"
    # A fresh clone has no credential: hand Git the token that ``gh`` holds.
    helper = ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
    _git(change.clone, *helper, "push", "--quiet", "origin", f"{ref}:{ref}")


def _open_pull_request(
    repo: Path, change: _Change, title_file: Path, body_file: Path
) -> tuple[str, int]:
    """Scan and publish the pull request through Booley's guard; return its URL and number."""
    output = _booley_guard(
        repo,
        "publish-pr",
        "create",
        "--repo",
        DEMO_REPOSITORY,
        "--base",
        change.default,
        "--head",
        change.branch,
        "--title-file",
        str(title_file),
        "--body-file",
        str(body_file),
    )
    for line in output.splitlines():
        if line.startswith("GitHub reference: "):
            url = line.removeprefix("GitHub reference: ").strip()
            match = _DEMO_PR_URL.fullmatch(url)
            if match is None:
                raise ValueError(f"unexpected pull request URL {url!r}")
            return url, int(match.group("number"))
    raise ValueError("gh reported no pull request URL")


def _prepare(repo: Path, directory: Path, version: str, image: str, identity: Identity) -> _Change:
    """Clone the demo, commit the new pin and scan the commit."""
    branch = f"repin/booley-{version}"
    title = f"chore: pin the Sandbox Image to Booley {version} by digest"
    with _step("clone the demo"):
        clone, default, base = _clone_demo(directory, branch)
    with _step("rewrite the image"):
        old_image, content = _rewrite(clone, image)
    with _step("commit"):
        head = _commit(clone, branch, base, content, title, identity)
    change = _Change(clone, default, base, head, branch, title, old_image, image)
    with _step("scan the commit"):
        _scan_commit(repo, change)
    return change


def repin_demo(repo: Path, version: str, identity: Identity, *, push: bool) -> list[str]:
    """Repin the demo to release *version* and return the ``key=value`` report lines.

    *repo* is the Booley repository whose vocabulary scans the pull request text.
    Without *push* nothing remote is written. The demo's default branch is never
    written.
    """
    with _step("check the version"):
        parse_stable_version(version)
    repo = repo.resolve()
    with _step("check the GitHub Release"):
        require_release(version)
    with _step("resolve the Sandbox Image"):
        image = released_image(version)
    with tempfile.TemporaryDirectory(prefix="repin-demo-") as temporary:
        directory = Path(temporary)
        change = _prepare(repo, directory, version, image, identity)
        with _step("scan the pull request text"):
            title_file, body_file = _pr_files(directory, version, change)
            _booley_guard(repo, "pr-text", "--file", str(title_file), "--file", str(body_file))
        report = [
            f"old_image={change.old_image}",
            f"new_image={change.new_image}",
            f"branch={change.branch}",
            f"commit={change.head}",
        ]
        if not push:
            return [*report, "push=skipped"]
        with _step("push the branch"):
            _push(change)
        try:
            with _step("open the pull request"):
                url, number = _open_pull_request(repo, change, title_file, body_file)
        except RepinError as exc:
            # The request may exist: gh can time out or lose the URL after creating it.
            raise RepinError(
                f"{exc}\nif no pull request was opened for {change.branch}, delete that "
                f"branch from {DEMO_REPOSITORY} before running again"
            ) from exc
    return [*report, f"pull_request={url}", f"pull_request_number={number}"]
