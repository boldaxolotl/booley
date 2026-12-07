---
status: accepted
---

# Make Sandbox Image lifecycle authoritative

Booley resolves, refreshes, and verifies the selected **Sandbox Image** through
one deep image-lifecycle module (`reconcile(project_root, intent)`). Image
ancestry, Docker operations, provenance comparison, and tag adoption stay
behind that seam. The lifecycle distinguishes `CHECK` (read-only), `ENSURE`
(make the configured image usable), and `REFRESH` (replace every managed stale
or selected image in dependency order).

**Sandbox** recreation stays outside the image-lifecycle module and rolls
forward without a restore journal. A refresh hands the reconciled immutable
image ID to **Sandbox Issuance**, replaces the Sandbox, and verifies both the
container's image ID and its isolated installed Booley payload before reporting
success. A failed step names itself and what remains running; re-running
`booley session refresh` converges from that state.

## Flavors, build paths, and ownership

Each Docker daemon serves one canonical Booley install with fixed global
managed names ([ADR 0096](0096-one-booley-install-per-docker-daemon.md)). The
contract covers `standard` and `riscv` flavors, preserving the published RISC-V
tooling stage in
[ADR 0070](0070-reuse-riscv-tooling-from-a-published-tooling-stage.md). Managed
build paths cover generated `[sandbox].pip_requirements` (`project-substrate`
below `wheel-overlay` in source builds, or `project-overlay` on verified GHCR
release images), hand-written `.booley/docker/Dockerfile` overlays above the
wheel image, and official-install release overlays. A user-owned Dockerfile
stays byte-for-byte untouched while its Booley-managed output may be rebuilt.
Any arbitrary `[sandbox].image` is externally managed and compared by exact
local Docker image ID.

## Minimal provenance contract

Every Booley-managed image carries at most three provenance labels:
`io.booley.image.schema = "1"`, `io.booley.image.input-hash` (canonical SHA-256
of effective build inputs), and `io.booley.image.parent-id` (omitted on
`runtime-base`). Syntax alone distinguishes local Docker image IDs
(`sha256:<64hex>`) from canonical registry digests (`<repo>@sha256:<64hex>`).
Non-provenance metadata (OCI version/revision, wheel digests, base/substrate
contracts, and `BOOLEY_SANDBOX_FLAVOR`) is queried independently. Images
missing or differing on the current schema are stale.

## Untagged staging, revalidation, and tag adoption

Builds stage untagged via `docker build --iidfile`. After verifying the built
image ID against expected inputs, Booley runs pre-downtime revalidation across
staged layers and reused managed ancestors to catch edited recipes, changed
contexts, or retagged parents before mutating any live tag. Adoption applies
`docker tag <iid> <managed-tag>` parent-before-child; on failure, Booley
restores prior tag IDs and removes newly created tags in reverse order.

## Managed-tag ownership and project purge

Booley owns only its managed tags, keeps no host ownership store, and ignores
any `refresh-image-ownership/` files on disk. `booley projects forget --purge`
removes only the **Project**'s unused managed tag family with non-forcible
`docker image rm` (children before parents) and unused Project-owned state
volumes. Unattributable dangling images are left to Docker garbage collection
(`docker image prune`).

## Considered options

- **Separate freshness rules** across **Host Bootstrap**, **Project
  Initialization**, and **Doctor** were rejected because callers disagree about
  ancestry and staleness.
- **Candidate-tag staging** was rejected because interrupted builds leak
  temporary tags and require an extra cleanup protocol.
- **A host JSON ownership store** was rejected because daemon state drifts from
  host files and cannot safely attribute shared or dangling layers.
- **Restore-on-failure Sandbox rollback** was rejected because it requires a
  journal, a parked predecessor, and recovery on every later command.
