"""Shared fixtures and builders for stored Measurement Run baseline-reuse tests."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from booley.core.booley_dir import main_booley_dir_of
from booley.measurement.run_key import resolve_measurement_key
from booley.measurement.toolchain import collect_toolchain_fingerprint
from tests.conftest import symlink_or_skip
from tests.subprocess_budget import run_bounded_child

_GUARD_ENV_EXACT = (
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONSTARTUP",
    "PYTHONUSERBASE",
    "PYTHONPLATLIBDIR",
    "PYTHONWARNINGS",
    "PYTHONOPT",
    "BASH_ENV",
    "ENV",
    "CDPATH",
    "SHELLOPTS",
    "BASHOPTS",
    "GLOBIGNORE",
    "POSIXLY_CORRECT",
    "IFS",
    "FPATH",
    "ZDOTDIR",
    "SHINIT",
    "FUSESOC_CORES",
    "MAKEFLAGS",
    "MAKEFILES",
    "GNUMAKEFLAGS",
    "MFLAGS",
    "MAKELEVEL",
    "MAKEOVERRIDES",
    "GLIBC_TUNABLES",
    "GCONV_PATH",
    "LOCPATH",
    "MALLOC_CHECK_",
    "MALLOC_PERTURB_",
    "ENABLE_GPU",
    "ENABLE_EXTRA_DPL",
    "REPORTS_DIR",
    "BUILD_WORKSPACE_DIRECTORY",
    "MYVIVADO",
    "XILINX",
    "QT_PLUGIN_PATH",
    "QT_QPA_PLATFORM_PLUGIN_PATH",
)

_GUARD_ENV_PREFIXES = (
    "BASH_FUNC_",
    "LD_",
    "DYLD_",
    "MALLOC_",
    "FUSESOC_",
    "EDALIZE_",
    "TCL",
    "TK_",
    "OPENROAD",
    "OR_",
    "RSZ_",
    "GPL_",
    "KOKKOS_",
    "OMP_",
    "YOSYS_",
    "SV2V_",
    "SLANG_",
    "XILINX_",
    "XIL_",
    "VIVADO_",
    "RDI_",
    "_RDI_",
    "HDI_",
)

SHARED_FALLBACK_CASES: tuple[str, ...] = (
    "errored_latest",
    "missing_payload",
    "no_cache",
    "toolchain_mismatch",
    "missing_store",
    "corrupt_json",
    "deep_recursion_json",
    "nested_600_snapshot",
    "malformed_key_newer",
    "overflow_elapsed",
    "malformed_verdict_list",
    "malformed_verdict_unknown",
    "live_snapshot_addition",
    "committed_hook",
    "symlinked_hook_dir",
    "core_generators",
    "core_provider",
    "core_external_file",
    "core_files_append_external",
    "core_filters_append",
    "core_escaping_relpath",
    "hdl_external_include",
    "hdl_nested_inc_external",
    "hdl_symlink_payload_include",
    "hdl_readmemh_external",
    "hdl_macro_readmemh",
    "core_vlogdefine_default",
    "target_param_override",
    "target_param_append_override",
    "snapshot_unsafe_vlogdefine",
    "snapshot_unsafe_file_param",
    "duplicate_table_key",
    "malformed_core_non_string_key",
    "xdg_fusesoc_conf",
    "committed_malformed_fusesoc_conf",
    "committed_library_fusesoc_conf",
    "bash_env",
)


def git_run(repo: Path, *args: str) -> str:
    """Run git in *repo* with deterministic identity and LF settings."""
    argv = [
        "git",
        "-c",
        "core.autocrlf=false",
        "-c",
        "user.name=Booley",
        "-c",
        "user.email=booley@example.invalid",
        "-c",
        "commit.gpgsign=false",
        *args,
    ]
    return run_bounded_child(argv, cwd=repo, check=True).stdout.strip()


def commit_all(repo: Path, message: str = "update") -> str:
    """Stage all changes in *repo*, commit, and return the full HEAD SHA."""
    git_run(repo, "add", "-A")
    git_run(repo, "commit", "-q", "-m", message)
    return git_run(repo, "rev-parse", "HEAD")


def write_temp_pdk(root: Path) -> dict[str, Path]:
    """Create deterministic Nangate45 PDK files under *root* and return their paths."""
    lib = root / "cell" / "lib" / "NangateOpenCellLibrary_typical_ccs.lib"
    nangate = root / "nangate45"
    tech_lef = nangate / "Nangate45_tech.lef"
    stdcell_lef = nangate / "Nangate45_stdcell.lef"
    layer_rc = nangate / "Nangate45.rc"
    lib.parent.mkdir(parents=True, exist_ok=True)
    nangate.mkdir(parents=True, exist_ok=True)
    lib.write_bytes(b"library(NangateOpenCellLibrary) { /* test */ }\n")
    tech_lef.write_bytes(b"VERSION 5.7 ;\nEND LIBRARY\n")
    stdcell_lef.write_bytes(b"MACRO INV_X1\nEND INV_X1\nEND LIBRARY\n")
    layer_rc.write_bytes(b"set_layer_rc -layer metal1 -resistance 0.1 -capacitance 0.1\n")
    return {
        "root": root,
        "liberty": lib,
        "tech_lef": tech_lef,
        "stdcell_lef": stdcell_lef,
        "layer_rc": layer_rc,
    }


def pdk_technology_snapshot(pdk: Mapping[str, Path], *, physical: bool = True) -> dict[str, Any]:
    """Build the ``snapshot['technology']`` dict matching *pdk*."""
    tech: dict[str, Any] = {
        "liberty": pdk["liberty"].as_posix(),
        "liberty_sha256": hashlib.sha256(pdk["liberty"].read_bytes()).hexdigest(),
        "physical_pdk": "nangate45" if physical else None,
    }
    if physical:
        tech["physical_fanout_policy"] = "openroad-defaults-v2"
        tech["tech_lef_sha256"] = hashlib.sha256(pdk["tech_lef"].read_bytes()).hexdigest()
        tech["stdcell_lef_sha256"] = hashlib.sha256(pdk["stdcell_lef"].read_bytes()).hexdigest()
        tech["layer_rc_sha256"] = hashlib.sha256(pdk["layer_rc"].read_bytes()).hexdigest()
    return tech


def clean_reuse_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, with_pdk: bool = False
) -> dict[str, Path]:
    """Scrub unscrubbed env vars and isolate HOME/XDG_CONFIG_HOME for reuse eligibility."""
    for name in list(os.environ):
        if name in _GUARD_ENV_EXACT or name.startswith(_GUARD_ENV_PREFIXES):
            monkeypatch.delenv(name, raising=False)
    home = tmp_path / "_clean_home"
    xdg = tmp_path / "_clean_xdg"
    home.mkdir(parents=True, exist_ok=True)
    xdg.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("HOMEDRIVE", raising=False)
    monkeypatch.delenv("HOMEPATH", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    if with_pdk:
        pdk = write_temp_pdk(tmp_path / "_pdk")
        monkeypatch.setenv("PRJ_LIB_DIR", str(pdk["root"]))
        return {"home": home, "xdg": xdg, **pdk}
    monkeypatch.delenv("PRJ_LIB_DIR", raising=False)
    return {"home": home, "xdg": xdg}


def track_baseline_worktrees(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every ``tempfile.mkdtemp(prefix='booley-baseline-...')`` call."""
    created: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def wrapped(*args: Any, **kwargs: Any) -> str:
        prefix = (
            kwargs.get("prefix") if "prefix" in kwargs else (args[1] if len(args) > 1 else None)
        )
        if isinstance(prefix, str) and prefix.startswith("booley-baseline-"):
            created.append(prefix)
        return real_mkdtemp(*args, **kwargs)

    monkeypatch.setattr(tempfile, "mkdtemp", wrapped)
    return created


def utc_stamp(minute: int) -> str:
    """Return a deterministic RFC 3339 microsecond timestamp for ordering runs."""
    return datetime(2026, 12, 1, 10, minute, 0, tzinfo=UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def write_stored_measurement(
    project: Path,
    *,
    run_id: str,
    flow: str,
    identity: str,
    payload: Mapping[str, Any] | None,
    verdict: Any = "met",
    status: str = "completed",
    toolchain: Mapping[str, Any] | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
    booley_commit: str | None = None,
    key_override: Mapping[str, Any] | None = None,
    tables_override: list[dict[str, Any]] | None = None,
) -> Path:
    """Write a schema-1 Measurement Run JSON file into *project*'s Main Booley Directory."""
    full_sha = git_run(project, "rev-parse", "HEAD")
    keyed = resolve_measurement_key(project, full_sha, booley_commit=booley_commit)
    if toolchain is None:
        tc = collect_toolchain_fingerprint()
        toolchain_doc: dict[str, Any] = {
            "image": tc.image,
            "booley": tc.booley,
            "booley_kind": tc.booley_kind,
            "booley_note": tc.booley_note,
            "tools": dict(tc.tools),
        }
    else:
        toolchain_doc = dict(toolchain)
    if tables_override is not None:
        tables = tables_override
    else:
        table: dict[str, Any] = {
            "identity": identity,
            "flow": flow,
            "wall_time_s": 1.0,
            "values": {"plain": {}, "per_clock": {}, "clocks": []},
            "results": [
                {
                    "key": "area_kge" if flow == "synth" else "lut_count",
                    "bound": 100.0 if verdict in ("met", "unmet") else None,
                    "value": 50.0 if verdict != "error" else None,
                    "verdict": verdict,
                    "detail": None if verdict != "error" else "failed",
                }
            ],
        }
        if payload is not None:
            table["implementation_baseline"] = copy.deepcopy(dict(payload))
        tables = [table]
    key_doc = (
        dict(key_override)
        if key_override is not None
        else {"project_tree": keyed.key.project_tree, "booley_tree": keyed.key.booley_tree}
    )
    doc: dict[str, Any] = {
        "schema": 1,
        "run_id": run_id,
        "key": key_doc,
        "booley_commit": keyed.booley_commit,
        "commit": {"sha": keyed.commit, "message": keyed.message, "parents": list(keyed.parents)},
        "status": status,
        "started_at": started_at or utc_stamp(0),
        "finished_at": finished_at or utc_stamp(1),
        "wall_time_s": 1.0,
        "rules": {"tables": []},
        "toolchain": toolchain_doc,
        "protected_paths": [],
        "tables": tables,
        "targets": [identity],
        "reports": {"kept": [], "dropped": []},
    }
    store_dir = main_booley_dir_of(project) / "measurements" / keyed.key.project_tree
    store_dir.mkdir(parents=True, exist_ok=True)
    path = store_dir / f"{run_id}.json"
    path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return path


@dataclass(frozen=True)
class _FallbackCtx:
    project: Path
    tmp_path: Path
    env: Mapping[str, Path]
    monkeypatch: pytest.MonkeyPatch
    flow: str
    identity: str
    payload: Mapping[str, Any]
    store_path: Path
    rehash_snapshot: Callable[[dict[str, Any]], dict[str, Any]]


def _store_dir(project: Path) -> Path:
    keyed = resolve_measurement_key(project, git_run(project, "rev-parse", "HEAD"))
    return main_booley_dir_of(project) / "measurements" / keyed.key.project_tree


def _recommit_and_store(ctx: _FallbackCtx, payload: Mapping[str, Any] | None = None) -> None:
    commit_all(ctx.project, "mutate")
    write_stored_measurement(
        ctx.project,
        run_id="measure-2",
        flow=ctx.flow,
        identity=ctx.identity,
        payload=ctx.payload if payload is None else payload,
        started_at=utc_stamp(5),
        finished_at=utc_stamp(6),
    )


def _mutate_store_case(case: str, ctx: _FallbackCtx) -> bool:
    if case in ("errored_latest", "missing_payload"):
        write_stored_measurement(
            ctx.project,
            run_id="measure-latest",
            flow=ctx.flow,
            identity=ctx.identity,
            payload=ctx.payload if case == "errored_latest" else None,
            verdict="error" if case == "errored_latest" else "met",
            started_at=utc_stamp(2),
            finished_at=utc_stamp(3),
        )
        return True
    if case == "toolchain_mismatch":
        doc = json.loads(ctx.store_path.read_text(encoding="utf-8"))
        doc["toolchain"]["image"] = "sha256:different-image"
        ctx.store_path.write_text(json.dumps(doc), encoding="utf-8")
        return True
    if case == "missing_store":
        ctx.store_path.unlink()
        return True
    if case == "corrupt_json":
        (_store_dir(ctx.project) / "z-corrupt.json").write_bytes(b"{not valid json")
        return True
    if case == "deep_recursion_json":
        (_store_dir(ctx.project) / "z-deep.json").write_text(
            "[" * 5000 + "0" + "]" * 5000, encoding="utf-8"
        )
        return True
    return _mutate_store_malformed_case(case, ctx)


def _mutate_store_malformed_case(case: str, ctx: _FallbackCtx) -> bool:
    if case == "nested_600_snapshot":
        nested: Any = "leaf"
        for _ in range(600):
            nested = [nested]
        doc = json.loads(ctx.store_path.read_text(encoding="utf-8"))
        doc["tables"][0]["implementation_baseline"]["recipe"]["snapshot"]["parameters"] = {
            "DEEP": nested
        }
        ctx.store_path.write_text(json.dumps(doc), encoding="utf-8")
        return True
    if case == "malformed_key_newer":
        keyed = resolve_measurement_key(ctx.project, git_run(ctx.project, "rev-parse", "HEAD"))
        write_stored_measurement(
            ctx.project,
            run_id="measure-badkey",
            flow=ctx.flow,
            identity=ctx.identity,
            payload=ctx.payload,
            key_override={"project_tree": keyed.key.project_tree, "booley_tree": []},
            started_at=utc_stamp(2),
            finished_at=utc_stamp(3),
        )
        return True
    if case == "overflow_elapsed":
        doc = json.loads(ctx.store_path.read_text(encoding="utf-8"))
        doc["tables"][0]["implementation_baseline"]["status"]["elapsed_s"] = 10**401
        ctx.store_path.write_text(json.dumps(doc), encoding="utf-8")
        return True
    if case in ("malformed_verdict_list", "malformed_verdict_unknown"):
        doc = json.loads(ctx.store_path.read_text(encoding="utf-8"))
        doc["tables"][0]["results"][0]["verdict"] = [] if case.endswith("list") else "bogus"
        ctx.store_path.write_text(json.dumps(doc), encoding="utf-8")
        return True
    return False


def _mutate_core_and_hook_case(case: str, ctx: _FallbackCtx) -> bool:
    ext = (ctx.tmp_path / "outside.sv").as_posix()
    core_bodies = {
        "core_generators": "CAPI=2:\nname: acme:lib:gen:1\ngenerators:\n  g:\n    interpreter: python3\n    command: gen.py\n",
        "core_provider": "CAPI=2:\nname: acme:lib:prov:1\nprovider:\n  name: url\n  url: file:///tmp/a.tar.gz\n",
        "core_external_file": f"CAPI=2:\nname: acme:lib:ext:1\nfilesets:\n  rtl:\n    files:\n      - {ext}\n",
        "core_files_append_external": f"CAPI=2:\nname: acme:lib:ext:1\nfilesets:\n  rtl:\n    files: []\n    files_append:\n      - {ext}\n",
        "core_filters_append": "CAPI=2:\nname: acme:lib:flt:1\ntargets:\n  default:\n    filters_append:\n      - autotype\n",
        "core_escaping_relpath": "CAPI=2:\nname: acme:lib:esc:1\nfilesets:\n  rtl:\n    files:\n      - ../outside.sv\n",
    }
    if case in core_bodies:
        (ctx.project / "extra.core").write_bytes(core_bodies[case].encode("utf-8"))
        _recommit_and_store(ctx)
        return True
    if case in ("live_snapshot_addition", "committed_hook"):
        hook = ctx.project / ".booley" / "hooks" / "post-setup.sh"
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_bytes(b"#!/bin/sh\nexit 0\n")
        if case == "committed_hook":
            _recommit_and_store(ctx)
        return True
    if case == "symlinked_hook_dir":
        tools = ctx.project / ".booley" / "tools"
        tools.mkdir(parents=True, exist_ok=True)
        (tools / "keep").write_bytes(b"x\n")
        symlink_or_skip(ctx.project / ".booley" / "hooks", "tools", target_is_directory=True)
        _recommit_and_store(ctx)
        return True
    return False


def _mutate_hdl_and_env_case(case: str, ctx: _FallbackCtx) -> bool:
    ext = (ctx.tmp_path / "ext_defs.svh").as_posix()
    (ctx.tmp_path / "ext_defs.svh").write_bytes(b"`define X 1\n")
    if case == "hdl_external_include":
        (ctx.project / "top_ext.sv").write_bytes(
            f'`include "{ext}"\nmodule t; endmodule\n'.encode()
        )
    elif case == "hdl_nested_inc_external":
        (ctx.project / "defs.inc").write_bytes(f'`include "{ext}"\n'.encode())
        (ctx.project / "top_inc.sv").write_bytes(b'`include "defs.inc"\nmodule t; endmodule\n')
        (ctx.project / "extra.core").write_bytes(
            b"CAPI=2:\nname: acme:lib:inc:1\nfilesets:\n  rtl:\n    files:\n"
            b"      - defs.inc: {file_type: user, is_include_file: true}\n"
        )
    elif case == "hdl_symlink_payload_include":
        (ctx.project / "payload.dat").write_bytes(
            f'`include "{ext}"\nmodule t; endmodule\n'.encode()
        )
        symlink_or_skip(ctx.project / "top_link.sv", "payload.dat")
    elif case == "hdl_readmemh_external":
        (ctx.project / "top_rm.sv").write_bytes(
            f'module t; initial $readmemh("{ext}", m); endmodule\n'.encode()
        )
    elif case == "hdl_macro_readmemh":
        (ctx.project / "top_mac.sv").write_bytes(
            f'`define LOAD $readmemh\nmodule t; initial `LOAD("{ext}", m); endmodule\n'.encode()
        )
    else:
        return _mutate_param_and_conf_case(case, ctx)
    _recommit_and_store(ctx)
    return True


def _mutate_snapshot_and_table_case(case: str, ctx: _FallbackCtx) -> bool:
    if case in ("snapshot_unsafe_vlogdefine", "snapshot_unsafe_file_param"):
        mutated = copy.deepcopy(dict(ctx.payload))
        mutated["recipe"]["snapshot"]["parameters"] = (
            {"LOAD": {"datatype": "str", "paramtype": "vlogdefine", "default": "$readmemh"}}
            if case == "snapshot_unsafe_vlogdefine"
            else {"ROM": {"datatype": "file", "paramtype": "vlogparam", "default": "/etc/passwd"}}
        )
        write_stored_measurement(
            ctx.project,
            run_id="measure-snap-param",
            flow=ctx.flow,
            identity=ctx.identity,
            payload=ctx.rehash_snapshot(mutated),
            started_at=utc_stamp(2),
            finished_at=utc_stamp(3),
        )
        return True
    if case == "duplicate_table_key":
        doc = json.loads(ctx.store_path.read_text("utf-8"))
        err_table = copy.deepcopy(doc["tables"][0])
        err_table["results"] = [{"metric": "m", "verdict": "error"}]
        doc["tables"] = [err_table, doc["tables"][0]]
        ctx.store_path.write_text(json.dumps(doc), encoding="utf-8")
        return True
    if case == "malformed_core_non_string_key":
        ignored = ctx.project / "ignored_cores"
        ignored.mkdir(parents=True, exist_ok=True)
        (ignored / "FUSESOC_IGNORE").write_bytes(b"")
        (ignored / "extra.core").write_bytes(
            b"CAPI=2:\nname: acme:lib:badkey:1\nfilesets:\n  rtl:\n    1: oops\n"
        )
        _recommit_and_store(ctx)
        return True
    return False


def _mutate_param_and_conf_case(case: str, ctx: _FallbackCtx) -> bool:
    if _mutate_snapshot_and_table_case(case, ctx):
        return True
    if case in (
        "core_vlogdefine_default",
        "target_param_override",
        "target_param_append_override",
    ):
        if case == "core_vlogdefine_default":
            body = (
                "CAPI=2:\nname: acme:lib:vd:1\nparameters:\n  LOAD:\n"
                "    datatype: str\n    paramtype: vlogdefine\n    default: '$readmemh'\n"
            )
        else:
            key = "parameters" if case == "target_param_override" else "parameters_append"
            body = (
                "CAPI=2:\nname: acme:lib:vd:1\nparameters:\n  LOAD:\n"
                "    datatype: str\n    paramtype: vlogdefine\n    default: safe\n"
                f"targets:\n  default:\n    {key}:\n      - 'LOAD=$readmemh'\n"
            )
        (ctx.project / "extra.core").write_bytes(body.encode("utf-8"))
        _recommit_and_store(ctx)
        return True
    if case == "xdg_fusesoc_conf":
        conf = ctx.env["xdg"] / "fusesoc" / "fusesoc.conf"
        conf.parent.mkdir(parents=True, exist_ok=True)
        conf.write_bytes(b"[main]\nfilters = autotype\n")
        return True
    if case in ("committed_malformed_fusesoc_conf", "committed_library_fusesoc_conf"):
        text = (
            "[main]\nresolve_env_vars_early = invalid\n"
            if case == "committed_malformed_fusesoc_conf"
            else f"[library]\nlocation = {(ctx.tmp_path / 'ext_lib').as_posix()}\n"
        )
        (ctx.project / "fusesoc.conf").write_bytes(text.encode("utf-8"))
        _recommit_and_store(ctx)
        return True
    if case == "bash_env":
        hook = ctx.tmp_path / "bash_env.sh"
        hook.write_bytes(b"export INJECTED=1\n")
        ctx.monkeypatch.setenv("BASH_ENV", str(hook))
        return True
    return False


def apply_shared_fallback_case(
    case: str,
    *,
    project: Path,
    tmp_path: Path,
    env: Mapping[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    flow: str,
    identity: str,
    payload: Mapping[str, Any],
    store_path: Path,
    rehash_snapshot: Callable[[dict[str, Any]], dict[str, Any]],
) -> list[str]:
    """Mutate *project*/store/env for *case*; return extra CLI args (e.g. ``--no-cache``)."""
    if case == "no_cache":
        return ["--no-cache"]
    ctx = _FallbackCtx(
        project=project,
        tmp_path=tmp_path,
        env=env,
        monkeypatch=monkeypatch,
        flow=flow,
        identity=identity,
        payload=payload,
        store_path=store_path,
        rehash_snapshot=rehash_snapshot,
    )
    for handler in (_mutate_store_case, _mutate_core_and_hook_case, _mutate_hdl_and_env_case):
        if handler(case, ctx):
            return []
    raise AssertionError(f"unhandled shared fallback case: {case}")
