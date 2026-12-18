"""Cases from ``test_booley_dir_parts.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations


def test_walk_yields_topmost_uniform_entries(tmp_path):
    from booley.core.booley_dir_parts import BooleyDirClass, iter_booley_dir

    def touch(relative: str) -> None:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")

    for relative in (
        "cores/ip/deep/file.core",  # One entry: the whole subtree is versioned.
        "runtime/jobs/j1/state.json",  # runtime/ is a container.
        "runtime/unknown.json",
        "runtime/doctor/core-resolve/x",
        "runtime/doctor/stale.lock",
        "eval_tmp/x",  # Unclassified, no rows below: one entry, not walked.
    ):
        touch(relative)
    (tmp_path / "linked").symlink_to(tmp_path / "cores", target_is_directory=True)

    walked = dict(iter_booley_dir(tmp_path))

    assert walked == {
        "cores": BooleyDirClass.VERSIONED,
        "eval_tmp": None,
        "linked": None,  # A symlink is a leaf, never followed.
        "runtime/doctor/core-resolve": BooleyDirClass.SOURCE_TIED,
        "runtime/doctor/stale.lock": BooleyDirClass.COMMON,
        "runtime/jobs": BooleyDirClass.COMMON,
        "runtime/unknown.json": None,
    }
    assert list(walked) == sorted(walked)


def test_walk_treats_simulated_windows_junction_as_leaf(tmp_path, monkeypatch) -> None:
    from tests.reparse_point_support import mark_reparse_points

    from booley.core.booley_dir_parts import iter_booley_dir

    nested = tmp_path / "runtime" / "doctor" / "core-resolve" / "x"
    nested.parent.mkdir(parents=True)
    nested.write_text("x\n", encoding="utf-8")
    mark_reparse_points(monkeypatch, [tmp_path / "runtime"])

    assert dict(iter_booley_dir(tmp_path)) == {"runtime": None}
