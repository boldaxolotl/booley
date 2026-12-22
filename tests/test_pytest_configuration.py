"""Regression tests for the repository's pytest process configuration."""

from __future__ import annotations

import fnmatch
import ntpath
import os
import re
import shlex
import subprocess
import sys
import time
import tomllib
import warnings
from pathlib import Path

import pytest
import yaml

from tests.subprocess_budget import SUBPROCESS_TIMEOUT_S, run_bounded_child, run_nested_pytest
from tests.time_budget import hang_guard_s, scaled

REPOSITORY_ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT / ".github/scripts"))

from ci_changes import CATEGORIES, build_test_matrix, required_jobs  # pyright: ignore[reportMissingImports]


def _workflow(filename: str) -> dict:
    workflow_path = REPOSITORY_ROOT / ".github" / "workflows" / filename
    return yaml.safe_load(workflow_path.read_text(encoding="utf-8"))


def _test_workflow() -> dict:
    return _workflow("test.yml")


# Six coverage shards keep a shard plus the combine step off the queue's critical path.
COVERAGE_SHARD_COUNT = 6


def _named_step(job: dict, name: str) -> dict:
    return next(step for step in job["steps"] if step.get("name") == name)


def test_local_image_build_frontend_stays_in_runtime_dependencies() -> None:
    project = tomllib.loads((REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    assert "build>=1.0" in project["project"]["dependencies"]


def _suite_config(pytestconfig: pytest.Config):
    config_path = Path(__file__).with_name("conftest.py")
    return next(
        plugin
        for plugin in pytestconfig.pluginmanager.get_plugins()
        if Path(getattr(plugin, "__file__", "")) == config_path
    )


def test_windows_worker_temp_shares_workspace_drive(monkeypatch, pytestconfig) -> None:
    """FuseSoC cannot relativize a temp core across Windows drive letters."""
    suite_config = _suite_config(pytestconfig)
    workspace = Path("D:/workspace")
    monkeypatch.delenv("RUNNER_TEMP", raising=False)
    monkeypatch.setattr(suite_config.sys, "platform", "win32")
    monkeypatch.setattr(suite_config.tempfile, "tempdir", "C:/system-temp")
    monkeypatch.setattr(suite_config.Path, "cwd", lambda: workspace)

    worker_temp = suite_config._xdist_worker_temp_base()

    ntpath.relpath(str(worker_temp / "project.core"), str(workspace / "build"))


_EXPECTED_NATIVE_BWAVE_NODES = {
    "tests/bwave/test_contract.py::test_native_list_crosses_trace_info_python_decoder",
    "tests/bwave/test_contract.py::test_native_window_answers_the_dashboard_window_command",
    "tests/bwave/test_contract.py::test_native_point_returns_exact_value_inside_a_thinned_column",
    "tests/bwave/test_waveform_store.py::test_native_binary_answers_the_structure_check[missing]",
    "tests/bwave/test_waveform_store.py::test_native_binary_answers_the_structure_check[header-only]",
    "tests/bwave/test_waveform_store.py::test_native_binary_answers_the_structure_check[viable]",
    "tests/bwave/test_waveform_store_streaming.py::test_streaming_conversion_produces_queryable_store",
    "tests/bwave/test_waveform_store_streaming.py::test_trace_session_streams_into_its_own_cache_destination",
    "tests/bwave/test_waveform_store_streaming.py::test_declared_stream_builds_queryable_store",
    "tests/bwave/test_waveform_store_streaming.py::test_reopened_stream_fails_instead_of_merging",
    "tests/bwave/test_cli.py::test_issue_1108_real_json_cap_preserves_native_warnings[limit0]",
    "tests/bwave/test_cli.py::test_issue_1108_real_json_cap_preserves_native_warnings[limit1]",
    "tests/bwave/test_cli.py::test_issue_1108_wrapper_preserves_native_input_errors[extra0]",
    "tests/bwave/test_cli.py::test_issue_1108_wrapper_preserves_native_input_errors[extra1]",
    "tests/bwave/test_cli.py::test_issue_1108_wrapper_preserves_native_input_errors[extra2]",
    "tests/bwave/test_cli.py::test_issue_1108_wrapper_preserves_native_input_errors[extra3]",
    "tests/bwave/test_cli.py::test_issue_1108_wrapper_preserves_native_input_errors[extra4]",
    "tests/bwave/test_cli.py::test_issue_1108_wrapper_preserves_native_input_errors[extra5]",
    "tests/bwave/test_cli.py::test_issue_1108_wrapper_preserves_native_input_errors[extra6]",
    "tests/bwave/test_cli.py::test_issue_1108_wrapper_preserves_native_input_errors[extra7]",
    "tests/bwave/test_contract.py::test_native_list_metadata_crosses_single_root_python_decoder",
    "tests/bwave/test_contract.py::test_native_list_metadata_crosses_multi_root_python_decoder",
    "tests/bwave/test_contract.py::test_trace_session_accepts_native_multi_root_store",
    "tests/bwave/test_contract.py::test_total_miss_is_exit_usage_plus_marker",
    "tests/bwave/test_contract.py::test_value_past_the_trace_end_is_exit_usage_plus_marker",
    "tests/bwave/test_contract.py::test_list_tree_stderr_carries_the_scope_line",
    "tests/bwave/test_contract.py::test_build_refuses_zero_signal_vcd",
    "tests/bwave/test_contract.py::test_empty_store_marker_survives_in_binary",
    "tests/bwave/test_contract.py::test_env_errors_stay_exit_env",
    "tests/bwave/test_contract.py::test_native_open_ended_range_includes_tail_clock_events",
    "tests/bwave/test_contract.py::test_reset_object_validates_against_published_schema",
    "tests/bwave/test_sessions.py::test_query_resolves_named_and_explicit_traces[wrapper-default]",
    "tests/bwave/test_sessions.py::test_query_resolves_named_and_explicit_traces[wrapper-alias]",
    "tests/bwave/test_sessions.py::test_query_resolves_named_and_explicit_traces[wrapper-explicit]",
    "tests/bwave/test_sessions.py::test_query_resolves_named_and_explicit_traces[native-default]",
    "tests/bwave/test_sessions.py::test_query_resolves_named_and_explicit_traces[native-alias]",
    "tests/bwave/test_sessions.py::test_query_resolves_named_and_explicit_traces[native-explicit]",
    "tests/bwave/test_sessions.py::test_query_refuses_a_session_it_cannot_resolve[native-no-store]",
    "tests/bwave/test_sessions.py::test_query_refuses_a_session_it_cannot_resolve[native-unreadable]",
    "tests/bwave/test_sessions.py::test_query_refuses_a_session_it_cannot_resolve[native-unknown-alias]",
    "tests/bwave/test_sessions.py::test_query_refuses_a_session_it_cannot_resolve[native-no-trace-key]",
    "tests/bwave/test_sessions.py::test_query_refuses_a_session_it_cannot_resolve[native-non-object]",
    "tests/bwave/test_sessions.py::test_query_refuses_a_session_it_cannot_resolve[native-missing-trace]",
    "tests/bwave/test_sessions.py::test_query_refuses_a_session_it_cannot_resolve[native-empty-alias]",
    "tests/bwave/test_sessions.py::test_query_warns_on_stale_trace_data[native-old-data]",
    "tests/bwave/test_sessions.py::test_query_warns_on_stale_trace_data[native-old-registration]",
    "tests/bwave/test_sessions.py::test_query_warns_on_stale_trace_data[native-bad-timestamp]",
    "tests/bwave/test_session_checkouts.py::test_each_checkout_resolves_its_own_target_session[native-host]",
    "tests/bwave/test_session_checkouts.py::test_each_checkout_resolves_its_own_target_session[native-sandbox]",
    "tests/bwave/test_session_checkouts.py::test_outside_a_project_uses_the_temporary_store[native]",
    "tests/bwave/test_sessions.py::test_query_applies_the_list_default_and_the_registered_cap[wrapper-list-default]",
    "tests/bwave/test_sessions.py::test_query_applies_the_list_default_and_the_registered_cap[wrapper-alias-cap]",
    "tests/bwave/test_sessions.py::test_query_applies_the_list_default_and_the_registered_cap[wrapper-default-cap]",
    "tests/bwave/test_sessions.py::test_query_applies_the_list_default_and_the_registered_cap[wrapper-huge-cap]",
    "tests/bwave/test_sessions.py::test_query_applies_the_list_default_and_the_registered_cap[native-list-default]",
    "tests/bwave/test_sessions.py::test_query_applies_the_list_default_and_the_registered_cap[native-alias-cap]",
    "tests/bwave/test_sessions.py::test_query_applies_the_list_default_and_the_registered_cap[native-default-cap]",
    "tests/bwave/test_sessions.py::test_query_applies_the_list_default_and_the_registered_cap[native-huge-cap]",
    "tests/bwave/test_sessions.py::test_explicit_store_listing_keeps_a_larger_limit",
    "tests/bwave/test_sessions.py::test_explicit_store_query_takes_a_limit_beyond_usize",
    "tests/bwave/test_sessions.py::test_a_limit_with_an_overflowing_prefix_stays_invalid",
    "tests/bwave/test_sessions.py::test_grep_lists_matching_signals[wrapper-alias]",
    "tests/bwave/test_sessions.py::test_grep_lists_matching_signals[wrapper-default]",
    "tests/bwave/test_sessions.py::test_grep_lists_matching_signals[wrapper-explicit]",
    "tests/bwave/test_sessions.py::test_grep_lists_matching_signals[wrapper-list-default]",
    "tests/bwave/test_sessions.py::test_grep_lists_matching_signals[wrapper-bad-glob]",
    "tests/bwave/test_sessions.py::test_grep_lists_matching_signals[wrapper-dash-pattern]",
    "tests/bwave/test_sessions.py::test_grep_lists_matching_signals[wrapper-no-pattern]",
    "tests/bwave/test_sessions.py::test_grep_lists_matching_signals[wrapper-unknown-alias]",
    "tests/bwave/test_sessions.py::test_grep_lists_matching_signals[native-alias]",
    "tests/bwave/test_sessions.py::test_grep_lists_matching_signals[native-default]",
    "tests/bwave/test_sessions.py::test_grep_lists_matching_signals[native-explicit]",
    "tests/bwave/test_sessions.py::test_grep_lists_matching_signals[native-list-default]",
    "tests/bwave/test_sessions.py::test_grep_lists_matching_signals[native-bad-glob]",
    "tests/bwave/test_sessions.py::test_grep_lists_matching_signals[native-dash-pattern]",
    "tests/bwave/test_sessions.py::test_grep_lists_matching_signals[native-no-pattern]",
    "tests/bwave/test_sessions.py::test_grep_lists_matching_signals[native-unknown-alias]",
    "tests/bwave/test_sessions.py::test_register_raw_vcd_refuses_and_registers_nothing[native]",
    "tests/bwave/test_sessions.py::test_register_raw_vcd_build[native-built]",
    "tests/bwave/test_sessions.py::test_register_dir_names_stray_vcd_dump[native]",
    "tests/bwave/test_sessions.py::test_register_lists_five_stray_vcds_and_counts_the_rest[native]",
    "tests/bwave/test_sessions.py::test_register_missing_trace_includes_incident[native]",
    "tests/bwave/test_sessions.py::test_register_raw_vcd_build[native-failed]",
    "tests/bwave/test_sessions.py::test_register_sim_dir_falling_back_to_vcd_shows_why_conversion_failed[vcd-native]",
    "tests/bwave/test_sessions.py::test_register_sim_dir_falling_back_to_vcd_shows_why_conversion_failed[fifo-native]",
    "tests/bwave/test_sessions.py::test_register_sim_dir_converts_its_dump[vcd-native]",
    "tests/bwave/test_sessions.py::test_register_sim_dir_converts_its_dump[fifo-native]",
    "tests/bwave/test_sessions.py::test_register_sim_dir_converts_its_dump[read-only-native]",
    "tests/bwave/test_sessions.py::test_register_sim_dir_selects_the_store[published-native]",
    "tests/bwave/test_sessions.py::test_register_sim_dir_selects_the_store[cached-native]",
    "tests/bwave/test_sessions.py::test_register_sim_dir_selects_the_store[both-native]",
    "tests/bwave/test_sessions.py::test_register_sim_dir_selects_the_store[locked-tmpdir-native]",
    "tests/bwave/test_sessions.py::test_register_sim_dir_selects_the_store[ambiguous-native]",
    "tests/bwave/test_sessions.py::test_register_sim_dir_selects_the_store[ambiguous-cache-native]",
    "tests/bwave/test_sessions.py::test_register_dir_with_header_only_store_names_the_real_problem[native]",
    "tests/bwave/test_sessions.py::test_register_build_refuses_to_clobber_an_existing_store[native]",
    "tests/bwave/test_sessions.py::test_register_rejects_header_only_fst[native]",
    "tests/bwave/test_sessions.py::test_register_trace_updates_last_and_keeps_markers[native]",
    "tests/bwave/test_session_checkouts.py::test_in_checkout_trace_resolves_after_the_checkout_moves[native]",
    "tests/bwave/test_session_checkouts.py::test_concurrent_registrations_keep_every_alias[native]",
    "tests/bwave/test_cli.py::test_marker_names_resolve_in_time_range[native]",
    "tests/bwave/test_cli.py::test_native_gui_matches_the_wrapper[args0-0]",
    "tests/bwave/test_cli.py::test_native_gui_matches_the_wrapper[args1-0]",
    "tests/bwave/test_cli.py::test_native_gui_matches_the_wrapper[args2-0]",
    "tests/bwave/test_cli.py::test_native_gui_matches_the_wrapper[args3-1]",
    "tests/bwave/test_cli.py::test_native_gui_matches_the_wrapper[args4-2]",
    "tests/bwave/test_cli.py::test_native_gui_matches_the_wrapper[args5-2]",
    "tests/bwave/test_session_checkouts.py::test_marker_write_waits_for_a_registration[native]",
    "tests/bwave/test_sessions.py::test_markers_set_refuses_names_typed_arguments_claim[native-123-t123]",
    "tests/bwave/test_sessions.py::test_markers_set_refuses_names_typed_arguments_claim[native-5c-at_5c]",
    "tests/bwave/test_sessions.py::test_markers_set_refuses_names_typed_arguments_claim[native-10ns-at_10ns]",
    "tests/bwave/test_sessions.py::test_markers_set_refuses_names_typed_arguments_claim[native-7t-at_7t]",
    "tests/bwave/test_sessions.py::test_markers_set_refuses_names_typed_arguments_claim[native-3us-at_3us]",
    "tests/bwave/test_sessions.py::test_markers_set_refuses_names_typed_arguments_claim[native-+5c-at_+5c]",
    "tests/bwave/test_sessions.py::test_markers_set_refuses_names_typed_arguments_claim[native-a:b-a_b]",
    "tests/bwave/test_sessions.py::test_markers_set_refuses_names_typed_arguments_claim[native-:x-_x]",
    "tests/bwave/test_sessions.py::test_markers_set_refuses_names_typed_arguments_claim[native-\\uff11\\uff12\\uff13-None]",
    "tests/bwave/test_sessions.py::test_markers_set_refuses_names_typed_arguments_claim[native--None]",
    "tests/bwave/test_sessions.py::test_markers_set_refuses_names_typed_arguments_claim[native--bad-None]",
    "tests/bwave/test_sessions.py::test_markers_set_refuses_names_typed_arguments_claim[native-has space-None]",
    "tests/bwave/test_sessions.py::test_markers_set_refuses_names_typed_arguments_claim[native-wave-None]",
    "tests/bwave/test_sessions.py::test_markers_set_accepts_names_with_a_label[native-t12]",
    "tests/bwave/test_sessions.py::test_markers_set_accepts_names_with_a_label[native-irq_start]",
    "tests/bwave/test_sessions.py::test_markers_set_accepts_names_with_a_label[native-cyc_5]",
    "tests/bwave/test_sessions.py::test_markers_set_accepts_names_with_a_label[native-5C]",
    "tests/bwave/test_sessions.py::test_markers_set_list_delete[native]",
    "tests/bwave/test_sessions.py::test_markers_refusals_exit_nonzero[native-unknown-alias]",
    "tests/bwave/test_sessions.py::test_markers_refusals_exit_nonzero[native-no-action]",
    "tests/bwave/test_sessions.py::test_markers_refusals_exit_nonzero[native-unknown-action]",
    "tests/bwave/test_sessions.py::test_markers_refusals_exit_nonzero[native-set-missing-cycle]",
    "tests/bwave/test_sessions.py::test_markers_refusals_exit_nonzero[native-bad-cycle]",
    "tests/bwave/test_sessions.py::test_markers_refusals_exit_nonzero[native-huge-cycle]",
    "tests/bwave/test_sessions.py::test_markers_refusals_exit_nonzero[native-negative]",
    "tests/bwave/test_sessions.py::test_markers_refusals_exit_nonzero[native-delete-no-name]",
    "tests/bwave/test_sessions.py::test_markers_refusals_exit_nonzero[native-delete-unknown]",
    "tests/bwave/test_sessions.py::test_register_reports_trace_identity_and_age",
    "tests/bwave/test_scope_relative_globs.py::test_relative_glob_selects_the_list_tree[list]",
    "tests/bwave/test_scope_relative_globs.py::test_relative_glob_selects_the_list_tree[value]",
    "tests/bwave/test_scope_relative_globs.py::test_relative_glob_selects_the_list_tree[find]",
    "tests/bwave/test_scope_relative_globs.py::test_relative_glob_selects_the_list_tree[sample]",
    "tests/bwave/test_scope_relative_globs.py::test_relative_glob_selects_the_list_tree[stats]",
    "tests/bwave/test_scope_relative_globs.py::test_gui_resolves_relative_glob[all-match]",
    "tests/bwave/test_scope_relative_globs.py::test_gui_resolves_relative_glob[one-missing]",
    "tests/bwave/test_scope_relative_globs.py::test_glob_total_miss_suggests_anchored_form[u_core.*]",
    "tests/bwave/test_scope_relative_globs.py::test_glob_total_miss_suggests_anchored_form[tb.*]",
    "tests/bwave/test_scope_relative_globs.py::test_gui_total_miss_suggests_anchored_form",
    "tests/bwave/test_scope_relative_globs.py::test_anchored_globs_select_as_before[TOP.tb.dut.*]",
    "tests/bwave/test_scope_relative_globs.py::test_anchored_globs_select_as_before[*dut.*]",
    "tests/bwave/test_scope_relative_globs.py::test_bare_name_suffix_match_unchanged",
    "tests/bwave/test_scope_relative_globs.py::test_gui_keeps_anchored_and_bare_matching[TOP.tb.dut.*-expected0]",
    "tests/bwave/test_scope_relative_globs.py::test_gui_keeps_anchored_and_bare_matching[*dut.*-expected1]",
    "tests/bwave/test_scope_relative_globs.py::test_gui_keeps_anchored_and_bare_matching[bus-expected2]",
    "tests/bwave/test_scope_relative_globs.py::test_gui_refuses_bit_slice[False]",
    "tests/bwave/test_scope_relative_globs.py::test_gui_refuses_bit_slice[True]",
    "tests/bwave/test_multi_signal_find.py::test_selectors_pick_by_time_across_signals[sync]",
    "tests/bwave/test_multi_signal_find.py::test_selectors_pick_by_time_across_signals[async]",
    "tests/bwave/test_multi_signal_find.py::test_same_time_tie_picks_the_earlier_walked_signal",
    "tests/bwave/test_multi_signal_find.py::test_full_name_selects_only_that_signal",
    "tests/bwave/test_multi_signal_find.py::test_find_notes_a_bare_name_in_several_scopes",
    "tests/bwave/test_sessions.py::test_query_resolves_named_and_explicit_traces[wrapper-explicit-value-t]",
    "tests/bwave/test_sessions.py::test_query_resolves_named_and_explicit_traces[native-explicit-value-t]",
    "tests/bwave/test_sessions.py::test_query_keeps_typed_time_over_a_conflicting_marker[native-wave-range]",
    "tests/bwave/test_sessions.py::test_query_keeps_typed_time_over_a_conflicting_marker[native-value-at-spaced-alias]",
    "tests/bwave/test_sessions.py::test_query_unknown_or_deleted_marker_exits_usage[native-argv0-typo-dut]",
    "tests/bwave/test_sessions.py::test_query_unknown_or_deleted_marker_exits_usage[native-argv1-typo-dut]",
    "tests/bwave/test_sessions.py::test_query_unknown_or_deleted_marker_exits_usage[native-argv2-typo-dut]",
    "tests/bwave/test_sessions.py::test_query_unknown_or_deleted_marker_exits_usage[native-argv3-typo -dut]",
    "tests/bwave/test_sessions.py::test_query_unknown_or_deleted_marker_exits_usage[native-argv4-typo-dut]",
    "tests/bwave/test_sessions.py::test_query_unknown_or_deleted_marker_exits_usage[native-argv5-typo-dut]",
    "tests/bwave/test_sessions.py::test_query_unknown_or_deleted_marker_exits_usage[native-argv6-typo-dut]",
    "tests/bwave/test_sessions.py::test_query_unknown_or_deleted_marker_exits_usage[native-argv7-typo-dut]",
    "tests/bwave/test_sessions.py::test_query_unknown_or_deleted_marker_exits_usage[native-argv8-typo-dut]",
    "tests/bwave/test_sessions.py::test_query_unknown_or_deleted_marker_exits_usage[native-argv9-typo-dut]",
    "tests/bwave/test_sessions.py::test_query_unknown_or_deleted_marker_exits_usage[native-argv10-typo-dut]",
    "tests/bwave/test_sessions.py::test_query_unknown_or_deleted_marker_exits_usage[native-argv11-typo-dut]",
    "tests/bwave/test_sessions.py::test_query_unknown_or_deleted_marker_exits_usage[native-argv12-typo-dut]",
    "tests/bwave/test_sessions.py::test_query_unknown_or_deleted_marker_exits_usage[native-argv13-typo-dut]",
    "tests/bwave/test_sessions.py::test_query_unknown_or_deleted_marker_exits_usage[native-argv14-typo-dut]",
    "tests/bwave/test_sessions.py::test_query_unknown_or_deleted_marker_exits_usage[native-argv15-typo-dut]",
    "tests/bwave/test_sessions.py::test_query_unknown_or_deleted_marker_exits_usage[native-argv16-typo-dut]",
    "tests/bwave/test_sessions.py::test_query_unknown_or_deleted_marker_exits_usage[native-argv17-typo-_last]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-find *req* 1 --before hs --count-find *req* 1 --before 25 --count-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-find *req* 1 --after hs --first-find *req* 1 --after 25 --first-2]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-find *req* 1 --before hs-find *req* 1 --before 25-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-find *req* 1 --after hs-find *req* 1 --after 25-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-sample *req* 1 -s *data* --before hs --count-sample *req* 1 -s *data* --before 25 --count-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-sample *req* 1 -s *data* --after hs --first-sample *req* 1 -s *data* --after 25 --first-2]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-sample *req* 1 -s *data* --after hs-sample *req* 1 -s *data* --after 25-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-find *req* 1 --before=hs --count-find *req* 1 --before=25 --count-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-find *req* 1 --time=hs:he-find *req* 1 --time=25:35-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-find *req* 1 -ths:he-find *req* 1 -t25:35-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-value --at=hs -s *req*-value --at=25 -s *req*-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-diff -s *data* hs he-diff -s *data* 25 35-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-find *req* 1 --before hs --async --count-find *req* 1 --before 265 --async --count-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-signal -s *req* -t hs:he-signal -s *req* -t 25:35-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-diff hs he -s *data*-diff 25 35 -s *data*-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-value -t hs -s *req*-value --at 25 -s *req*-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-value -t 25 -s *req*-value --at 25 -s *req*-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-wave -s *req* -t 20:40-wave -s *req* -t 20:40 --marker hs 25c --marker he 35c-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-find *req* 1 --after late --async --count-find *req* 1 --after 536 --async --count-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[wrapper-find *req* 1 --before late --async --count-find *req* 1 --before 536 --async --count-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-find *req* 1 --before hs --count-find *req* 1 --before 25 --count-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-find *req* 1 --after hs --first-find *req* 1 --after 25 --first-2]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-find *req* 1 --before hs-find *req* 1 --before 25-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-find *req* 1 --after hs-find *req* 1 --after 25-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-sample *req* 1 -s *data* --before hs --count-sample *req* 1 -s *data* --before 25 --count-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-sample *req* 1 -s *data* --after hs --first-sample *req* 1 -s *data* --after 25 --first-2]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-sample *req* 1 -s *data* --after hs-sample *req* 1 -s *data* --after 25-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-find *req* 1 --before=hs --count-find *req* 1 --before=25 --count-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-find *req* 1 --time=hs:he-find *req* 1 --time=25:35-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-find *req* 1 -ths:he-find *req* 1 -t25:35-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-value --at=hs -s *req*-value --at=25 -s *req*-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-diff -s *data* hs he-diff -s *data* 25 35-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-find *req* 1 --before hs --async --count-find *req* 1 --before 265 --async --count-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-signal -s *req* -t hs:he-signal -s *req* -t 25:35-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-diff hs he -s *data*-diff 25 35 -s *data*-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-diff -s *data* -- hs he-diff -s *data* -- 25 35-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-value -t hs -s *req*-value --at 25 -s *req*-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-value -t 25 -s *req*-value --at 25 -s *req*-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-wave -s *req* -t 20:40-wave -s *req* -t 20:40 --marker hs 25c --marker he 35c-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-find *req* 1 --after late --async --count-find *req* 1 --after 536 --async --count-0]",
    "tests/bwave/test_sessions.py::test_marker_matches_its_cycle_form[native-find *req* 1 --before late --async --count-find *req* 1 --before 536 --async --count-0]",
    "tests/bwave/test_sessions.py::test_async_marker_bound_on_a_clockless_trace_is_refused[wrapper]",
    "tests/bwave/test_sessions.py::test_async_marker_bound_on_a_clockless_trace_is_refused[native]",
    "tests/bwave/test_sessions.py::test_native_wave_labels_precede_the_delimiter",
}


def test_native_bwave_marker_selects_only_real_binary_tests() -> None:
    """The native integration job owns every test that executes B-Wave."""
    result = run_nested_pytest(
        ["--collect-only", "-q", "-m", "native_bwave", "tests/bwave"],
        cwd=REPOSITORY_ROOT,
        env={
            name: value
            for name, value in os.environ.items()
            if not name.startswith("PYTEST_XDIST_")
        },
    )

    assert result.returncode == 0, result.stderr
    selected = {line for line in result.stdout.splitlines() if line.startswith("tests/")}
    assert selected == _EXPECTED_NATIVE_BWAVE_NODES


def test_bwave_integration_prebuilds_and_runs_native_tests_without_skips() -> None:
    """The dedicated Linux job owns the binary and fails on a skipped test."""
    workflow = _test_workflow()
    job = workflow["jobs"]["bwave-integration"]
    rendered_steps = "\n".join(str(step) for step in job["steps"])

    assert job["runs-on"] == "ubuntu-latest"
    assert "cargo build --locked" in rendered_steps
    assert "test -x crates/bwave/target/debug/bwave" in rendered_steps
    assert "pytest crates/bwave/tests/test_*.py" in rendered_steps
    assert "pytest tests/ -m native_bwave" in rendered_steps
    assert rendered_steps.count(".github/scripts/assert_junit.py") == 2
    assert rendered_steps.count("--max-skips 0") == 2


def test_ci_mark_expressions_never_deselect_sandbox_only_tests() -> None:
    """Sandbox-only tests skip on Windows only; no `-m` expression may drop them anywhere."""
    from tests.os_specific import is_os_specific
    from tests.sandbox_only import is_sandbox_only

    workflows = (REPOSITORY_ROOT / ".github" / "workflows").glob("*.yml")
    mentions = [path.name for path in workflows if "sandbox_only" in path.read_text("utf-8")]
    assert not mentions, f"workflows must not select on sandbox_only: {mentions}"
    compatibility = _named_step(
        _test_workflow()["jobs"]["test"], "Run focused Windows compatibility suite"
    )
    paths = [word for word in shlex.split(compatibility["run"]) if word.startswith("tests/")]
    assert paths
    # A leg whose paths are all skipped on Windows would pass while testing nothing, and an
    # unregistered path (a directory included) would run tests with no OS-dependent result.
    wrong = [path for path in paths if not is_os_specific(path) or is_sandbox_only(path)]
    assert not wrong, f"Windows compatibility paths must be registered and run there: {wrong}"


def test_coverage_job_exactly_verifies_before_combining() -> None:
    jobs = _test_workflow()["jobs"]
    coverage = jobs["coverage"]
    coverage_steps = coverage["steps"]
    manifest_download = next(
        step
        for step in coverage_steps
        if step.get("with", {}).get("pattern") == "shard-coverage-*"
    )
    raw_download = next(
        step
        for step in coverage_steps
        if step.get("with", {}).get("pattern") == "coverage-shard-*"
    )
    coverage_verifier = next(
        step for step in coverage_steps if step.get("name") == "Verify coverage shards"
    )
    install = next(
        step for step in coverage_steps if step.get("name") == "Install coverage gate dependencies"
    )
    combine = next(
        step
        for step in coverage_steps
        if step.get("name") == "Combine raw coverage and enforce global ratchet"
    )

    assert coverage["needs"] == ["changes", "coverage-shards"]
    assert "test" not in coverage["needs"]
    assert "test-verify" not in coverage["needs"]
    assert manifest_download["with"]["path"] == "${{ runner.temp }}/shards"
    assert manifest_download["with"].get("merge-multiple", False) is False
    # The verifier proves exactly the selections the coverage-shards matrix produced.
    assert f"--shard-count {COVERAGE_SHARD_COUNT}" in coverage_verifier["run"].replace("\n", " ")
    assert raw_download["with"]["path"] == "${{ runner.temp }}/coverage"
    assert raw_download["with"]["merge-multiple"] is True
    assert coverage_steps.index(manifest_download) < coverage_steps.index(coverage_verifier)
    assert coverage_steps.index(coverage_verifier) < coverage_steps.index(install)
    assert coverage_steps.index(coverage_verifier) < coverage_steps.index(raw_download)
    assert coverage_steps.index(raw_download) < coverage_steps.index(combine)


def test_actionlint_download_retries_and_still_verifies_its_checksum() -> None:
    """A 504 from the release CDN is retried; the retried archive is still checksum-verified."""
    lint_steps = _test_workflow()["jobs"]["lint"]["steps"]
    install = next(
        step for step in lint_steps if str(step.get("name", "")).startswith("Install actionlint")
    )
    script = " ".join(install["run"].replace("\\\n", " ").split())

    assert "--retry 8 --retry-all-errors --retry-delay 30" in script
    assert "sha256sum --check --strict" in script
    assert script.index("curl ") < script.index("sha256sum") < script.index("tar ")


def test_image_validations_cannot_pass_without_running() -> None:
    """No validation continues on error; the coverage release suite fails on a skipped test."""
    workflow = _test_workflow()
    steps = workflow["jobs"]["bwave-smoke"]["steps"]
    group = next(step for step in steps if "parallel" in step)
    validations = [
        step
        for step in group["parallel"]
        if step.get("name") != "Run RISC-V candidate image contract"
    ]

    assert all(not step.get("continue-on-error", False) for step in validations)
    coverage = next(step for step in validations if step["name"].startswith("Run Coverage"))
    assert "assert_junit.py" in coverage["run"]
    assert "--min-tests 1 --max-skips 0" in coverage["run"]


def test_image_validation_wrapper_preserves_failure_and_cleans_containers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The in-child EXIT boundary cleans Docker state without hiding failure."""
    docker_log = tmp_path / "docker.log"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$*" >> "${DOCKER_LOG}"\n'
        'if [[ "$1" == "ps" ]]; then printf "container-id\\n"; fi\n',
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    monkeypatch.setenv("DOCKER_LOG", str(docker_log))
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")

    result = run_bounded_child(
        [
            str(REPOSITORY_ROOT / ".github/scripts/run_with_container_cleanup.sh"),
            "booley-ci-123-1-fifo",
            "bash",
            "-c",
            "exit 7",
        ],
        cwd=REPOSITORY_ROOT,
        timeout=SUBPROCESS_TIMEOUT_S,
    )

    assert result.returncode == 7
    calls = docker_log.read_text(encoding="utf-8").splitlines()
    assert calls == ["ps -aq --filter name=^/booley-ci-123-1-fifo", "rm -f container-id"]


def _wait_for_child_pid(path: Path) -> int:
    """Wait for complete readiness, not an empty file created by shell redirection."""
    deadline = time.monotonic() + hang_guard_s()
    while time.monotonic() < deadline:
        try:
            text = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            text = ""
        if text.isdecimal() and int(text) > 0:
            return int(text)
        time.sleep(0.01)
    pytest.fail("wrapped child did not publish a complete positive PID")


@pytest.mark.parametrize("publish_delay", [0, 0.1])
def test_image_validation_wrapper_cleans_promptly_on_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, publish_delay: float
) -> None:
    """SIGTERM interrupts wait, kills an ignoring child group, and cleans Docker."""
    docker_log = tmp_path / "docker.log"
    child_pid_path = tmp_path / "child.pid"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_docker = fake_bin / "docker"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$*" >> "${DOCKER_LOG}"\n'
        'if [[ "$1" == "ps" ]]; then printf "container-id\\n"; fi\n',
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    monkeypatch.setenv("DOCKER_LOG", str(docker_log))
    monkeypatch.setenv("CHILD_PID_PATH", str(child_pid_path))
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")

    process = subprocess.Popen(
        [
            str(REPOSITORY_ROOT / ".github/scripts/run_with_container_cleanup.sh"),
            "booley-ci-123-1-fifo",
            "bash",
            "-c",
            'trap "" INT TERM; '
            f': > "$CHILD_PID_PATH.pending"; sleep {publish_delay}; '
            'echo $$ > "$CHILD_PID_PATH.pending" && '
            'mv "$CHILD_PID_PATH.pending" "$CHILD_PID_PATH" && sleep 30',
        ],
        cwd=REPOSITORY_ROOT,
    )
    child_pid = _wait_for_child_pid(child_pid_path)

    process.terminate()
    assert process.wait(timeout=scaled(5)) == 143
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)
    calls = docker_log.read_text(encoding="utf-8").splitlines()
    assert calls[-2:] == ["ps -aq --filter name=^/booley-ci-123-1-fifo", "rm -f container-id"]


def test_change_aware_jobs_feed_an_always_running_aggregate() -> None:
    """Conditional jobs never leave the stable required check unresolved."""
    workflow = _test_workflow()
    jobs = workflow["jobs"]
    conditional = set(jobs) - {
        "changes",
        "release-semantic",
        "test-ratio",
        "ci-required",
        "ci-metrics",
    }

    aggregate = jobs["ci-required"]
    assert aggregate["if"] == "always() && needs.changes.result != 'skipped'"
    assert set(aggregate["needs"]) == {"changes", "release-semantic", "test-ratio", *conditional}
    rendered_aggregate = "\n".join(str(step) for step in aggregate["steps"])
    assert ".github/scripts/ci_required.py" in rendered_aggregate
    assert "toJSON(needs)" in rendered_aggregate


def _apply_suite_warning_filters() -> None:
    """Install pyproject's pytest warning filters the way pytest applies them."""
    from _pytest.config import parse_warning_filter

    project = tomllib.loads((REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    for spec in project["tool"]["pytest"]["ini_options"]["filterwarnings"]:
        warnings.filterwarnings(*parse_warning_filter(spec, escape=False))


@pytest.mark.parametrize(
    "observed",
    [
        "Exception ignored in: <sqlite3.Connection object at 0x7f6240eee890>\n"
        "Enable tracemalloc to get traceback where the object was allocated.",
        # CPython 3.14 names the event in its unraisable message.
        "Exception ignored while finalizing database connection "
        "<sqlite3.Connection object at 0x7cfa75a10b80>: None",
    ],
    ids=["ignored-in", "while-finalizing"],
)
def test_tool_owned_sqlite_finalizer_warning_is_ignored(observed: str) -> None:
    """A late-finalized coverage.py SQLite connection must not fail a green shard."""
    with warnings.catch_warnings():
        _apply_suite_warning_filters()
        warnings.warn(pytest.PytestUnraisableExceptionWarning(observed), stacklevel=1)


def test_other_unraisable_exceptions_still_fail_the_suite() -> None:
    """The SQLite ignore must stay narrow: other leaked finalizers remain errors."""
    with warnings.catch_warnings():
        _apply_suite_warning_filters()
        with pytest.raises(pytest.PytestUnraisableExceptionWarning):
            warnings.warn(
                pytest.PytestUnraisableExceptionWarning(
                    "Exception ignored in: <_io.FileIO name='x' mode='rb' closefd=True>"
                ),
                stacklevel=1,
            )


_SQLITE_ALLOWED_FILES = frozenset(
    {
        "src/booley/flows/sim/coverage_sqlite.py",
        "src/booley/runtime/admission_db.py",
        "tests/flows/sim/test_coverage_sqlite.py",
    }
)


def test_booley_never_uses_sqlite() -> None:
    """Only allowlisted modules may import ``sqlite3``; each closes connections explicitly."""
    importers = {
        path.relative_to(REPOSITORY_ROOT).as_posix()
        for root in ("src", "tests")
        for path in (REPOSITORY_ROOT / root).rglob("*.py")
        if not path.is_relative_to(REPOSITORY_ROOT / "tests/goals")  # not run in CI (#3329)
        if re.search(r"^\s*(import|from)\s+sqlite3\b", path.read_text(encoding="utf-8"), re.M)
    }

    assert importers == _SQLITE_ALLOWED_FILES


def test_test_verify_proves_each_linux_group_when_sharded() -> None:
    from ci_changes import DEFAULT_LINUX_SHARD_COUNT  # pyright: ignore[reportMissingImports]

    workflow = _test_workflow()
    verify = workflow["jobs"]["test-verify"]
    steps = verify["steps"]
    names = [step.get("name") for step in steps]
    download = _named_step(verify, "Download Linux shard manifests")
    prove = _named_step(verify, "Prove every Linux sharded test ran exactly once")
    gate = "${{ !cancelled() && needs.changes.outputs.linux_shard_count != '1' }}"
    groups = sorted(
        {
            str(entry["group"])
            for entry in build_test_matrix(10)["include"]
            if entry["os"] == "ubuntu-latest"
        }
    )
    command = " ".join(prove["run"].split())

    assert verify["needs"] == ["changes", "test"]
    assert names.index(download["name"]) < names.index(prove["name"])
    assert download["if"] == prove["if"] == gate
    assert download["with"]["pattern"] == "shard-linux-*"
    assert download["with"]["path"] == "${{ runner.temp }}/linux-shards"
    assert prove["env"]["LINUX_SHARD_COUNT"] == "${{ needs.changes.outputs.linux_shard_count }}"
    assert groups == ["linux-3.11"]
    assert '--root "${RUNNER_TEMP}/linux-shards"' in command
    assert '--shard-count "${LINUX_SHARD_COUNT}"' in command
    for artifact in ("shard-coverage-1", "coverage-shard-1"):
        assert not any(
            fnmatch.fnmatch(artifact, step.get("with", {}).get("pattern", "")) for step in steps
        )
    assert "test-verify" in workflow["jobs"]["ci-required"]["needs"]
    for category in CATEGORIES:
        jobs = required_jobs({category})
        assert ("test" in jobs) == ("test-verify" in jobs)
    fallback = f"${{{{ inputs.linux_shard_count || '{DEFAULT_LINUX_SHARD_COUNT}' }}}}"
    assert fallback in _named_step(workflow["jobs"]["changes"], "Classify changed paths")["run"]
    dispatch = workflow[True]["workflow_dispatch"]["inputs"]["linux_shard_count"]
    assert dispatch["default"] == str(DEFAULT_LINUX_SHARD_COUNT)
    assert dispatch["default"] in dispatch["options"]


def _scoped_git_value(key: str, cwd: Path) -> str:
    """Return ``<scope>\\t<value>`` Git reports for ``key`` (empty when unset).

    Inherits the test's environment. The literal scope prefix lets callers
    tell a command-scope value from the same value in a host global config.
    """
    result = run_bounded_child(
        ["git", "config", "--show-scope", "--get", key], cwd=cwd, timeout=SUBPROCESS_TIMEOUT_S
    )
    return result.stdout.strip()


def _assert_auto_maintenance_off(cwd: Path) -> None:
    assert _scoped_git_value("maintenance.auto", cwd) == "command\tfalse"
    assert _scoped_git_value("gc.auto", cwd) == "command\t0"


def test_session_git_children_run_without_auto_maintenance(tmp_path: Path) -> None:
    _assert_auto_maintenance_off(tmp_path)


def test_isolated_git_attributes_keeps_auto_maintenance_off(
    tmp_path: Path, isolated_git_attributes: None
) -> None:
    _assert_auto_maintenance_off(tmp_path)


def test_isolated_git_excludes_keeps_auto_maintenance_off_and_strips_other_command_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    from tests.conftest import add_git_command_config

    add_git_command_config(monkeypatch, "core.abbrev", "12")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.bigfilethreshold'='1m'")
    request.getfixturevalue("isolated_git_excludes")
    _assert_auto_maintenance_off(tmp_path)
    assert _scoped_git_value("core.abbrev", tmp_path) == ""
    assert _scoped_git_value("core.bigfilethreshold", tmp_path) == ""


def test_requested_fixture_xdg_config_home_overrides_the_default(
    tmp_path: Path, isolated_git_attributes: None
) -> None:
    from booley.core.user_paths import config_dir

    assert config_dir() == tmp_path / "isolated-xdg" / "booley"


def test_own_empty_global_config_keeps_auto_maintenance_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    own_config = tmp_path / "own-global.config"
    own_config.write_bytes(b"")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(own_config))
    _assert_auto_maintenance_off(tmp_path)


def test_added_command_config_overrides_and_keeps_session_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.conftest import add_git_command_config

    add_git_command_config(monkeypatch, "core.abbrev", "12")
    add_git_command_config(monkeypatch, "gc.auto", "5")
    assert _scoped_git_value("core.abbrev", tmp_path) == "command\t12"
    assert _scoped_git_value("gc.auto", tmp_path) == "command\t5"
    assert _scoped_git_value("maintenance.auto", tmp_path) == "command\tfalse"


def test_session_git_config_is_idempotent_and_keeps_inherited_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.conftest import _disable_git_auto_maintenance_for_children

    # The function writes os.environ directly: register every slot with
    # monkeypatch first so teardown restores what the session had.
    for index in range(3):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{index}", "")
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{index}", "")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.name")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "Inherited")
    _disable_git_auto_maintenance_for_children()
    _disable_git_auto_maintenance_for_children()
    assert os.environ["GIT_CONFIG_COUNT"] == "3"
    assert os.environ["GIT_CONFIG_KEY_0"] == "user.name"
    assert os.environ["GIT_CONFIG_VALUE_0"] == "Inherited"
    assert (os.environ["GIT_CONFIG_KEY_1"], os.environ["GIT_CONFIG_VALUE_1"]) == (
        "maintenance.auto",
        "false",
    )
    assert (os.environ["GIT_CONFIG_KEY_2"], os.environ["GIT_CONFIG_VALUE_2"]) == ("gc.auto", "0")

    # An inherited entry that already has the wanted effective value is not re-added.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "GC.Auto")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "0")
    _disable_git_auto_maintenance_for_children()
    assert os.environ["GIT_CONFIG_COUNT"] == "2"
    assert os.environ["GIT_CONFIG_KEY_1"] == "maintenance.auto"

    # Git reads an empty count as zero.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "")
    _disable_git_auto_maintenance_for_children()
    assert os.environ["GIT_CONFIG_COUNT"] == "2"
