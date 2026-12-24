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

1. **Commit-marker pair.** Publication stages `coverage.sqlite` with journaling
   disabled to produce a rollback-format (non-WAL), `STRICT`, versioned SQLite
   database. The publisher closes and syncs the
   staged file and records its size and SHA-256 digest in `coverage.json`; it
   does not re-validate the content it just wrote. Publication then writes `coverage.json`
   atomically last as the commit marker; if `coverage.json` fails to link,
   `coverage.sqlite` and any sidecars are removed.
2. **Write-once and orphan cleanup.** Publication refuses to overwrite an
   existing `coverage.json` or `coverage.sqlite` (including dangling links)
   before mutating the directory. When neither final file exists, publication
   sweeps orphan staged files and uncommitted SQLite sidecars before staging,
   and refuses to expose `coverage.sqlite` beside any remaining sidecar entry.
3. **Bounded read-only queries.** Booley writes both files, so a reader
   checks only what an incomplete copy or another Booley version can break: the
   `coverage.json` schema and structure, the byte size of `coverage.sqlite`, and
   its `user_version`. It opens the database in read-only immutable mode and
   uses the stored rollups and evaluation. A malformed file, found on open or by
   a query, is refused with the file's path and the remedy. Coverage `sqlite3`
   imports stay confined to the coverage SQLite backend.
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

CLI commands and MCP evidence tools read metadata and bounded point pages from
`coverage.sqlite` without loading all points into RAM. The run that publishes a
Coverage Record hands its metadata in memory to acceptance, presentation and
metrics. Damage that keeps the file size and leaves SQLite's pages readable is
not detected; the recorded digest lets a person check for it.
