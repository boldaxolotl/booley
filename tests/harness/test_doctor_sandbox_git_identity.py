"""In-Sandbox Doctor warns when Git would not commit as ``[agent.git]`` (#2122).

Real ``git`` runs with ``GIT_CONFIG_SYSTEM`` / ``GIT_CONFIG_GLOBAL`` pointed at temp files
(standing in for a Sandbox's system and global gitconfig), and the Sandbox's
``GIT_CONFIG_COUNT`` override is set (or not) in the environment.
"""

from __future__ import annotations

import re
import shutil
import tomllib
from pathlib import Path

import pytest

from booley.audit.diagnostic_results import DiagnosticFinding, Severity
from booley.harness import sandbox_git_identity
from tests.harness.doctor_host_support import serve_healthy_doctor_host
from tests.harness.doctor_run_support import findings, run_doctor, write_project
from tests.subprocess_budget import run_bounded_child

OVERRIDE_ID = "sandbox.git-identity-override"
GITCONFIG_ID = "sandbox.gitconfig-identity"
CREDENTIAL_ID = "sandbox.git-credential-helper"
AGENT_NAME = "Agent Bot"
AGENT_EMAIL = "agent@example.com"


class _SandboxGit:
    """A temp checkout plus fake system/global gitconfig for one test."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.checkout = root / "checkout"
        self.checkout.mkdir()
        run_bounded_child(["git", "init", "-q", str(self.checkout)], check=True)
        self.booley_dir = write_project(self.checkout)
        agent_git = f'\n[agent.git]\nname = "{AGENT_NAME}"\nemail = "{AGENT_EMAIL}"\n'
        with (self.booley_dir / "config" / "booley.toml").open("ab") as stream:
            stream.write(agent_git.encode())
        self.config_files = {scope: root / f"{scope}.gitconfig" for scope in ("system", "global")}
        for scope, path in self.config_files.items():
            path.write_bytes(b"")
            monkeypatch.setenv(f"GIT_CONFIG_{scope.upper()}", str(path))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(root / "xdg"))
        monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)

    def write_identity(self, scope: str, name: str, email: str) -> None:
        """Make the *scope* ("system" or "global") gitconfig carry a user identity."""
        self.config_files[scope].write_text(f"[user]\n\tname = {name}\n\temail = {email}\n")

    def add_credential_helper(self, scope: str, helper: str, url: str | None = None) -> None:
        """Append a ``credential[.<url>].helper`` line through Git, so Git does the quoting."""
        key = f"credential.{url}.helper" if url else "credential.helper"
        file = str(self.config_files[scope])
        run_bounded_child(["git", "config", "--file", file, "--add", key, helper], check=True)

    def set_override(self, *pairs: tuple[str, str]) -> None:
        """Set the ``GIT_CONFIG_COUNT`` override to the given key/value pairs."""
        self.monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(pairs)))
        for index, (key, value) in enumerate(pairs):
            self.monkeypatch.setenv(f"GIT_CONFIG_KEY_{index}", key)
            self.monkeypatch.setenv(f"GIT_CONFIG_VALUE_{index}", value)

    def clear_override(self) -> None:
        """Remove the ``GIT_CONFIG_COUNT`` override, as a hand-written spec may."""
        self.monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)

    def set_full_override(self) -> None:
        """Set the override exactly as Booley issues it for ``[agent.git]``."""
        self.set_override(("user.name", AGENT_NAME), ("user.email", AGENT_EMAIL))


@pytest.fixture
def sandbox_git(tmp_path, monkeypatch) -> _SandboxGit:
    """Isolate every ambient Git and Booley variable from the host running the suite."""
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    ambient = ("GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_DIR", "CLAUDECODE")
    ambient += ("GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CEILING_DIRECTORIES")
    for index in range(8):
        ambient += (f"GIT_CONFIG_KEY_{index}", f"GIT_CONFIG_VALUE_{index}")
    for name in ambient:
        monkeypatch.delenv(name, raising=False)
    return _SandboxGit(tmp_path, monkeypatch)


def _inspect(sandbox: _SandboxGit) -> dict[str, list[DiagnosticFinding]]:
    """What the operation reports for the checkout, by check ID.

    The report lists the override row, the gitconfig row, then one row per helper.
    """
    request = sandbox_git_identity.SandboxGitIdentityRequest(sandbox.booley_dir, sandbox.checkout)
    report = sandbox_git_identity.inspect_sandbox_git_identity(request)
    override, gitconfig, *helpers = report.findings
    return {OVERRIDE_ID: [override], GITCONFIG_ID: [gitconfig], CREDENTIAL_ID: helpers}


def _warned(checks: dict[str, list[DiagnosticFinding]], check_id: str) -> DiagnosticFinding:
    """The row for *check_id*, which must be a warning of that ID."""
    (check,) = checks[check_id]
    assert check.severity is Severity.WARN, f"expected a {check_id} warning, got {check.message!r}"
    assert (check.check_id, check.subject) == (check_id, None)
    return check


def _passed(checks: dict[str, list[DiagnosticFinding]], check_id: str) -> str:
    (check,) = checks[check_id]
    assert check.severity is Severity.PASS, check.message
    return check.message


def _subjects(checks: dict[str, list[DiagnosticFinding]]) -> list[str | None]:
    return [c.subject for c in checks[CREDENTIAL_ID] if c.severity is Severity.WARN]


_VISITOR = ("Visitor", "v@example.com")
_RECREATE = (
    "recreate the Sandbox so it picks up the current [agent.git] "
    "(run `booley session refresh` on the host; with your own image, follow the steps in "
    "https://booley.dev/docs/sandbox/#applying-sandbox-changes)"
)
_NO_EDITOR = re.compile(r"VS\s?Code|Dev\s+Containers?|Codespaces?|dev\.containers|editor")


_NAME_ONLY = ({"system": ("Visitor", "visitor@example.com")}, [("user.name", AGENT_NAME)])
_OTHER_NAME = ({}, [("user.name", "Someone Else"), ("user.email", AGENT_EMAIL)])


@pytest.mark.parametrize(
    ("identities", "pairs", "toml", "has", "lacks"),
    [
        ({"global": _VISITOR}, [], b"", "git uses 'Visitor' from global config", ""),
        ({}, "bogus", b"", "bogus count in GIT_CONFIG_COUNT", ""),
        (*_NAME_ONLY, b"", "git uses 'visitor@example.com' from", "user.name is not set"),
        (*_OTHER_NAME, b"", f"'Someone Else', [agent.git] expects '{AGENT_NAME}'", ""),
        ({}, [], b"", "git has no value", ""),
        ({}, [], b"[agent.git]\nname = 3\n", "[agent.git] is invalid: ", ""),
    ],
    ids=["missing", "malformed", "name-only", "different", "nothing", "invalid-agent-git"],
)
def test_override_warning_names_the_problem(sandbox_git, identities, pairs, toml, has, lacks):
    for scope, identity in identities.items():
        sandbox_git.write_identity(scope, *identity)
    if pairs == "bogus":
        sandbox_git.monkeypatch.setenv("GIT_CONFIG_COUNT", pairs)
    elif pairs:
        sandbox_git.set_override(*pairs)
    if toml:
        (sandbox_git.booley_dir / "config" / "booley.toml").write_bytes(toml)

    check = _warned(_inspect(sandbox_git), OVERRIDE_ID)

    assert has in check.message
    assert not lacks or lacks not in check.message
    if not toml:
        assert _RECREATE in check.fix
        assert _NO_EDITOR.search(check.fix) is None
        assert "refresh and recreate" not in check.fix


_DEV = ("Dev", "dev@localhost")


@pytest.mark.parametrize(
    ("system", "global_", "foreign"),
    [(_VISITOR, None, True), (None, _VISITOR, True), (_DEV, None, False), (_DEV, _VISITOR, True)],
    ids=["system", "global", "image-default", "foreign-beside-default"],
)
def test_gitconfig_identity_is_foreign_unless_it_is_the_image_default(
    sandbox_git, system, global_, foreign
):
    # The Sandbox Image writes the default pair into /etc/gitconfig (Dockerfile.base).
    for scope, identity in (("system", system), ("global", global_)):
        if identity:
            sandbox_git.write_identity(scope, *identity)
    sandbox_git.set_full_override()

    checks = _inspect(sandbox_git)

    # The override is complete, so the two checks are independent.
    assert _passed(checks, OVERRIDE_ID).startswith("Git identity override matches")
    if foreign:
        message = _warned(checks, GITCONFIG_ID).message
        assert "Visitor" in message
        assert "'Dev'" not in message
    else:
        assert "set no identity other than Dev <dev@localhost>" in _passed(checks, GITCONFIG_ID)


_GH = "!f() {\n /usr/bin/gh auth git-credential; }; f"
_QUOTED = '!f() { echo "a\\b"; }; f'
_STORE_FIX = (
    "remove this credential helper line from the gitconfig named above (if your image "
    "sets it, remove it there and follow the steps in "
    "https://booley.dev/docs/sandbox/#applying-sandbox-changes); or, to accept this "
    "helper, add a [[waiver]] to doctor-waivers.toml (version = 1) with check = "
    '"sandbox.git-credential-helper", subject = "credential.helper=store", '
    'reason = "<why>", and permanent = true or expires = <YYYY-MM-DD>'
)


def test_each_credential_helper_warns_with_its_own_subject_and_file(sandbox_git):
    sandbox_git.add_credential_helper("system", "store")
    for helper in ("store", _GH):
        sandbox_git.add_credential_helper("global", helper, "https://github.com")
    sandbox_git.add_credential_helper("global", _QUOTED)
    sandbox_git.set_full_override()

    checks = _inspect(sandbox_git)[CREDENTIAL_ID]

    assert _subjects({CREDENTIAL_ID: checks}) == [
        "credential.helper=store",
        "credential.https://github.com.helper=store",
        "credential.https://github.com.helper=!f() { /usr/bin/gh auth git-credential; }; f",
        f"credential.helper={_QUOTED}",
    ]
    literals = [  # each subject as the TOML string the user copies
        '"credential.helper=store"',
        '"credential.https://github.com.helper=store"',
        '"credential.https://github.com.helper=!f() { /usr/bin/gh auth git-credential; }; f"',
        r'"credential.helper=!f() { echo \"a\\b\"; }; f"',
    ]
    system, global_ = (sandbox_git.config_files[s].as_posix() for s in ("system", "global"))
    files = (system, global_, global_, global_)
    for check, file, literal in zip(checks, files, literals, strict=True):
        assert check.severity is Severity.WARN
        assert check.check_id == CREDENTIAL_ID
        # Git echoes the path as given for some scopes and slash-normalized for others.
        message = check.message.replace("\\", "/")
        assert file in message
        assert (system if file == global_ else global_) not in message
        assert _NO_EDITOR.search(message + check.fix) is None
        assert "remove this credential helper line" in check.fix
        assert f'check = "{CREDENTIAL_ID}", subject = {literal},' in check.fix
        assert tomllib.loads(f"subject = {literal}")["subject"] == check.subject
    assert checks[0].fix == _STORE_FIX


@pytest.mark.parametrize(
    "config",
    [b"[credential]\n\thelper =\n", b"[credential]\n\thelper\n"],
    ids=["reset", "no-value"],
)
def test_credential_helper_without_a_value_does_not_warn(sandbox_git, config):
    sandbox_git.config_files["global"].write_bytes(config)
    sandbox_git.set_full_override()

    assert _passed(_inspect(sandbox_git), CREDENTIAL_ID) == (
        "system and global gitconfig set no Git credential helper"
    )


def test_empty_global_helper_resets_system_helpers_only(sandbox_git):
    for scope, helper in (("system", "store"), ("global", ""), ("global", "cache")):
        sandbox_git.add_credential_helper(scope, helper)
    sandbox_git.set_full_override()

    assert _subjects(_inspect(sandbox_git)) == ["credential.helper=cache"]


def test_credential_helper_is_listed_not_run(sandbox_git, tmp_path):
    marker = tmp_path / "helper-ran"
    script = tmp_path / "helper.sh"
    script.write_bytes(f"touch {marker.as_posix()}\necho password=SECRET1\n".encode())
    global_file = sandbox_git.config_files["global"]
    add = sandbox_git.add_credential_helper
    add("global", f"!sh {script.as_posix()}")
    add("global", "store", "https://user:SECRET2@example.com")
    add("global", "!f() { echo username=SECRET3; }; f")
    add("global", "!f() { echo 'password=SECRET4 SECRET5'; }; f")
    add("global", "store", "https://user:SEC@RET6@example.com")
    quoted = ('password="my secret pw"', "username='my secret pw'", r'password="my \"secret\" pw"')
    mid_word = ('password=my"secret pw"', "'password=my'", 'https://x?password="my@secret pw"')
    both_sides = ("""'password="my secret" pw'""", """\"password=''my secret' pw\"""")
    for arg in quoted + mid_word + both_sides:
        add("global", f"!f() {{ echo {arg}; }}; f")
    add("global", '!f() { echo username="my secret pw')
    before = global_file.read_bytes()
    sandbox_git.set_full_override()

    checks = _inspect(sandbox_git)

    subjects = _subjects(checks)
    # Git lists the file's order: it groups the plain ``[credential]`` helpers first.
    assert subjects == [
        f"credential.helper=!sh {script.as_posix()}",
        "credential.helper=!f() { echo username=*** }; f",
        "credential.helper=!f() { echo 'password=*** }; f",
        "credential.helper=!f() { echo password=*** }; f",
        "credential.helper=!f() { echo username=*** }; f",
        "credential.helper=!f() { echo password=*** }; f",
        "credential.helper=!f() { echo password=*** }; f",
        "credential.helper=!f() { echo 'password=*** }; f",
        "credential.helper=!f() { echo https://x?password=*** }; f",
        "credential.helper=!f() { echo 'password=***",
        'credential.helper=!f() { echo "password=***',
        "credential.helper=!f() { echo username=***",
        "credential.https://***@example.com.helper=store",
        "credential.https://***@example.com.helper=store",
    ]
    for check, subject in zip(checks[CREDENTIAL_ID], subjects, strict=True):
        key, value = str(subject).split("=", 1)
        assert f"{key}='{value}'" in check.message
    assert not marker.exists()
    everything = "".join(
        c.message + c.fix for results in checks.values() for c in results
    ) + "".join(map(str, subjects))
    for secret in ("SECRET1", "SECRET2", "SECRET3", "SECRET4", "SECRET5", "RET6", "secret"):
        assert secret not in everything
    assert global_file.read_bytes() == before


def test_unrunnable_git_warns_for_every_check(sandbox_git, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "no-git"))

    checks = _inspect(sandbox_git)

    for check_id in (OVERRIDE_ID, GITCONFIG_ID, CREDENTIAL_ID):
        assert "could not be inspected" in _warned(checks, check_id).message


@pytest.mark.parametrize("waived", [None, OVERRIDE_ID, GITCONFIG_ID, CREDENTIAL_ID])
def test_doctor_reports_each_git_check_and_honours_its_waiver(
    sandbox_git, monkeypatch, capsys, waived
):
    """Doctor presents the three checks, and a waiver of one (#2122) leaves the others WARN."""
    serve_healthy_doctor_host(monkeypatch, sandbox_git.checkout)
    monkeypatch.setenv("BOOLEY_EGRESS", "unproxied")
    if waived is None:
        sandbox_git.set_full_override()
    else:
        sandbox_git.clear_override()
        sandbox_git.write_identity("global", *_VISITOR)
        sandbox_git.add_credential_helper("global", "store")
        waiver = (
            f'version = 1\n[[waiver]]\ncheck = "{waived}"\nreason = "#2122"\npermanent = true\n'
        )
        (sandbox_git.booley_dir / "config" / "doctor-waivers.toml").write_bytes(waiver.encode())

    result = run_doctor(sandbox_git.checkout)

    out = capsys.readouterr().out
    severities = {
        c: [f.severity for f in findings(result, c)]
        for c in (OVERRIDE_ID, GITCONFIG_ID, CREDENTIAL_ID)
    }
    if waived is None:
        assert not any(severities.values())
        passes = ("override matches [agent.git]", "other than Dev <dev@localhost>")
        assert all(text in out for text in (*passes, "no Git credential helper"))
        return
    assert severities == {
        c: [Severity.WAIVED if c == waived else Severity.WARN] for c in severities
    }
    assert all(c in out for c in severities if c != waived)
    assert [f.subject for f in findings(result, CREDENTIAL_ID)] == ["credential.helper=store"]


_MASKED = "credential.helper=!f() { echo password=*** }; f"


@pytest.mark.parametrize(
    "subject", ["credential.helper=store", None], ids=["one-helper", "every-helper"]
)
def test_doctor_helper_waiver_reaches_only_its_subject(sandbox_git, monkeypatch, subject):
    serve_healthy_doctor_host(monkeypatch, sandbox_git.checkout)
    monkeypatch.setenv("BOOLEY_EGRESS", "unproxied")
    sandbox_git.set_full_override()
    sandbox_git.add_credential_helper("system", "store")
    # Two helpers that redact identically must stay two warnings.
    for secret in ("alpha", '"beta gamma"'):
        sandbox_git.add_credential_helper("global", f"!f() {{ echo password={secret}; }}; f")
    target = f'subject = "{subject}"\n' if subject else ""
    waiver = f'version = 1\n[[waiver]]\ncheck = "{CREDENTIAL_ID}"\n{target}'
    waiver += 'reason = "#5346"\npermanent = true\n'
    (sandbox_git.booley_dir / "config" / "doctor-waivers.toml").write_bytes(waiver.encode())
    other = Severity.WARN if subject else Severity.WAIVED

    found = findings(run_doctor(sandbox_git.checkout), CREDENTIAL_ID)

    assert [(f.subject, f.severity) for f in found] == [
        ("credential.helper=store", Severity.WAIVED),
        (_MASKED, other),
        (_MASKED, other),
    ]

    # Git cannot list a broken gitconfig; only a subject-less waiver covers that.
    sandbox_git.config_files["global"].write_bytes(b"[credential\n")
    found = findings(run_doctor(sandbox_git.checkout), CREDENTIAL_ID)

    assert [(f.subject, f.severity) for f in found] == [(None, other)]


@pytest.mark.parametrize("missing", ["project", "checkout"])
def test_git_identity_checks_skip_without_a_project(sandbox_git, missing):
    """A Project or checkout that did not load leaves one SKIP row and runs no Git."""
    request = sandbox_git_identity.SandboxGitIdentityRequest(
        None if missing == "project" else sandbox_git.booley_dir,
        None if missing == "checkout" else sandbox_git.checkout,
    )

    report = sandbox_git_identity.inspect_sandbox_git_identity(request)

    assert [(f.severity, f.message) for f in report.findings] == [
        (Severity.SKIP, "Sandbox Git identity checks skipped - project config invalid")
    ]
