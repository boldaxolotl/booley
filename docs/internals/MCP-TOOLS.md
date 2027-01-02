# MCP Tools: custom extensions

How to add a [Custom Flow](../GLOSSARY.md#flows-eda-tools-and-mcp-tools),
Specialist, or other endpoint under `.booley/config/mcp_tools/`, for
contributors and agents who know [GLOSSARY-MAP.md](../../GLOSSARY-MAP.md) and
[ARCHITECTURE.md](ARCHITECTURE.md). Running built-in Flows is in
[FLOW_REFERENCE.md](../user/FLOW_REFERENCE.md), and every `booley.toml` key is
in [CONFIG.md](../user/CONFIG.md).

Check first whether you need an extension at all. If Booley already supports
the EDA tool, configure the built-in Flow; for a per-test build step, use
[Pre-Sim Commands](../user/FLOW-SIM.md#pre-sim-commands-flowssimpre_run_commands).
Write an extension for a Project-specific check that no built-in covers, or for
an LLM review with Project-specific prompting.

The Developer Agent never starts an EDA program or Specialist itself: it
chooses arguments, never verdicts.

| Family | Built-in examples | Use it for |
|---|---|---|
| Booley Flow | `sim`, `lint`, `synth`, `fpga`, `mutation` | Deterministic subprocess work whose output becomes evidence |
| Specialist | `reviewer`, `coverage_analyst` | A focused job given to a model with fresh context |
| Direct `McpTool` subclass | none | Any other orchestration |

In one call, the Developer Agent calls the endpoint, the server validates the
arguments, the coordinator admits a [Job](../GLOSSARY.md#execution), the
endpoint runs and interprets its output, and the coordinator records the result.
Everything runs inside the Sandbox; for extra software, use a
[custom Sandbox Image](../user/SANDBOX.md#custom-sandbox-image).

## Running Job results

The `QUEUED` or `RUNNING` handoff, the attached handoff, and a `booley_poll`
of a running Job carry text only, never `structuredContent`. Claude Code shows
the model only `structuredContent` when it is present, which would hide the next
action. Every running `booley_poll` reply also says when the poll ran, so
unchanged progress does not read as a stalled Job.

## Finished Flow results

The finished result of a built-in or Custom Flow carries text only, whether it
passed, failed, or ended in an error. After the output, a `files` section names
the run's numbered `report.json`, once, and the folders and logs an agent opens
next, such as a `synth` Target's build and timing folders. A run killed before
its report names its `progress.json` instead; a run that left neither has no
section. Cutting long output never removes these paths. Booley shows only the
last of a Job's repeated queue lines; `job.log` keeps them all.

A Custom Flow's `detail` is in its report file, not in the result. Put what the
agent must see at once in `report_text`.

## Structured results

A finished Specialist or `measure` result and the result of any other endpoint
that is not a Flow attach the report as `structuredContent`. Claude Code shows
the model only that payload when it is present, so a result that carries it also
carries every text block, in order, in its leading `text` field: the health
warning, the poll head, the card, the still-running list, and the unread-Job
notice. The report fields follow it.
`booley.mcp._bootstrap.call_registered_tool` copies the blocks once the response
is final, so a new endpoint or text step needs nothing more. Past the 64 KB
budget, Booley trims the report first: the report body, then artifact pointers
(counted in `omitted_artifact_entries`). The text and the `run_id` stay, so the
payload can exceed the budget by the text's excess plus 4 KB.

## Fetched reports

A `booley_report` result carries text only, for a report of any endpoint,
whether that run passed or failed: the header fields with the `run_id`, the
`report_text`, the path of the report file it read, and the report's `detail`
as JSON. The next run of an endpoint replaces its `<endpoint>.json`, so compare
the `run_id` before you open that file. For a `sim` report, `detail` leaves
out per-Test-Run metrics, the Pre-Sim preview, and most of each passing record;
the record's `run_logs` lists up to eight run logs per Target and counts the
rest in its `omitted`. The text stays within 64 KB: past it, the artifact paths
replace `detail`, and past it again, only the end of `report_text` stays. A line
says what was left out.

## Discovery and visibility

Put a Project endpoint in `config/mcp_tools/*.py` in the selected Booley
Directory; the file is the registration. The `booley.mcp.registry` module
docstring states what is discovered.

| Endpoint kind | Turned off by |
|---|---|
| Flow (built-in or custom) | `[flows.<name>].enabled = false` |
| Specialist (built-in or custom) | `[specialists.<name>].enabled = false` |
| Direct `McpTool` endpoint | Renaming its file with a leading `_` |
| Protocol utility | Nothing; it has no Project switch |

[CONFIG.md](../user/CONFIG.md#flow-and-specialist-availability-enabled) owns
the exact keys.

## The Python contract

| Class | Import from | Hooks you implement |
|---|---|---|
| `BooleyFlow` | `booley.flows.base` | `_add_args`, `_build_command`, `_interpret_result` (or `_run`) |
| `Specialist` | `booley.specialists.specialist` | `_add_agent_args`, `_build_prompt`, `_interpret_output` |
| `McpTool`, `McpToolResult` | `booley.mcp.base` | `_add_args`, `_run` |

Each class's docstring is the contract.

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

## Try it

Restart the MCP server or Sandbox so
[startup discovery](#discovery-and-visibility) registers the endpoint. Edits to
a registered endpoint's Python body then execute from disk against its startup
schema. Ask the Developer Agent, for example *"Run `drc_check` on the
`variant_a` Target with the signoff rule set."* To debug without the agent, run
it from a
[Sandbox terminal](../user/SANDBOX.md#entering-the-sandbox):

```bash
booley flow drc_check --target variant_a --rule-set signoff
booley specialist <name> --help
```

Put `booley flow` options such as `-C` before the endpoint name. A direct
`McpTool` endpoint has no CLI command. CLI runs write reports under
`build/flow-reports/` (Flows) or `build/mcp-tool-reports/` (Specialists) unless
you pass `--report-dir`. A Developer Agent's MCP server logs under
`common/job_logs/<session-id>/` in the Main Booley Directory; use the paths the
result returns.

## Validation and diagnostics

`booley doctor` checks custom endpoint metadata, but it does not replace running
the endpoint on a real case:

1. Run `booley doctor` and fix every endpoint finding.
2. Restart the MCP server or Sandbox and confirm the endpoint is listed. If it
   is not, check its syntax, literal metadata, and enablement.
3. Run it through the Developer Agent on a known-good and a known-bad case.
4. Run it with `booley flow` or `booley specialist` and confirm exit 0, 1, and 2
   mean met, unmet, and could not reach a verdict.
