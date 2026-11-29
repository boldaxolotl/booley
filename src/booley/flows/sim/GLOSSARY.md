# Simulation Coverage glossary

This is the canonical vocabulary for measuring and evaluating RTL coverage from
Simulation Flow runs, for contributors and agents working on coverage
collection, waivers, and the Coverage Analyst. Shared terms such as
**Simulation Record**, **Target**, and **Specialist** are
defined in the [shared glossary](../../../../docs/GLOSSARY.md).

## Language

**Coverage Record**:
One durable native RTL coverage record for exactly one Target in one Simulation
Flow invocation; a [Simulation Record](../../../../docs/GLOSSARY.md) may contain
a Coverage Record.
_Avoid_: Coverage Campaign, coverage collection, latest coverage, waveform score

**Coverage Point**:
One losslessly identified native RTL coverage measurement point.
_Avoid_: signal score, source-line identity

**Coverage Window**:
The simulation interval in which native counters contribute to a Coverage Record.
_Avoid_: waveform slice

**Coverage Criterion**:
A Target-bound coverage evaluation policy combining native metric thresholds
with an exact test suite.
_Avoid_: Analyst score, inferred coverage goal

**Waiver Set**:
The project-wide set of coverage waivers a Target's evaluation applies, approved
by merging the change that adds them.
_Avoid_: Approved Waiver Set, cached LLM waivers

**Waiver Candidate**:
A point the Coverage Analyst suggests waiving, with its reason and evidence, as
advice that nothing records.
_Avoid_: approved waiver, automatic exclusion, pending waiver

**Coverage Analyst**:
A Specialist that explains one Coverage Record and may suggest Waiver Candidates
as advice; its model only reads evidence.
_Avoid_: coverage scorer, waveform coverage engine
