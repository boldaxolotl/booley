# Record coverage waivers as per-point entries approved by merging

Status: accepted (2026-11-29)

A coverage waiver excludes one Coverage Point from coverage measurement, so
it can make a failing coverage metric pass. An approval stamp in the waiver
itself proves nothing: the Developer Agent can write who approved, when and
where as easily as a person can. What does work is a person reading the diff
before it merges. A waiver should also be bound to its own point's source,
not to the whole RTL file, and when that source changes it should fail
visibly without taking other waivers with it.

## Decision

- **Files.** There is one waiver file per RTL file. Its path mirrors the RTL
  file's path under the configured waiver directory and repository anchor.
- **Approval is merging.** A waiver takes effect when the change that adds
  it merges; the person who reads that diff is the control. Booley records no
  approver, approval time or approval reference.
- **Entries.** An entry holds the Coverage Point id, an optional Target, a
  reason, a required justification, and a digest of the point's own source
  line or lines. Without a Target the entry applies wherever that exact point
  exists; with one, only in that Target. There is no instance field, because
  the point id already carries the instance hierarchy. There is no proof
  field and there are no proof files.
- **Printed digests.** Wherever Booley lists points for writing waivers, it
  prints each point's digest next to its id, so authors copy the digest
  rather than compute it.
- **Stale entries.** An entry whose point is gone, or whose line digest
  changed, is reported by name and ignored. Only that entry is lost; every
  other waiver of the Target stays in force. A waiver file that cannot be
  read, or whose entries do not have the entry shape, is still an error.
- **Measurement Report.** The report lists waivers added and removed against
  the Base, marked like a loosened rule. It never blocks on them.
- **Coverage Analyst.** It stays a Specialist. Its Waiver Candidates are
  advice that a person or the Developer Agent turns into entries.
- **Conversion.** A one-time command converts approval-record files. It
  carries over only the entries whose recorded whole-file source digest still
  matches the RTL file, and drops and reports the rest. The reader refuses
  the old format with an error that names that command.

## Considered Options

- **An instance-scope field.** Rejected: the point id already carries the
  instance hierarchy.
- **A whole-file source digest.** Rejected: any edit to the RTL file makes
  every waiver of the file stale.
- **Optional proof references.** Rejected: Booley has no formal Flow to
  produce a proof, and the justification is what a reviewer reads.
- **Reading old files and ignoring the dropped fields.** Rejected: it would
  silently trust entries bound to a whole file as per-point entries.

## Consequences

- A point id embeds its line and column, so an edit that shifts lines makes
  the waivers of the points below it stale too. This is accepted: each such
  entry is reported by name and costs only itself.
- A waiver is as strong as the review of the change that merges it. The
  added and removed waivers in the Measurement Report show that reviewer
  what changed.
