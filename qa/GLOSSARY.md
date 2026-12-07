# Public QA glossary

This is the canonical vocabulary for Booley's public QA missions. Shared
product concepts are defined in the [shared glossary](../docs/GLOSSARY.md).

## Language

**Mission**:
One timeboxed, repeatable bug hunt that exercises Booley against pinned inputs.
It orders Mission Areas by priority but does not certify the product or require
every area to complete.
_Avoid_: Scenario, qualification suite, checklist

**Mission Area**:
One budgeted focus within a Mission, stating an intent, useful stimuli and
faults, known traps, and any real dependencies. Mission Areas are independent
unless the Mission says otherwise.
_Avoid_: Check, Criterion, protocol stage

**QA Run**:
One execution of a Mission against an exact Booley build on one host and agent
client. It preserves Findings, a running log, owned-resource cleanup state, and
local evidence under its run directory.
_Avoid_: Scenario Run, Qualification, certification

**QA Host**:
A privileged Docker-in-Docker container with its own Docker daemon, `HOME`,
and config home, where a candidate Booley build runs host commands without
replacing the canonical host install. Persistent volumes keep its images and
install for reuse ([RUNBOOK.md](shared/qa-host/RUNBOOK.md)).
_Avoid_: QA VM, candidate host, test daemon

**Operator**:
The agent that executes a QA Run from the host. It drives Booley, records
Findings, and owns the run's cleanup; it starts Developer Agent children but
never does their design work.
_Avoid_: tester, driver, QA agent

**Finding**:
One product, documentation, usability, wish, or QA-mission observation recorded
during a QA Run, with its severity, evidence, and triage outcome.
_Avoid_: ticket, bug report, friction item

**Release Smoke List**:
The small must-pass list run before a release. Unlike a Mission, it has a binary
verdict: every item must pass as documented without a workaround.
_Avoid_: Qualification, Mission, regression suite

**Capability Map**:
The mapping from supported Booley behavior to the Mission Areas that exercise
it. It records QA breadth, not execution evidence and not native RTL coverage.
_Avoid_: Capability Coverage, Coverage Record, coverage result
