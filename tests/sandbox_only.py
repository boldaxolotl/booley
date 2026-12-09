"""Registry of Sandbox-only tests, skipped on Windows.

Booley runs on a Windows host only for ``HOST`` and ``EITHER`` commands (see
``COMMAND_LOCATIONS`` in ``booley.harness.booley``); Booley Flows, Specialists, MCP
tools, the Dashboard, and worktree code run inside the Sandbox, a Linux container.
Windows CI therefore skips tests whose subject only runs there, and Linux CI runs them all.

This registry is the only place that applies the ``sandbox_only`` marker; the guard in
``tests/architecture/test_sandbox_only_tests.py`` rejects any other use and fails when a
module a host command can import is covered only by Sandbox-only tests. Mark by subject: the
module a test exercises. A test that exercises host-reachable code stays on Windows.
See ``.github/ci/README.md#sandbox-only-tests``.
"""

from __future__ import annotations

import sys

import pytest

SKIP_REASON = (
    "sandbox_only: exercises Sandbox-only code, which never runs on a Windows host; "
    "runs on Linux CI"
)

# Repository-relative test directories (trailing "/") and test modules that are Sandbox-only.
SANDBOX_ONLY_PATHS: tuple[str, ...] = (
    # Mutation Flow runtime (generation, variant builds, interruption handling): Sandbox-only.
    "tests/flows/mutation/test_runtime_inputs.py",
    "tests/flows/mutation/test_variant_flow.py",
    "tests/flows/mutation/test_variant_interruptions.py",
    # Simulation Flow runtime (records, builds, coverage, backends): `booley flow sim` is a
    # Sandbox command. The host imports flows.sim.flow and its modules only to print endpoint
    # help and never executes the runtime, so tests of that runtime stay Sandbox-only. Tests of
    # what the host does run (help text, argument parsing, config loaders) stay on Windows.
    "tests/flows/sim/backends/test_cocotb_run.py",
    "tests/flows/sim/backends/test_declared_trace_streams.py",
    "tests/flows/sim/backends/test_iverilog_run.py",
    "tests/flows/sim/backends/test_supervision.py",
    "tests/flows/sim/backends/test_trace_finalization.py",
    "tests/flows/sim/backends/test_trace_freshness.py",
    "tests/flows/sim/backends/test_verilator_run.py",
    "tests/flows/sim/test_build_failure_reporting.py",
    "tests/flows/sim/test_cocotb.py",
    "tests/flows/sim/test_defensive_contracts.py",
    "tests/flows/sim/test_direct_test_run_rows.py",
    "tests/flows/sim/test_elab_only.py",
    "tests/flows/sim/test_endpoint_record_lifecycle.py",
    "tests/flows/sim/test_isolated_sim_headers.py",
    "tests/flows/sim/test_rerun_command_execution.py",
    "tests/flows/sim/test_simulation_record_acceptance.py",
    "tests/flows/sim/test_simulation_record_build_records.py",
    "tests/flows/sim/test_simulation_record_cancellation_cause.py",
    "tests/flows/sim/test_simulation_record_characterization.py",
    "tests/flows/sim/test_simulation_record_cocotb_coverage_items.py",
    "tests/flows/sim/test_simulation_record_crash_matrix.py",
    "tests/flows/sim/test_simulation_record_disclosure_test_runs.py",
    "tests/flows/sim/test_simulation_record_execution_recovery.py",
    "tests/flows/sim/test_simulation_record_file_readers.py",
    "tests/flows/sim/test_simulation_record_lane_pool.py",
    "tests/flows/sim/test_simulation_record_lane_progress.py",
    "tests/flows/sim/test_simulation_record_large_build_output.py",
    "tests/flows/sim/test_simulation_record_protocol_rejections.py",
    "tests/flows/sim/test_simulation_record_run_cwd_preflight.py",
    "tests/flows/sim/test_simulation_record_run_directory_branches.py",
    "tests/flows/sim/test_simulation_record_run_directory_cleanup.py",
    "tests/flows/sim/test_simulation_record_run_lock_unlink_failure.py",
    "tests/flows/sim/test_simulation_record_shared_bundle.py",
    "tests/flows/sim/test_simulation_record_test_runs.py",
    "tests/flows/sim/test_simulation_record_unsupported_formats.py",
    "tests/flows/sim/test_test_run_environment.py",
    "tests/flows/sim/test_test_run_evidence_rows.py",
    "tests/flows/sim/test_test_run_launch.py",
    "tests/flows/sim/test_test_run_resolution_errors.py",
    "tests/flows/sim/test_verilator_build_reuse_engine.py",
    "tests/flows/sim/test_verilator_build_reuse_record.py",
    # Other built-in Flow tests whose subject is MCP adapter or Sandbox-tool plumbing.
    "tests/flows/lint/test_adapters.py",
    "tests/flows/test_string_parameter_eda.py",
    "tests/flows/test_transport_contract.py",
    # MCP server tools and Specialist internals: the MCP server runs only in the Sandbox.
    "tests/mcp_tools/test_application.py",
    "tests/mcp_tools/test_job_lifecycle.py",
    "tests/mcp_tools/test_mcp_dispatch.py",
    "tests/mcp_tools/test_owned_job_poll.py",
    "tests/mcp_tools/test_caller_checkout.py",
    "tests/mcp_tools/test_report_encoding.py",
    "tests/mcp_tools/test_schema_extractor.py",
    "tests/mcp_tools/test_session_attribution.py",
    "tests/mcp_tools/test_session_requests.py",
    "tests/mcp_tools/test_sim_seed_dispatch.py",
    "tests/mcp_tools/test_startup_catalog.py",
    "tests/mcp_tools/test_unread_job_notice.py",
    # Dashboard and MCP probe commands: Sandbox commands.
    "tests/harness/test_dashboard_jobs.py",
    "tests/harness/test_dashboard_run.py",
    "tests/harness/test_dashboard_targets.py",
    "tests/harness/test_mcp_probe.py",
    # In-Sandbox registrars, heartbeat, and MCP transport tests (root and runtime directories).
    "tests/runtime/test_incontainer_gateway_provider.py",
    "tests/test_heartbeat.py",
    "tests/test_incontainer_register.py",
    "tests/test_mcp_server.py",
    "tests/test_mcp_v2_adapter.py",
    # Subjects that run only in the Sandbox: Flow runtimes, Specialists, the MCP server, the
    # Dashboard, bwave, Sandbox images, and in-Sandbox tooling (issue #7174).
    "tests/agent_workspace/test_snapshot_sources.py",
    "tests/bwave/test_cli.py",
    "tests/bwave/test_contract.py",
    "tests/bwave/test_scope_relative_globs.py",
    "tests/bwave/test_session_checkouts.py",
    "tests/bwave/test_sessions.py",
    "tests/bwave/test_view_records.py",
    "tests/bwave/test_waveform_store.py",
    "tests/core/test_build_paths.py",
    "tests/core/test_scope_matching.py",
    "tests/core/test_worktree_lock.py",
    "tests/core/test_worktree_snapshot_links.py",
    "tests/docker/isolation/test_run_isolation_tests.py",
    "tests/docker/test_base_package_inventory.py",
    "tests/docker/test_flexnet_relay_e2e.py",
    "tests/docker/test_reaper.py",
    "tests/docker/test_sandbox_dockerfile.py",
    "tests/docker/test_sandbox_verible_e2e.py",
    "tests/docker/test_sidecar_image_helpers.py",
    "tests/docker/test_verilator_acceptance_helpers.py",
    "tests/docker/test_vivado_mount_e2e.py",
    "tests/docker/test_worktree_mount_paths_e2e.py",
    "tests/eda/provisioning/policies/test_vivado.py",
    "tests/flows/fpga/backends/vivado/test_profile_characterization.py",
    "tests/flows/fpga/test_flow.py",
    "tests/flows/mutation/test_flow.py",
    "tests/flows/mutation/test_memory_claims.py",
    "tests/flows/mutation/test_mutation_variants.py",
    "tests/flows/sim/backends/test_trace_session_monitor.py",
    "tests/flows/sim/test_build_reuse.py",
    "tests/flows/sim/test_build_session.py",
    "tests/flows/sim/test_compiler_cache.py",
    "tests/flows/sim/test_coverage_flow_context.py",
    "tests/flows/sim/test_coverage_waiver_entries.py",
    "tests/flows/sim/test_execution_engine.py",
    "tests/flows/sim/test_execution_freshness.py",
    "tests/flows/sim/test_execution_pre_sim.py",
    "tests/flows/sim/test_ordinary_record_planning.py",
    "tests/flows/sim/test_persisted_test_run_environment.py",
    "tests/flows/sim/test_reservation_shrink_record.py",
    "tests/flows/sim/test_resource_history_keys.py",
    "tests/flows/sim/test_runtime_defensive_paths.py",
    "tests/flows/sim/test_runtime_inputs.py",
    "tests/flows/sim/test_selftest_overlay.py",
    "tests/flows/sim/test_simulation_output_record_names.py",
    "tests/flows/sim/test_simulation_record_artifact_reference.py",
    "tests/flows/sim/test_simulation_record_documents.py",
    "tests/flows/sim/test_simulation_record_flow_planning.py",
    "tests/flows/sim/test_simulation_record_manifest_codec.py",
    "tests/flows/sim/test_simulation_record_names.py",
    "tests/flows/sim/test_simulation_record_parallel_capacity.py",
    "tests/flows/sim/test_simulation_record_reports.py",
    "tests/flows/sim/test_simulation_record_runtime_reads.py",
    "tests/flows/sim/test_verilator_coverage_collector.py",
    "tests/flows/sim/test_verilator_coverage_execution.py",
    "tests/flows/synth/backends/test_pipeline.py",
    "tests/flows/synth/backends/yosys/test_core.py",
    "tests/flows/synth/test_flow.py",
    "tests/flows/synth/test_profile_characterization.py",
    "tests/flows/test_artifacts.py",
    "tests/flows/test_baseline_worktree.py",
    "tests/flows/test_edam.py",
    "tests/flows/test_endpoint_admission.py",
    "tests/flows/test_endpoint_reporting.py",
    "tests/flows/test_flow_base.py",
    "tests/flows/test_flow_report_root.py",
    "tests/flows/test_isolated_build_headers.py",
    "tests/flows/test_job_resources.py",
    "tests/flows/test_plan.py",
    "tests/flows/test_progress_lifecycle.py",
    "tests/flows/test_run_log.py",
    "tests/flows/test_source_fingerprint_campaign.py",
    "tests/flows/test_tool_runs.py",
    "tests/golden/test_golden_verible_node.py",
    "tests/harness/test_checkout_flow.py",
    "tests/harness/test_checkout_flow_inputs.py",
    "tests/harness/test_dashboard_web.py",
    "tests/harness/test_dashboard_web_status.py",
    "tests/harness/test_dashboard_web_waveform_engine.py",
    "tests/harness/test_dashboard_web_waveform_load.py",
    "tests/harness/test_mcp_config.py",
    "tests/harness/test_measure_children.py",
    "tests/harness/test_measure_children_flows.py",
    "tests/harness/test_measure_command_flows.py",
    "tests/harness/test_runtime_attachment.py",
    "tests/harness/test_sandbox_init.py",
    "tests/harness/test_standalone_job.py",
    "tests/harness/test_standalone_worker.py",
    "tests/harness/test_t3code_codex_launcher.py",
    "tests/harness/test_text_only_agent.py",
    "tests/mcp_tools/test_coverage_analyst.py",
    "tests/mcp_tools/test_handle_pruning.py",
    "tests/mcp_tools/test_review_change.py",
    "tests/mcp_tools/test_review_tool.py",
    "tests/mcp_tools/test_specialist_resources.py",
    "tests/mcp_tools/test_specialist_watchdog.py",
    "tests/mcp_tools/test_specialist_workspace.py",
    "tests/mcp_tools/test_target_campaign_aggregation.py",
    "tests/qa/test_coverage_fault_boundaries.py",
    "tests/qa/test_coverage_measurements.py",
    "tests/qa/test_coverage_provider_fixture.py",
    "tests/qa/test_coverage_record_faults.py",
    "tests/qa/test_picorv32_simulation_record_fixture.py",
    "tests/qa/test_simulation_record_batch_mcp_fixtures.py",
    "tests/qa/test_simulation_record_shared_bundle_fixtures.py",
    "tests/qa/test_submodule_fixture.py",
    "tests/qa/test_uart_evaluator.py",
    "tests/review/test_declared_reviews.py",
    "tests/review/test_review_verify.py",
    "tests/runtime/test_commit_export.py",
    "tests/runtime/test_endpoint_execution.py",
    "tests/runtime/test_execution_identity.py",
    "tests/runtime/test_execution_ports.py",
    "tests/runtime/test_execution_recovery.py",
    "tests/runtime/test_execution_supervisor.py",
    "tests/runtime/test_gateway_token_command.py",
    "tests/runtime/test_git_commit_scope.py",
    "tests/runtime/test_handles.py",
    "tests/runtime/test_incontainer_git_identity.py",
    "tests/runtime/test_inspection_interactive_git.py",
    "tests/runtime/test_inspection_runtime_failures.py",
    "tests/runtime/test_job_artifacts.py",
    "tests/runtime/test_job_observation.py",
    "tests/runtime/test_memory_budget.py",
    "tests/runtime/test_pinned_history.py",
    "tests/runtime/test_private_codex_home_contract.py",
    "tests/smoke/test_codex_text_only_smoke.py",
    "tests/smoke/test_project_alias_smoke.py",
    "tests/smoke/test_scaffold_sim_smoke.py",
    "tests/smoke/test_seeded_test_runs_smoke.py",
    "tests/smoke/test_verilator_compiler_cache_smoke.py",
    "tests/smoke/test_verilator_coverage_collector_smoke.py",
    "tests/test_fusesoc_launcher.py",
    "tests/test_job_slot_lane_step_machine.py",
    "tests/test_job_slots.py",
    "tests/test_native_bwave_resolution.py",
    "tests/test_native_crash_dumpable.py",
    "tests/test_source_map_from_core.py",
)

# Test modules inside a SANDBOX_ONLY_PATHS directory that stay on Windows because they cover
# host-reachable source: the module, and the host root that reaches it (or why it is kept).
WINDOWS_HOST_TESTS: tuple[str, ...] = ()


def is_sandbox_only(relative_path: str) -> bool:
    """True when the repository-relative test path is registered as Sandbox-only."""
    if relative_path in WINDOWS_HOST_TESTS:
        return False
    return any(
        relative_path.startswith(entry) if entry.endswith("/") else relative_path == entry
        for entry in SANDBOX_ONLY_PATHS
    )


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Mark registered tests; skip them on Windows.

    Runs before the CI shard plugin so its balancing sees the skip.
    """
    skip = pytest.mark.skip(reason=SKIP_REASON)
    for item in items:
        if is_sandbox_only(item.path.resolve().relative_to(config.rootpath.resolve()).as_posix()):
            item.add_marker(pytest.mark.sandbox_only)
            if sys.platform == "win32":
                item.add_marker(skip)
