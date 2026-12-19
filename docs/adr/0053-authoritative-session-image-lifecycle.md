---
status: accepted
---

# Make Sandbox Image lifecycle authoritative

Booley resolves, refreshes, and verifies the selected **Sandbox Image** through
one deep image-lifecycle module (`reconcile_host` and `reconcile_project`).
Ancestry, Docker operations, provenance comparison, and build-then-tag
convergence stay behind that seam, distinguishing `CHECK` (read-only),
`ENSURE` (make usable), and `REFRESH` (replace managed stale or selected images
in dependency order).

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
`.booley/common/docker/Dockerfile` overlays above either the wheel image or a
verified GHCR release image. User Dockerfiles stay untouched; any arbitrary
`[sandbox].image` is externally managed and compared by exact local image ID.

## Minimal provenance contract

Managed images carry at most three provenance labels:
`io.booley.image.schema = "1"`, `io.booley.image.input-hash` (canonical SHA-256
of effective build inputs), and `io.booley.image.parent-id` (omitted on
`runtime-base`). Syntax distinguishes local IDs (`sha256:<64hex>`) from
canonical registry digests (`<repo>@sha256:<64hex>`). Retained metadata outside
those labels (Open Container Initiative (OCI) version/revision, wheel source
fingerprint and SHA-256, base/substrate contracts, and `BOOLEY_SANDBOX_FLAVOR`)
is decoded separately, while post-build and pull verification also checks flavor
and expected wheel source fingerprint. Images missing or differing on the
current schema are stale.

## Direct build-then-tag

Managed layers build directly with `docker build -t <managed-tag>` in
dependency order (parent before child). BuildKit reuses unchanged layers via
its native cache and updates `<managed-tag>` only on exit 0, leaving the
previous tag intact on build failure. Once built, a parent's managed tag is
directly inspectable and consumable as a named build context on both classic
and containerd stores. Failures roll forward without tag rollback: valid parent
layers remain tagged, a local post-build verification failure leaves that tag
stale for the next run to rebuild, and re-running `booley bootstrap` or
`booley init` converges.

Published release pulls fetch the registry tag first and verify schema-1
provenance, digest-qualified parent ID, flavor, version, wheel identity, and
base/substrate contracts before tagging the managed reference; unverifiable
pulls are untagged without touching the managed reference.

When a Project node's managed tag is missing or stale on `CHECK` or `ENSURE`
(and its ancestors are valid), planning checks only its fixed host-owned
reference, pinning the verified image ID before tagging on `ENSURE`. Local
inputs are hashed once per phase: `REFRESH` skips planning hashes for replaced
layers, `ENSURE` hashes missing layers only during execution, and post-build
verification reuses the build's computed hash.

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
- **Two-phase untagged staging and tag rollback**: rejected because staging via
  `--iidfile`, transient `:parent` tags, commit-time revalidation, and reverse
  rollback duplicate BuildKit's atomic tag update on exit 0 and add containerd
  indexing and cleanup failure modes.
- **Daemon-wide compatible-image adoption scan**: rejected because inspecting
  and hashing every daemon image scales with unrelated images and couples
  Projects across boundaries.
- **Host JSON ownership store**: rejected because daemon state drifts from host
  files and cannot safely attribute shared or dangling layers.
- **Restore-on-failure Sandbox rollback**: rejected because it needs a journal,
  a parked predecessor, and recovery on later commands.
