# Select one PDK per Project for synthesis

Status: accepted (2026-12-22). Decided in
[#3599](https://github.com/boldaxolotl/booley/issues/3599).

## Context

The `synth` Flow maps every Target onto Nangate45, and about 17 modules name
its files and cells. Nangate45 allows only non-commercial use and restricts
comparisons with other libraries, which is an awkward base for a tool that
reports area and Fmax. Users who target an open shuttle get numbers for a
library they will not use, and there is no supported way in for another one.

## Decision

- **A Project selects one PDK** with `[flows.synth] pdk`. The default,
  `nangate45`, keeps existing numbers. An unknown id fails configuration
  loading and lists the known ids. A per-Target override waits until a
  Project needs to compare two PDKs.
- **One description per PDK owns everything PDK-specific:** Liberty files
  (a list, because some libraries split them), tech and cell LEF, wire RC,
  OpenROAD conventions, the ABC exclusions, the Liberty units, the reference
  NAND2 cell, and its pinned, checksummed source and license. No other
  synthesis module names a PDK's files or cells.
- **The PDK id travels with every result:** the recipe and fingerprint, the
  OpenROAD reuse key, result JSON and the verdict card. A recipe recorded
  before this change reads as `nangate45`, so existing results stay reusable.
  `--baseline` builds with the same PDK.
- **A Gate Equivalent is the selected PDK's own NAND2.** kGE is shown with
  its PDK id and is not normalized across nodes.
- **PDKs are downloaded, not baked into the Sandbox Image.** Host Bootstrap
  prepares only `nangate45`, because it cannot read Project state
  ([ADR 0056](0056-separate-host-bootstrap-from-project-initialization.md)).
  The host part of Project Initialization fetches any other selected PDK into
  the same per-user cache. Doctor reports a missing or damaged selected PDK.
- **A Sandbox mounts only the selected PDK**, read-only, at `/opt/pdk/<id>`.
  Nangate45 moves there from its split layout, and issued Sandbox specs are
  migrated when they are rebuilt. `/opt/pdk` is the default root on every
  platform, because synthesis runs only in the Sandbox.
- **The work lands on one integration branch** and merges to `main` once,
  without a Feature Flag, while the 0.7.0 minor release is prepared
  ([ADR 0095](0095-gate-major-features-behind-feature-flags.md) allows that).
  The first PDKs after Nangate45 are `sky130hd`, `ihp-sg13g2` and `asap7`.

## Considered options

- **Host config lists the PDKs Host Bootstrap fetches:** a second selection
  that duplicates the Project setting.
- **Bake permissively licensed PDKs into the Sandbox Image:** every user pays
  the image size for PDKs they never select, and a PDK pin update would need
  an image rebuild. Revisit only if setup time or offline use demands it.
- **Mount the whole PDK cache:** exposes stale revisions and the
  non-commercial Nangate45 files to Projects that did not select them.
- **Divide every PDK's area by the Nangate45 NAND2:** gives meaningless kGE
  on other nodes.
- **A Feature Flag with incremental merges to `main`:** rejected in favor of
  one integration branch, an exception to ADR 0095's rejection of long-lived
  branches. The branch merges `main` regularly to limit drift.

## Consequences

- Bring-your-own PDK (a user's own Liberty and LEF) can come later as one
  more description.
- The final merge into `main` exceeds the PR size caps by design. Each PR into
  the integration branch stays within them.
