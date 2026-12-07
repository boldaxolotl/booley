# Store Coverage Points in immutable SQLite

Status: accepted (2026-12-07)

Coverage Record publication writes a closed, immutable, versioned
`coverage.sqlite` database (`booley.coverage-sqlite/v1`) atomically before the
`coverage.json` (`booley.coverage-record/v1`) commit marker, binding both to the
same record identity and SHA-256 digest.

## Context

Coverage Records can hold tens of thousands of Coverage Points. Reading a
gzip-compressed JSONL point store requires decompressing and decoding the entire
point population into RAM before answering a single overview, filtered page, or
exact-point query.

## Decision

1. **Commit-marker pair.** Publication stages `coverage.sqlite` in rollback
   journal mode with a `STRICT` schema, `application_id = 0x424F4356`, and
   `user_version = 1`. Before hard-linking `coverage.sqlite` into place, the
   publisher verifies the closed staged file has no `-journal`, `-wal`, or
   `-shm` sidecars, has a valid rollback SQLite header, matches the exact DDL
   contract, passes `PRAGMA integrity_check(1)` and `PRAGMA foreign_key_check`,
   and binds `meta` to the record identity and point count. Publication then
   writes `coverage.json` atomically last as the commit marker; if `coverage.json`
   fails to link, `coverage.sqlite` and any sidecars are removed.
2. **Write-once and orphan cleanup.** Publication refuses to overwrite an
   existing `coverage.json` or `coverage.sqlite` (including dangling links)
   before mutating the directory. When neither final file exists, publication
   sweeps orphan staged files and uncommitted SQLite sidecars before staging.
3. **Bounded read-only queries.** Readers authenticate `coverage.json`, reject
   stray SQLite sidecars, verify the rollback header, byte size, and SHA-256
   digest of `coverage.sqlite`, and open the database read-only
   (`?mode=ro&immutable=1`, `PRAGMA query_only = ON`). Rollups are derived in
   SQL and threshold evaluations are re-scored once per validated read session.
   `sqlite3` imports stay confined to `src/booley/flows/sim/coverage_sqlite.py`.
4. **Refusal of unsupported point stores.** Coverage Records that reference
   gzip point stores (`booley.coverage-points/v1` or `booley.coverage-points/v2`)
   are refused with `COV_SCHEMA_VERSION_UNSUPPORTED` naming the Coverage Record
   directory to delete or recollect.

## Considered Options

- Keeping gzip JSONL with a sidecar index was rejected because it duplicates
  storage, requires two formats to authenticate, and cannot serve arbitrary
  filtered pages without decoding the stream.
- Leaving SQLite in WAL mode was rejected because read-only consumers would
  need write access for `-shm`/`-wal` sidecars and a single SHA-256 digest
  would not authenticate the complete database state.

## Consequences

CLI commands, MCP evidence tools, presentation, acceptance projections, and
metrics read validated metadata and bounded point pages directly from
`coverage.sqlite` without loading all points into RAM. Callers that need a
complete `CoverageRecord` object hydrate it explicitly from an open SQLite
query. Pre-cutover gzip-only Coverage Records must be deleted or recollected.
