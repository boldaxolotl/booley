# Bind Coverage Analysis to budgeted evidence

Status: accepted (2026-12-07)

The Coverage Analyst model receives a compact immutable Coverage Record
reference and one record-scoped, read-only `coverage_evidence` MCP tool. It
serves bounded `overview`, filtered/paged `points`, exact-point `source`, and
`zero_point_sources` views from a validated `coverage.sqlite` database
([ADR 0103](0103-store-coverage-points-in-immutable-sqlite.md)); point responses
preserve the complete disposition, including the reason and justification of the
waiver entry that excludes a point. Each response and the whole analysis session
have byte budgets, and the report records the retrieval scope and exact point
identifiers used.

## Considered Options

- Embedding the complete Coverage Record and verified source closure in the
  prompt was rejected because valid collected records can exceed the model
  backend's input limit before analysis starts.
- Passing a filesystem path without a scoped query interface was rejected
  because it grants the model more authority than analysis needs and does not
  bound retrieval.
- Loading the entire point population into RAM before serving pages was
  rejected because large Coverage Records exhaust host memory even when the
  analyst inspects only a bounded subset of points.
- Summary-only analysis was rejected because recommendations and Waiver
  Candidates require exact, source-bound Coverage Point references.

## Consequences

The host authenticates the Coverage Record manifest, sibling `simulation.json`
checkpoint, and `coverage.sqlite` digest before model invocation, then binds the
open read-only SQLite query to an isolated evidence session. Persisted Coverage
Records produce `booley.coverage-analysis/v4` reports that retain the manifest
and point-store digest instead of duplicating every point; the in-memory
compatibility seam produces `booley.coverage-analysis/v3`. Queries execute
directly against indexed SQLite tables with bounded page sizes and encode only
returned pages, keeping memory proportional to the requested page rather than
total point count. The model has no general filesystem or execution MCP tools.
An exhausted evidence or model-context budget fails with an actionable
diagnostic, while the audit makes partial analysis explicit rather than implying
every point was inspected. The Analyst records nothing: its Waiver Candidates
are advice, as
[ADR 0097](0097-record-coverage-waivers-as-per-point-entries-approved-by-merging.md)
decides.
