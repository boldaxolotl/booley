---
status: accepted
---

# Make Sandbox Image lifecycle authoritative

Booley resolves, refreshes, and verifies the selected **Sandbox Image** through
one deep image-lifecycle module (`reconcile_host` and `reconcile_project`).
Ancestry, Docker operations, provenance comparison, and tag adoption stay
behind that seam, distinguishing `CHECK` (read-only), `ENSURE` (make usable),
and `REFRESH` (replace managed stale or selected images in dependency order).

**Sandbox** recreation stays outside the image-lifecycle module and rolls
forward without a restore journal. A refresh hands the reconciled immutable
image ID to **Sandbox Issuance**, replaces the Sandbox, and verifies the
container's image ID and installed Booley payload before reporting success. A
failed step names itself and what remains running; re-running
`booley session refresh` converges.

## Flavors, build paths, and ownership

Each Docker daemon serves one Booley install with fixed global managed names
([ADR 0096](0096-one-booley-install-per-docker-daemon.md)). The contract covers
`standard` and `riscv` flavors, preserving the published RISC-V tooling stage
([ADR 0070](0070-reuse-riscv-tooling-from-a-published-tooling-stage.md)).
Managed paths cover generated `[sandbox].pip_requirements` (`project-substrate`
below `wheel-overlay` in source builds, or `project-overlay` on verified GitHub
Container Registry (GHCR) release images) and hand-written
`.booley/docker/Dockerfile` overlays above either the wheel image or a verified
GHCR release image. User Dockerfiles stay untouched; any arbitrary
`[sandbox].image` is externally managed and compared by exact local image ID.

## Minimal provenance contract

Managed images carry at most three provenance labels:
`io.booley.image.schema = "1"`, `io.booley.image.input-hash` (canonical SHA-256
of effective build inputs), and `io.booley.image.parent-id` (omitted on
`runtime-base`). Syntax distinguishes local IDs (`sha256:<64hex>`) from
canonical registry digests (`<repo>@sha256:<64hex>`). Retained metadata outside
those labels (Open Container Initiative (OCI) version/revision, wheel source
fingerprint and SHA-256, base/substrate contracts, and `BOOLEY_SANDBOX_FLAVOR`)
is decoded separately, while staged verification also checks flavor and
expected wheel source fingerprint. Images missing or differing on the current
schema are stale. Live callers temporarily remain on schema v3 until Wave 5a
(`#6764`–`#6767`) wires this contract in.

## Untagged staging, revalidation, and tag adoption

Builds stage untagged via `docker build --iidfile` and are verified by image
ID. Reuse pins an existing image by ID, and a release pull keeps only its
registry tag, so neither gets a transient tag. BuildKit cannot read an untagged
image as a build parent, and removing an image's last tag deletes it. So a
staged layer that a later build in the same run uses as its parent gets one
transient tag, held until the run adopts or discards that layer. Before the
Sandbox is replaced, Booley re-checks every staged and reused layer. Edited
recipes or contexts, retagged parents, drifted reused ancestors, and vanished
staged images stop the run before any live tag moves. Adoption applies
`docker tag <iid> <managed-tag>` parent-before-child; on failure, Booley
restores prior tag IDs and removes new tags in reverse order.

## Managed-tag ownership and Project purge

Booley owns only its managed tags, keeps no host ownership store, and ignores
`refresh-image-ownership/` files on disk. `booley projects forget --purge`
removes only the **Project**'s unused managed tag family with non-forcible
`docker image rm` (children before parents) and unused Project-owned state
volumes. Unattributable dangling images are left to `docker image prune`.

## Considered options

- **Separate freshness rules** across **Host Bootstrap**, **Sandbox Issuance**,
  and **Doctor**: rejected because callers disagree about ancestry and
  staleness.
- **Candidate tag on every staged image**: rejected because interrupted builds
  leak temporary tags and need extra cleanup. Only a layer that a later build
  uses as its parent gets a transient tag.
- **Host JSON ownership store**: rejected because daemon state drifts from host
  files and cannot safely attribute shared or dangling layers.
- **Restore-on-failure Sandbox rollback**: rejected because it needs a journal,
  a parked predecessor, and recovery on later commands.
