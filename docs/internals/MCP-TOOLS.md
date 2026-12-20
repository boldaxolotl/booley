# MCP Tools: Architecture, Execution, and Extension

This guide explains how Booley's MCP tools are discovered, called, and turned
into evidence, and how to add a [Custom Flow](../GLOSSARY.md#flows-eda-tools-and-mcp-tools),
Specialist, or other endpoint under `.booley/config/mcp_tools/`. It is for
contributors and agents who change the MCP framework or write a Project
extension. Read [GLOSSARY-MAP.md](../../GLOSSARY-MAP.md) and
[ARCHITECTURE.md](ARCHITECTURE.md) first; this guide assumes their vocabulary.
Neighboring docs own the rest:

| Document | Owns |
|---|---|
| [FLOW_REFERENCE.md](../user/FLOW_REFERENCE.md) and the per-Flow pages | Running built-in Booley Flows and reading their results |
| [FLOW_REPORTS.md](FLOW_REPORTS.md) | Report locations and layout of the built-in Flows |
| [CONFIG.md](../user/CONFIG.md) | Every `booley.toml` key, default, and example |
| [SUPPORTED-EDA-TOOLS.md](../user/SUPPORTED-EDA-TOOLS.md) | Supported EDA tools, provisioning, and their requirements |

Check first whether you need an extension at all. If Booley already supports
the EDA tool, configure the built-in Flow. For a per-test build step, such as a
firmware compile, use
[Pre-Sim Commands](../user/FLOW-SIM.md#pre-sim-commands-flowssimpre_run_commands).
Write an extension for a Project-specific check that no built-in covers (DRC,
protocol compliance, custom lint rules) or for an LLM review with
Project-specific prompting.

## How an MCP call runs

The Developer Agent never starts an EDA program, Project script, or Specialist
itself. It calls an MCP tool inside the Sandbox, and that tool owns the request
schema, execution, and result interpretation. Keeping
that ownership in one place is what lets Booley trust the evidence: the agent
chooses arguments, never verdicts.

Endpoints come in three families:

| Family | Built-in examples | Use it for |
|---|---|---|
| Booley Flow | `sim`, `lint`, `synth`, `fpga`, `mutation` | Deterministic subprocess work whose output becomes evidence |
| Specialist | `reviewer`, `coverage_analyst` | A focused job given to a model with fresh context |
| Direct `McpTool` subclass | none | Any other orchestration |

Built-in and Project endpoints share the base classes, the registry, and the
MCP surface; only their source location differs.

### The common lifecycle

Every call follows the same lifecycle.

1. The registry discovers the implementation and exposes its arguments as an
   MCP schema.
2. The Developer Agent calls it by name; the server validates the arguments.
3. The shared coordinator in `booley.runtime.endpoint_execution` checks Target
   binding and admits the call as a [Job](../GLOSSARY.md#execution), holding
   its Memory Reservation until the call completes.
4. The endpoint runs: a Flow runs its subprocess, a Specialist runs its model
   call, a direct endpoint runs its own code.
5. The endpoint turns the raw output into an outcome (`McpToolResult`).
6. The coordinator records acceptance, persists state and the report, then
   releases admission.

The MCP server, every Flow, and every Specialist refuse to start outside the
Sandbox, so an extension and every subprocess it starts run there too. An
endpoint that needs extra software gets it from a
[custom Sandbox Image](../user/SANDBOX.md#custom-sandbox-image).

### Background Jobs

Every memory-admitted endpoint schema (all built-in Flows, Specialists, and
Custom Flows, plus any `McpTool` whose `_memory_admitted()` is true) exposes an
MCP-only optional numeric `wait_seconds` (`0`–`270`; `270` s stays under the
HTTP layer's ~300 s response cap). The MCP server consumes and strips
`wait_seconds` before building subprocess argv so it never reaches the endpoint
and does not affect duplicate-call matching: `0` returns the `run_id` handoff
immediately, positive values wait up to the clamped duration, and omitting it
uses `BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS` (default `240` s).

Submitting an identical live Job attaches to it: if the Job finishes within the
caller's wait, the call returns the finished result; otherwise it returns an
attached handoff with the existing `run_id`. `QUEUED`, `RUNNING`, attached, and
running `booley_poll` handoff text includes effective `work_dir`, supplied
Target(s), and effective report root (`flow-reports` for Flows,
`mcp-tool-reports` for Specialists and other memory-admitted `McpTool`
endpoints, or explicit `--report-dir`). These running results carry no
`structuredContent`: Claude Code shows the model only `structuredContent` when
it is present, which would hide the next action. The running `booley_poll` card
also says when the poll ran, so unchanged progress does not read as a stalled
Job. Only a finished result, and `booley_report`, attach the report as
`structuredContent`.

## Discovery and visibility

The built-in Flows and Specialists are listed in one static table,
`BUILTIN_ENDPOINTS` in `booley.mcp.registry`, so discovering them neither reads
their source nor imports them. A new built-in needs an entry there, and a test
fails when an entry's metadata differs from its class.

Project endpoints live in `config/mcp_tools/*.py` in the selected Booley
Directory (by default `.booley/config/mcp_tools/`). The registry reads their
metadata from Python source with the standard `ast` module and never imports the
file, so a broken or slow Project module cannot crash or stall discovery. They
are listed after the built-ins. Files whose name starts with `_` are skipped, as
are `base.py`, `specialist.py`, and `registry.py`.

A Project file registers the first class whose direct base is named `BooleyFlow`,
`Specialist`, or `McpTool` and whose `name` and `description` are string
literals. A class that inherits through your own intermediate base is not
found. The protocol utilities (`booley_status`, `booley_poll`,
`booley_cancel`, `booley_targets`, `booley_report`, `booley_measure`, `bwave`,
and `coverage_evidence`) are defined in `booley.mcp.catalog` rather than
discovered.

Discovery is inclusive: every valid implementation is enabled unless
configuration turns it off.

| Endpoint kind | Turned off by |
|---|---|
| Flow (built-in or custom) | `[flows.<name>].enabled = false` |
| Specialist (built-in or custom) | `[specialists.<name>].enabled = false` |
| Direct `McpTool` endpoint | Renaming its file with a leading `_` |
| Protocol utility | Nothing; it has no Project switch |

[CONFIG.md](../user/CONFIG.md#flow-and-specialist-availability-enabled) owns
the exact keys. `booley.toml` tables `[tools]` and `[mcp_tools]` are rejected
with an error that says where each setting goes. Doctor and discovery also
reject a `[specialists.<name>]` table that names no discovered Specialist.

Endpoint names must be unique. The MCP server evaluates discovery,
`[flows.*]` / `[specialists.*]` / `[features].enable`
([Feature Flags](../GLOSSARY.md#configuration)) visibility, and endpoint
schemas once at startup so each server instance validates and serves one fixed
tool catalog without mid-session catalog churn. Discovery refuses a catalog
with two enabled endpoints of the same name, so a custom endpoint that reuses a
built-in name blocks server startup until it is renamed and the server
restarts.

## The Python contract

Import the bases from their defining modules; the package `__init__` files do
not re-export them:

| Class | Import from | Hooks you implement |
|---|---|---|
| `BooleyFlow` | `booley.flows.base` | `_add_args`, `_build_command`, `_interpret_result` (or `_run`) |
| `Specialist` | `booley.specialists.specialist` | `_add_agent_args`, `_build_prompt`, `_interpret_output` |
| `McpTool`, `McpToolResult` | `booley.mcp.base` | `_add_args`, `_run` |

The built-in Flows use a separate `BuiltinFlow` base with typed requests;
`BooleyFlow`, `Specialist`, and
`McpTool` keep the argparse-based contract that Project extensions depend on.

Every implementation declares literal `name` and `description` class
attributes, and endpoints that edit sources declare `code_modifying = True`.

### Common arguments

Every endpoint inherits these arguments and adds only its own:

| Argument | Meaning |
|---|---|
| `-C`/`--project PATH` | Project Root, on the human CLI; MCP and the internal parser use `work_dir` |
| `--report-dir` | Where `report.json` lands |
| `--target` | The Target or Targets to operate on; repeat it or pass a comma-separated list (`self.args.target` holds one comma-separated string, or `""` when optional and omitted). Omitted from the CLI and MCP schema when `accepts_target = False` |

The MCP schema is generated from the same argparse parser, so a new argument
reaches both the CLI and MCP without extra code. An endpoint may supply its
own schema with an `mcp_schema()` method; keep `work_dir` in it: an endpoint whose
schema drops it is unusable from a linked worktree.

Put `booley flow` options such as `-C` before the endpoint name
(`booley flow -C ../other drc_check`): once the CLI reaches an option it does
not know, it stops looking for its own. On the `booley flow` CLI, an option
your endpoint defines under the same spelling as a shared one keeps your
meaning. Over MCP, `wait_seconds` is reserved and stripped by the server on
memory-admitted endpoints (see [Background Jobs](#background-jobs)) and cannot
be reused as a custom endpoint parameter.

### `BooleyFlow`

`BooleyFlow` runs one subprocess per call: override `_add_args` to add
arguments, `_build_command` to return the argument list, and
`_interpret_result` to turn the `SubprocessResult` into an `McpToolResult`. The
base handles the timeout, process-tree cleanup, and output capture. A Flow
that needs more than one subprocess overrides `_run()` instead.
`_load_flow_config(name, work_dir)` from `booley.flows.flow_config` returns its
`[flows.<name>]` table.

| Class attribute | Default | Meaning |
|---|---|---|
| `target_required` | `True` | Requires `--target` on the CLI and `target` in the MCP schema when `accepts_target` is `True` (defaults to `False` on `Specialist` and direct `McpTool` subclasses); set `False` to make `--target` optional (`self.args.target` becomes `""` when omitted) |
| `accepts_target` | `True` | Registers `--target` on the CLI and `target` in the MCP schema (shared across all endpoints); set `False` to omit `--target` from both and reject it during argument parsing (`self.args` has no `target` attribute; `target_required` has no effect) |
| `non_persisting_dry_run` | `False` | When `True` and `self.args.dry_run` is truthy, skips Job admission, `build/` directory creation, Flow-start state cleanup, and `report.json` persistence |

For a targetless Custom Flow that never operates on a Target, set
`accepts_target = False` so callers cannot pass a stray `--target`. Use
`target_required = False` instead when `--target` is optional and the Flow
supports both targeted and targetless runs.

Unlike built-in Flows, `BooleyFlow` does not inherit `--dry-run`. To support
dry runs in a Custom Flow, register `--dry-run` in `_add_args`:

```python
def _add_args(self, parser):
    parser.add_argument(
        "--dry-run", action="store_true", help="Validate inputs without running the check"
    )
```

Because MCP schemas are extracted from the argparse parser, this also exposes a
boolean `dry_run` parameter (default `False`) over MCP. Handle
`self.args.dry_run` either by passing a dry-run flag to the subprocess in
`_build_command()` or by overriding `_run()` to return an `McpToolResult`
directly without starting a subprocess (returning `[]` from `_build_command()`
fails with `EXIT_ERROR`, `"No command to execute"`). Set
`non_persisting_dry_run = True` on the class if dry runs should skip Job
admission and report persistence like built-in Flows.

Booley points Python bytecode and pytest caches for Project endpoints and their
subprocesses at runtime storage, so a Custom Flow must not depend on cache
files in the source checkout.

### `Specialist`

The `Specialist` base runs the model call: override `_add_agent_args` to add
arguments, `_build_prompt` to build the prompt, and `_interpret_output` to turn
the model output into an `McpToolResult`. Do not
override `_add_args`; the base uses it to register `--instruction`,
`--transcript-dir`, `--max-turns`, and `--timeout`, then calls
`_add_agent_args`.

| Class attribute | Meaning |
|---|---|
| `default_timeout`, `min_timeout` | Default and minimum model-call timeout, in seconds (1800 and 600) |
| `agent_capabilities` | Agent CLI capabilities the model may use, such as `["Read", "Grep", "Glob"]`; shapes Claude's agent loop, does not enforce file access |
| `workspace_access` | `"read_write"` (default) or `"read_only"`, which runs the model on a disposable snapshot |

The parsed timeout is `self.args.timeout_ms`, in milliseconds; for a
seconds-based `AgentCallParams`, use `self.timeout_seconds()`, which rounds up.
`--max-turns` and `--timeout` are human CLI controls and never appear in a
Specialist's MCP schema, even one from `mcp_schema()`.

A built-in Specialist's model comes from its `[models]` key. For model pins,
`[models]` accepts only built-in Specialist names, so a Project Specialist
always runs on the built-in Specialist model of the first usable Agent CLI
(Claude Code before Codex).

### Direct `McpTool` subclasses

A direct subclass implements `_add_args` and `_run()` and returns an
`McpToolResult`. Prefer `BooleyFlow` for a deterministic subprocess: it gets
the Flow's admission and timeout handling for free.

### `McpToolResult`

```python
McpToolResult(
    exit_code: int = 0,             # 0 = met, 1 = ran and unmet, 2 = could not reach a verdict
    detail: dict = {},              # structured evidence, written into report.json
    report_text: str = "",          # human-readable output, usually a log tail
)
```

Import `EXIT_ERROR` (2) and `EXIT_FAILURE` (1) from `booley.mcp.base` next to
it. Keep 1 and 2 apart: 1 says the design failed the check, 2 says the check
itself could not run, and only 1 may count against the design.

The `Specialist` base fills the token and cost fields, and the base class adds
`lines_added`/`lines_removed` for code-modifying endpoints.

### `code_modifying`

The report of a run of an endpoint with `code_modifying = True` carries
`lines_added` and `lines_removed`, counted from the commits the run made.

## Write a custom endpoint

Pick the base from the table above, implement only its hooks, and save the file
under `config/mcp_tools/` in the selected Booley Directory. The file is the
registration.

### Example: a `BooleyFlow`

This Flow runs a Project DRC script and keeps a broken checker apart from a
failing design:

```python
# .booley/config/mcp_tools/drc_check.py
import sys

from booley.flows.base import BooleyFlow, SubprocessResult
from booley.mcp.base import EXIT_ERROR, McpToolResult


class DrcCheckFlow(BooleyFlow):
    name = "drc_check"
    description = "Run project DRC rules against RTL"
    code_modifying = False

    def _add_args(self, parser):
        parser.add_argument("--rule-set", default="default")

    def _build_command(self):
        return [sys.executable, "scripts/run_drc.py", "--rules", self.args.rule_set]

    def _interpret_result(self, result: SubprocessResult) -> McpToolResult:
        evidence = "\n".join(part for part in (result.stdout, result.stderr) if part)

        # Contract of scripts/run_drc.py: 0 = clean, 1 = violations;
        # every other code means the checker itself could not run.
        if result.timed_out or result.returncode not in {0, 1}:
            return McpToolResult(
                exit_code=EXIT_ERROR, report_text=(evidence or "DRC command could not run")[-2000:]
            )

        passed = result.returncode == 0
        return McpToolResult(exit_code=0 if passed else 1, report_text=evidence[-2000:])


if __name__ == "__main__":
    DrcCheckFlow().cli()
```

### Example: a `Specialist`

```python
# .booley/config/mcp_tools/protocol_reviewer.py
from booley.specialists.specialist import Specialist
from booley.mcp.base import EXIT_ERROR, McpToolResult


class ProtocolReviewerSpecialist(Specialist):
    name = "protocol_reviewer"
    description = "LLM-powered protocol compliance review"
    code_modifying = False
    agent_capabilities = ["Read", "Grep", "Glob"]
    workspace_access = "read_only"

    def _add_agent_args(self, parser):
        parser.add_argument("--scope", required=True, nargs="+")

    def _build_prompt(self):
        return (
            f"Review protocol compliance for: {' '.join(self.args.scope)}. "
            "End with exactly VERDICT: COMPLIANT or VERDICT: NON_COMPLIANT."
        )

    def _interpret_output(self, output: str, structured: dict | None) -> McpToolResult:
        lines = {line.strip() for line in output.splitlines()}
        if "VERDICT: COMPLIANT" in lines:
            passed = True
        elif "VERDICT: NON_COMPLIANT" in lines:
            passed = False
        else:
            return McpToolResult(
                exit_code=EXIT_ERROR, report_text="Specialist returned no valid VERDICT line"
            )
        return McpToolResult(exit_code=0 if passed else 1, report_text=output[-3000:])


if __name__ == "__main__":
    ProtocolReviewerSpecialist().cli()
```

### Read-only Specialists and source isolation

Set `workspace_access = "read_only"` to keep a Specialist from changing the
worktree. Booley then runs its model against a disposable snapshot of the
worktree's tracked and ordinary untracked files, uncommitted edits included, so
an interactive review sees the code on screen rather than only `HEAD`. The
model may write inside the snapshot; Booley discards it after the call and
maps snapshot paths in the result back to real worktree paths. Git-ignored
files and symlinks that point outside the worktree are left out.

The snapshot is the write boundary for both Agent CLIs. `agent_capabilities`
only narrows Claude's agent loop, and Claude treats that list as advisory when
it runs without permission prompts; Codex has no equivalent. So a custom
Specialist becomes read-only through `workspace_access`, not through a
capability list. Built-in Specialists may still deny Claude capabilities as an
extra layer: the Reviewer denies `Bash`, `BashOutput`, `KillShell`, `Write`,
`Edit`, `MultiEdit`, `NotebookEdit`, `Task`, `WebFetch`, `WebSearch`, and
`SlashCommand`.

[Specialist Source Isolation](../GLOSSARY.md#flows-eda-tools-and-mcp-tools)
uses the same snapshot. A Specialist whose `_workspace_isolation_category()`
returns a category works on a copy without the opposite category's sources;
shared paths stay visible and the real worktree keeps every file.
`workspace_access = "read_only"` alone hides nothing.

### Try it

Restart the MCP server or Sandbox so
[startup discovery](#discovery-and-visibility) registers the new endpoint,
applies visibility rules, and extracts its schema. Edits to an
already-registered custom endpoint's Python body execute from disk against its
startup schema. Then ask the Developer Agent to run it as you would a built-in:

- *"Run `drc_check` on the `variant_a` Target with the signoff rule set."*
- *"Ask `protocol_reviewer` to check `rtl/axi_slave.sv`."*

The agent selects the arguments and invokes the MCP tool, and the verdict comes
back to the session.

To take the agent out of the loop while you debug arguments or result
handling, run the endpoint from a Sandbox terminal
([entering the Sandbox](../user/SANDBOX.md#entering-the-sandbox)):

```bash
booley flow drc_check --target variant_a --rule-set signoff
booley specialist protocol_reviewer --scope rtl/axi_slave.sv
```

A direct `McpTool` endpoint has no CLI command; exercise it through the agent.
CLI runs write reports to the checkout's
Booley Directory (`build/flow-reports/` for Flows, `build/mcp-tool-reports/` for
Specialists) unless you pass `--report-dir`, and return the usual exit codes.

### Where its output goes

A Developer Agent's MCP server writes its logs under
`common/job_logs/<session-id>/` in the Main Booley Directory. Use the paths
the result returns rather than
guessing.

If a custom endpoint does not appear, check its syntax and literal metadata,
check that its `[flows.<name>]` or `[specialists.<name>]` table does not
disable it, run `booley doctor`, and restart the MCP server or Sandbox.

## Validation and diagnostics

Shared validation in `booley.mcp.endpoint_validation` checks custom endpoint
metadata; `booley doctor` runs it alongside its Project checks. None of these
replaces running the endpoint on a real case.

To validate a new endpoint:

1. Run `booley doctor` and fix every endpoint finding.
2. Restart the MCP server or Sandbox and confirm the endpoint is listed.
3. Run it through the Developer Agent on a known-good and a known-bad case.
4. Run a Flow with `booley flow` or a Specialist with `booley specialist` and
   confirm exit 0, 1, and 2 mean met, unmet, and could not reach a verdict.
