# Reuse RISC-V tooling from a published tooling stage

Status: accepted

## Context

Building the RISC-V toolchain, Spike and offline specifications dominated the
image lane. A reusable stage needs a key that changes only when its own inputs
change.

## Decision

- The tooling builds in a `riscv-tooling` stage of `Dockerfile.riscv`. Its
  **tooling key** hashes the stage text, a key-schema version and the platform.
  The stage starts `FROM` the same digest-pinned Ubuntu as `Dockerfile.base`'s
  final stage, declares its own `ARG`s, copies nothing from the context and
  depends on no Booley image. Spike's optional Boost support is disabled so the
  builder's packages cannot change which Spike the key names.
- The final stage stays `FROM` the standard substrate, keeping its
  layer-prefix contract, and copies the tooling in. Every candidate still runs
  the full RISC-V runtime contract, size check and demo.
- A trusted publisher builds the stage only from `main`, pushes by digest,
  verifies, then tags, never replacing a final tag, serialized per key. The
  `Tests` workflow resolves the tag to a digest, checks its labels and
  overrides the stage with it.
- CI builds the stage itself when the tag is absent, when the registry cannot
  be reached, or when the composed candidate fails to build or fails a quick
  library and executable check (recorded as a compatibility fallback). Pull
  requests never push. Release and local builds build from source.
- Registry hits and local builds have separate duration budgets, so a slow hit
  cannot hide behind the cold ceiling.
- The lane is its own `riscv-image` job, because inside the shared validation
  job it was the slowest step and competed for CPU with the standard smokes. It
  builds its own standard substrate from the trusted cache without writing it,
  and never runs on a `main` push.
- The composed substrate exports with zstd, since single-threaded gzip was
  slow; the image audit needs Python 3.14 to read zstd layers.
- Registry hits prefetch the tooling image in the background; a failed prefetch
  never fails the lane.

## Considered Options

- **BuildKit cache through GitHub Actions:** entries are evictable,
  branch-scoped and saved only when the whole job succeeds.
- **Keying on the standard parent's content:** the parent is not reproducible
  across runs.
- **`FROM` the runtime base, keyed on the stable-base contract:** the base
  changes often, so the hit rate would be low.
- **A separate `Dockerfile.riscv-tooling`:** tooling changes would leave the
  `Dockerfile.riscv` recipe fingerprint, and its callers would have to change.
- **Deriving the RISC-V image `FROM` the tooling image:** breaks the
  layer-prefix contract over the standard substrate.
- **Release consuming the published tooling:** deferred, because it changes
  release provenance.

## Consequences

- The key changes only with the stage text: Spike refreshes under
  [ADR 0069](0069-follow-tested-spike-master-snapshots.md), xPack and spec
  bumps, and the Ubuntu digest. Even a comment edit forces a publication.
- Binaries compile against the tooling image's Ubuntu packages, not the
  candidate's base. A test requires equal Ubuntu digests, and a probe requires
  every ELF under `/opt/riscv` to resolve its shared libraries.
- Apt packages are unpinned, so the first publication's apt state is the
  artifact for that key. The publisher records library and compiler versions
  and runs the RISC-V probes on the bare image before promotion; a bad
  composition falls back to a local build.
- GHCR tags are mutable and only the publisher honors "never replace", so
  consumers trust only a digest whose labels match the computed key.
- The publisher has the same trust boundary as the stable-base publisher.
- Local and release builds pay a few extra minutes for build dependencies.
