"""Cases from ``test_init_rerun.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from booley.harness import init_cmd
from tests.conftest import symlink_or_skip
from tests.harness.test_init_rerun import (
    _complete_snapshot,
    _git,
    _init_args,
    _no_sandbox_git_version,  # noqa: F401  autouse fixture
    _run_full_init,
    _set_project_mode,
    _stale_project,
    _write_booley_toml,
    repo,  # noqa: F401  (fixture)
)
from tests.harness.test_project_initialization import _initialize

HAND_EDIT = "# HAND EDIT — must survive re-init\n"


@pytest.mark.timeout(120)
def test_init_reports_global_ignored_booley_paths(repo, capsys):  # noqa: F811 -- shared fixture keeps its required name
    _write_booley_toml(repo)
    ignores = repo.parent / "global ignores"
    ignores.write_text("# local policy\n.booley/\n")
    subprocess.run(["git", "config", "core.excludesFile", str(ignores)], cwd=repo, check=True)
    assert _run_full_init(repo) == 0
    output = capsys.readouterr().out
    assert "trackability" in output and str(ignores) in output, (
        "init must warn with the excluding source"
    )
    assert ":2" in output and ".booley/booley.toml" in output
    assert "edit the reported" in output and "warn" in output.lower()
    assert ignores.read_text() == "# local policy\n.booley/\n"


def _crlf_project_data(booley_dir: Path) -> list[str]:
    """Tracked or untracked files in the Booley Directory whose working-tree copy has CRLF.

    ``git ls-files --eol`` reports ``w/crlf`` (or ``w/mixed``) for such files;
    ignored runtime state is out of scope.
    """
    listing = _git(booley_dir, "ls-files", "--eol", "--cached", "--others", "--exclude-standard")
    return [line for line in listing.splitlines() if "w/crlf" in line or "w/mixed" in line]


_IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@t")


def _crlf_checkout_project_data(booley_dir: Path, files: dict[str, bytes]) -> None:
    """Commit Booley configuration with LF line endings, then re-check it out as Git for Windows would.

    The Project repository tracks the files. Git for Windows defaults to
    ``core.autocrlf=true``: every tracked file lands with CRLF while
    ``git status`` stays clean.
    """
    booley_dir.mkdir()
    for name, data in files.items():
        (booley_dir / name).write_bytes(data)
    _git(booley_dir, "add", "-f", "--", *files)
    _git(booley_dir, *_IDENTITY, "commit", "-qm", "Booley Directory")
    _git(booley_dir, "config", "core.autocrlf", "true")
    for name in files:
        (booley_dir / name).unlink()
    _git(booley_dir, "checkout", "--", ".")
    assert _crlf_project_data(booley_dir)
    assert _git(booley_dir, "status", "--porcelain", "--untracked-files=no") == ""


def _check_only(root: Path) -> int:
    args = _init_args()
    args.check_only = True
    return init_cmd.run_init(args, root)


_GUIDANCE = b"# Guidance\n\nUse LF.\n"


_AGENT_TABLE = b'[agent]\ndefault = "claude"\nauth = "subscription"\n'


_CONFIG_WITHOUT_AGENT = b"# user config\n[flows.sim]\nenabled = true\n"


def test_agent_selection_write_does_not_block_line_ending_repair(
    repo: Path,  # noqa: F811 -- shared fixture keeps its required name
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Init's own [agent] write to Booley configuration with CRLF line endings must not look like user work."""
    booley_dir = repo / ".booley"
    _crlf_checkout_project_data(
        booley_dir, {"AGENTS.md": _GUIDANCE, "booley.toml": _CONFIG_WITHOUT_AGENT}
    )

    assert _run_full_init(repo) == 0
    assert "refusing to normalize" not in capsys.readouterr().out

    config = (booley_dir / "booley.toml").read_bytes()
    assert config.startswith(_CONFIG_WITHOUT_AGENT)
    assert config.endswith(_AGENT_TABLE)
    assert _crlf_project_data(booley_dir) == []
    assert _check_only(repo) == 0


@pytest.mark.skipif(sys.platform != "win32", reason="real Windows link and text-mode semantics")
class TestWindowsProjectDataLineEndings:
    """Real Project Initialization on the Windows filesystem (#609).

    Nothing that writes files is stubbed: init creates the Booley Directory, the
    guidance links, and runs the line-ending repair against real Git. Only
    host services (bootstrap, image, auth, Runtime) are stubbed by ``repo``.
    ``force_hardlink_fallback`` makes the guidance symlink attempt fail the way
    it does without Developer Mode (CI runners are admin, so symlinks would
    otherwise succeed) and exercises the hardlink fallback from #609.
    """

    @pytest.fixture(params=[True, False], ids=["hardlink-fallback", "native-links"])
    def force_hardlink_fallback(
        self,
        request: pytest.FixtureRequest,
        repo: Path,  # noqa: F811 -- shared fixture keeps its required name
        monkeypatch: pytest.MonkeyPatch,
    ) -> bool:
        if request.param:
            original_symlink_to = Path.symlink_to
            project_root = os.path.normcase(repo.resolve())

            def no_developer_mode(link: Path, *args: object, **kwargs: object) -> None:
                """Refuse only the root guidance symlinks, as Windows does sans Developer Mode."""
                is_guidance = link.name in ("AGENTS.md", "CLAUDE.md") and (
                    os.path.normcase(link.parent.resolve()) == project_root
                )
                if is_guidance:
                    raise OSError(1314, "A required privilege is not held by the client")
                return original_symlink_to(link, *args, **kwargs)

            monkeypatch.setattr(Path, "symlink_to", no_developer_mode)

        return request.param

    def _assert_safe_and_linked(self, repo: Path, *, hardlink: bool) -> None:  # noqa: F811 -- shared fixture keeps its required name
        booley_dir = repo / ".booley"
        canonical = booley_dir / "AGENTS.md"
        assert b"\r" not in canonical.read_bytes()
        assert _crlf_project_data(booley_dir) == []
        for name in ("AGENTS.md", "CLAUDE.md"):
            entry = repo / name
            assert entry.samefile(canonical), name
            if hardlink:
                assert not entry.is_symlink(), name
        if hardlink:
            assert canonical.stat().st_nlink == 3
        assert _check_only(repo) == 0

    @pytest.mark.timeout(240)
    def test_clean_windows_init_writes_lf_project_data_and_passes_check_only(
        self,
        repo: Path,  # noqa: F811 -- shared fixture keeps its required name
        force_hardlink_fallback: bool,
    ) -> None:
        booley_dir = repo / ".booley"
        booley_dir.mkdir()
        # booley-setup Step 3 authors the canonical guidance; init links it.
        (booley_dir / "AGENTS.md").write_bytes(_GUIDANCE)

        assert _run_full_init(repo) == 0
        self._assert_safe_and_linked(repo, hardlink=force_hardlink_fallback)

        # Committing the scaffolds keeps them LF in the index and worktree.
        _git(booley_dir, "add", "-A")
        _git(booley_dir, *_IDENTITY, "commit", "-qm", "setup")
        eol = _git(booley_dir, "ls-files", "--eol")
        assert "booley.toml" in eol
        assert "i/crlf" not in eol
        self._assert_safe_and_linked(repo, hardlink=force_hardlink_fallback)

    # Windows CI measured 73.8s; 3x rounded up to 30s requires 240s.
    @pytest.mark.timeout(240)
    def test_crlf_project_data_behind_guidance_links_is_repaired(
        self,
        repo: Path,  # noqa: F811 -- shared fixture keeps its required name
        force_hardlink_fallback: bool,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        booley_dir = repo / ".booley"
        # 1. A Windows checkout with Git for Windows' default autocrlf=true:
        #    every tracked file in the Booley Directory lands with CRLF, index clean.
        _crlf_checkout_project_data(
            booley_dir,
            {"AGENTS.md": _GUIDANCE, "booley.toml": _AGENT_TABLE, "notes.md": b"# Notes\n"},
        )

        # 2. An uncommitted user edit makes the line-ending repair refuse, so
        #    init reports setup incomplete (#611) -- yet the guidance step still
        #    links the root guidance to the CRLF canonical file.
        with (booley_dir / "notes.md").open("ab") as notes:
            notes.write(b"work in progress\r\n")
        assert _run_full_init(repo) == 2
        assert "refusing to normalize" in capsys.readouterr().out
        canonical = booley_dir / "AGENTS.md"
        assert b"\r\n" in canonical.read_bytes()
        assert (repo / "AGENTS.md").samefile(canonical)
        if force_hardlink_fallback:
            assert not (repo / "AGENTS.md").is_symlink()
            assert canonical.stat().st_nlink == 3
        assert _check_only(repo) != 0

        # 3. The user commits the edit and re-runs init, as init instructs. The
        #    Booley-created hardlinks no longer block the repair (#609).
        _git(booley_dir, "add", "notes.md")
        _git(booley_dir, *_IDENTITY, "commit", "-qm", "notes")
        capsys.readouterr()
        assert _run_full_init(repo) == 0
        output = capsys.readouterr().out
        if force_hardlink_fallback:
            assert "released guidance hardlink AGENTS.md" in output
        assert _git(booley_dir, "config", "--local", "core.autocrlf").strip() == "false"
        self._assert_safe_and_linked(repo, hardlink=force_hardlink_fallback)

    def test_agent_selection_write_on_crlf_project_data_passes_check_only(
        self,
        repo: Path,  # noqa: F811 -- shared fixture keeps its required name
        force_hardlink_fallback: bool,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A tracked booley.toml without [agent]: init edits it, then repairs."""
        booley_dir = repo / ".booley"
        _crlf_checkout_project_data(
            booley_dir, {"AGENTS.md": _GUIDANCE, "booley.toml": _CONFIG_WITHOUT_AGENT}
        )

        assert _run_full_init(repo) == 0
        assert "refusing to normalize" not in capsys.readouterr().out
        assert (booley_dir / "booley.toml").read_bytes().endswith(_AGENT_TABLE)
        self._assert_safe_and_linked(repo, hardlink=force_hardlink_fallback)


def _assert_backfill_report(output: str, missing: list[str]) -> None:
    assert "would add 3 config skeleton file(s)" in output
    assert (
        f"would add {len(missing)} missing ignore pattern(s) to .gitignore: {', '.join(missing)}"
        in output
    )
    assert "would add FUSESOC_IGNORE" in output


def _assert_applied_backfills(repo: Path, target: Path, missing: list[str]) -> None:  # noqa: F811 -- shared fixture keeps its required name
    from booley.runtime.project_gitignore import missing_gitignore_patterns

    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o700
    assert (target / "booley.toml").read_bytes() == init_cmd.BOOLEY_TOML_SKELETON.encode()
    assert (target / "tests.toml").read_bytes() == init_cmd.TESTS_TOML_SKELETON.encode()
    assert (target / "metrics.toml").read_bytes() == init_cmd.METRICS_TOML_SKELETON.encode()
    assert (target / "FUSESOC_IGNORE").read_bytes() == init_cmd.FUSESOC_IGNORE_BODY.encode()
    ignore = (target / ".gitignore").read_text(encoding="utf-8")
    assert ignore.startswith("# custom ignore\ntmp/\n")
    assert missing_gitignore_patterns(ignore) == []
    assert set(ignore.splitlines()) - set("# custom ignore\ntmp/\n".splitlines()) == set(
        missing
    ) | {"", "# Added by booley init — transient Booley state."}
    # Init creates no inner repository.
    assert not (target / ".git").exists()


def test_fresh_booley_dir_is_private_lf_and_valid(repo, monkeypatch, capsys):  # noqa: F811 -- shared fixture keeps its required name
    from tests.harness.test_measure_cli import _measure

    _initialize(repo)
    booley_dir = repo / ".booley"
    if os.name != "nt":
        assert stat.S_IMODE(booley_dir.stat().st_mode) == 0o700
    (booley_dir / ".gitignore").write_bytes(b"# user rules\n")  # Windows text mode: #609
    _initialize(repo)

    scaffolds = [path for path in booley_dir.iterdir() if path.is_file()]
    assert {".gitignore", "booley.toml", "FUSESOC_IGNORE"} <= {path.name for path in scaffolds}
    for path in scaffolds:
        assert b"\r\n" not in path.read_bytes(), path.name
    metrics = tomllib.loads((booley_dir / "metrics.toml").read_text(encoding="utf-8"))
    assert metrics == {
        "defaults": {"sim": {"tests_failed_max": 0}, "coverage": {"tests_failed_max": 0}}
    }
    capsys.readouterr()
    assert _measure(monkeypatch, repo, "--validate") == 0
    assert "declares no `[<target>.<flow>]` table" in capsys.readouterr().out

    with (booley_dir / "booley.toml").open("ab") as config:
        config.write(b'\n[features]\nenable = ["coverage-test-metrics-removal"]\n')
    (booley_dir / "metrics.toml").unlink()
    _initialize(repo)

    written = (booley_dir / "metrics.toml").read_bytes()
    assert tomllib.loads(written.decode()) == {"defaults": {"sim": {"tests_failed_max": 0}}}
    assert _measure(monkeypatch, repo, "--validate") == 0
    _initialize(repo)
    assert (booley_dir / "metrics.toml").read_bytes() == written

    # Init runs over a [features] table that dispatch refuses: no flag is on there.
    (booley_dir / "booley.toml").write_bytes(b'[features]\nenable = ["no-such-flag"]\n')
    (booley_dir / "metrics.toml").unlink()
    _initialize(repo)
    assert (booley_dir / "metrics.toml").read_bytes() == init_cmd.METRICS_TOML_SKELETON.encode()


@pytest.mark.parametrize("mode", [0o755, 0o700])
def test_booley_dir_check_reports_backfills_then_converges(repo, capsys, mode):  # noqa: F811 -- shared fixture keeps its required name
    from booley.runtime.project_gitignore import missing_gitignore_patterns

    posix = os.name != "nt"
    if mode == 0o755 and not posix:
        pytest.skip("POSIX permission repair")
    target = _stale_project(repo)
    if posix:
        _set_project_mode(target, mode)
    missing = missing_gitignore_patterns((target / ".gitignore").read_text())
    before = _complete_snapshot(repo)

    results = _initialize(repo, check_only=True)

    output = capsys.readouterr().out
    _assert_backfill_report(output, missing)
    records = [r for r in results if r.name == "booley_dir"]
    assert records and all(r.status == "warn" for r in records)
    assert ("would secure Booley Directory permissions" in output) is (mode == 0o755)
    assert any(r.detail == "permissions need 0700" for r in records) is (mode == 0o755)
    for skeleton in ("tests.toml", "metrics.toml"):
        assert any(skeleton in r.detail for r in records)
    assert _complete_snapshot(repo) == before
    _initialize(repo)
    _assert_applied_backfills(repo, target, missing)
    capsys.readouterr()
    again = _initialize(repo, check_only=True)
    assert "would" not in capsys.readouterr().out
    assert [(r.status, r.detail) for r in again if r.name == "booley_dir"] == [
        ("current", "already present")
    ]


@pytest.mark.timeout(120)
def test_booley_dir_check_full_init_reports_backfills_without_mutation(repo, capsys):  # noqa: F811 -- shared fixture keeps its required name
    from booley.runtime.project_gitignore import missing_gitignore_patterns

    posix = os.name != "nt"
    assert _run_full_init(repo) == 0
    target = repo / ".booley"
    (target / "tests.toml").unlink()
    (target / "FUSESOC_IGNORE").unlink()
    (target / ".gitignore").write_bytes(b"# custom ignore\ntmp/\n")
    if posix:
        _set_project_mode(target, 0o755)
    missing = missing_gitignore_patterns((target / ".gitignore").read_text())
    before = _complete_snapshot(repo)
    capsys.readouterr()
    assert _check_only(repo) == 1
    output = capsys.readouterr().out
    assert "would add 1 config skeleton file(s)" in output
    assert "would add FUSESOC_IGNORE" in output
    assert f"would add {len(missing)} missing ignore pattern(s)" in output
    assert ("would secure Booley Directory permissions" in output) is posix
    assert "tests.toml" in output.splitlines()[-1]  # the verdict line names the pending backfill
    assert _complete_snapshot(repo) == before
    assert _run_full_init(repo) == 0
    after = _complete_snapshot(repo)
    changed = {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
    assert changed == {
        *([Path(".booley")] if posix else []),
        Path(".booley/tests.toml"),
        Path(".booley/FUSESOC_IGNORE"),
        Path(".booley/.gitignore"),
    }
    assert (target / "tests.toml").read_bytes() == init_cmd.TESTS_TOML_SKELETON.encode()
    assert (target / "FUSESOC_IGNORE").read_bytes() == init_cmd.FUSESOC_IGNORE_BODY.encode()
    assert missing_gitignore_patterns((target / ".gitignore").read_text()) == []
    capsys.readouterr()
    before = _complete_snapshot(repo)
    assert _check_only(repo) == 0
    assert "would" not in capsys.readouterr().out
    assert _complete_snapshot(repo) == before


@pytest.mark.parametrize("name", [".gitignore", "FUSESOC_IGNORE"])
def test_symlinked_booley_dir_file_is_refused(repo, capsys, name):  # noqa: F811 -- shared fixture keeps its required name
    booley_dir = repo / ".booley"
    booley_dir.mkdir()
    outside = repo.parent / "outside"
    outside.write_bytes(b"# user rules\n")
    symlink_or_skip(booley_dir / name, outside)
    planted_target = (booley_dir / name).readlink()

    results = _initialize(repo)

    assert outside.read_bytes() == b"# user rules\n"
    assert (booley_dir / name).readlink() == planted_target
    assert ("booley_dir", "warn") in [(r.name, r.status) for r in results]
    assert "refusing symlinked" in capsys.readouterr().out


class TestFullInitRerun:
    # Windows CI measured 40.6s; 3x rounded up to 30s requires 150s.
    @pytest.mark.timeout(150)
    def test_second_run_preserves_user_edits_and_regenerates_managed_files(self, repo: Path):  # noqa: F811 -- shared fixture keeps its required name
        rc1 = _run_full_init(repo)
        assert rc1 in (0, 2)  # 2: docker/vscode absent -> dependency-detection step errs

        pdir = repo / ".booley"

        # --- user-owned scaffolding: init must never touch these again -----
        # NB: no adapters/ here — init scaffolds no adapter stubs (ADR 0039
        # dropped the project-native path; every Booley Flow uses built-in orchestration).
        user_owned = [
            pdir / "booley.toml",
            pdir / "tests.toml",
            pdir / "metrics.toml",
            pdir / "FUSESOC_IGNORE",
        ]
        for f in user_owned:
            assert f.is_file(), f"expected scaffolded file missing after init: {f}"
            f.write_text(f.read_text(encoding="utf-8") + HAND_EDIT, encoding="utf-8")

        gitignore = pdir / ".gitignore"
        gitignore.write_text(
            gitignore.read_text(encoding="utf-8") + "my_custom_dir/\n", encoding="utf-8"
        )

        rc2 = _run_full_init(repo)
        assert rc2 in (0, 2)

        for f in user_owned:
            assert f.read_text(encoding="utf-8").endswith(HAND_EDIT), (
                f"re-running init clobbered user-owned file {f}"
            )
        assert "my_custom_dir/" in gitignore.read_text(encoding="utf-8"), (
            "re-running init dropped a user line from .booley/.gitignore"
        )
        assert not (repo / ".devcontainer").exists()
