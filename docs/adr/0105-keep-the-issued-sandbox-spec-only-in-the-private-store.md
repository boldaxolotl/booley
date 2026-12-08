# Keep the issued Sandbox spec only in the private store

Status: accepted (2026-12-08). Decided in
[#7059](https://github.com/boldaxolotl/booley/issues/7059).

## Context

Up to 0.5.x, Sandbox Issuance also wrote the sealed spec into the Project as
`.devcontainer/devcontainer.json`. To protect that copy, the host recorded its
digest and the digest of the `booley` executable its `initializeCommand` ran,
bound `.devcontainer` read-only into the Sandbox, added it to Git's exclude
list, and refused a repository that tracks `.devcontainer`. Admission,
`booley session validate` and Doctor now read the spec from the host's
private store and check it as
[ADR 0104](0104-rebuild-the-issued-sandbox-spec-and-keep-a-short-deny-list.md)
decides. Nothing needs to trust a copy, and guarding one would refuse
repositories that keep their own `.devcontainer`, for example for GitHub
Codespaces.

## Decision

- **One authority.** The issued record in the host's private store is the
  only Sandbox spec. Sandbox Issuance writes nothing under `.devcontainer`,
  pins no host hook, binds nothing over it, and adds no exclude line for it.
  Exclude lines an earlier version added stay.
- **The user's `.devcontainer`.** A `.devcontainer` in the Project belongs to
  the user, tracked or not. Booley does not refuse it and does not read it to
  issue or admit a Sandbox, except for the version-5 upgrade below. Booley
  still refuses to start or refresh a Sandbox while a container that the Dev
  Containers tooling started for the Project folder exists.
- **Issued-Sandbox detection** counts only the Booley Directory mount
  targets.
- **Upgrade from a version-5 record.** `booley init` or
  `booley session refresh` issues again. Some Projects still keep an Agent
  CLI's login in an older state volume, named `-subscription`, that only the
  `subscription` auth policy uses. While the prior record is version 5,
  issuance reads which Agent CLIs do from the version-5 spec file, but only
  from bytes whose digest that record holds. Later issues read it from the
  record. Only the cleanup of
  [#7060](https://github.com/boldaxolotl/booley/issues/7060), which must
  prove Booley wrote the version-5 file and that nothing else is at risk, may
  remove it. Without that proof the file stays as it is. An unchanged
  version-5 file still names the host hook that refuses to start a Sandbox.

## Consequences

- The first version-6 issue replaces the only evidence of what the
  version-5 file held, so its cleanup must ship in the same minor release as
  this change. A file left in place stays until the user deletes it.
- A withdrawn issuance (an EDA grant change or a forgotten Project) removes
  the record. For a Project still on a `-subscription` volume, the next issue
  mounts the state volume common to all auth policies, and the Agent CLI
  signs in again.
- The Sandbox can write `.devcontainer` like any other Project file. Booley
  does not vouch for it to an external launcher, which would run its host
  hooks.

## Rejected alternatives

- **Keep writing the file as a convenience copy.** External launchers would
  pick it up, and every guard would stay.
- **Remove any `devcontainer.json` that parses as Booley's.** A file the user
  edited or tracks would be lost.
