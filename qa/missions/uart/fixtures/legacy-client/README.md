# Dev Containers container refusal fixture

Recipes for the Operator running the uart Mission's `runtime-lifecycle`
Mission Area: verify that a container Dev Containers created for a Project
makes `booley session up`, `booley session refresh` and `booley doctor` refuse
or fail without modifying it, and that removing it lets `booley session up`
start a Sandbox.

## Setup

Copy the Project to a disposable directory and run `booley init` at that path
so the copy is initialized and Doctor-clean with no Sandbox
(`booley session status` reports `absent`). Neither VS Code nor Dev Containers
is required: Booley detects a Dev Containers container by its
`booley.role=interactive` and `devcontainer.local_folder` labels. Start one
run-owned container from the Project's Sandbox Image on the host:

```bash
# POSIX (Ubuntu)
docker run -d --name <run-owned-name> --network none \
  --label booley.role=interactive \
  --label "devcontainer.local_folder=$(realpath <project-root>)" \
  <sandbox-image> sleep infinity
```

On Windows PowerShell, pass the canonical Project Root with
`--label "devcontainer.local_folder=$((Resolve-Path <project-root>).Path)"` on
one line or with PowerShell `` ` `` continuations.

Record the container name and ID in `resources.md` and save command output and
`docker ps -a` evidence under `evidence/`.

## Cases

| Case | Action on the host | Expected result |
| --- | --- | --- |
| refusal | With `<run-owned-name>` running for the disposable Project, run `booley session up`, `booley session refresh` and `booley doctor`. | `booley session up` and `booley session refresh` each exit 2 with `` ERROR: Dev Containers created container(s) '<run-owned-name>' for this Project; Booley does not use them as a Sandbox; on the host run `docker stop <run-owned-name>` and `docker rm <run-owned-name>`, then run `booley session up` `` on POSIX (on Windows, PowerShell call syntax `` & 'docker' 'stop' '<run-owned-name>' `` and `` & 'docker' 'rm' '<run-owned-name>' ``). `booley doctor` exits 1 with one FAIL carrying the same message and fix and skips Sandbox-side probes. No Sandbox container or T3 Code relay is created, and `<run-owned-name>` stays running and unchanged. |
| removal | Run the printed stop and remove commands (`docker stop <run-owned-name>` and `docker rm <run-owned-name>` on POSIX, or the printed PowerShell commands on Windows), then run `booley session up` and `booley doctor`. | `booley session up` exits 0, starts the Project's Sandbox container and T3 Code relay, and prints `Sandbox ready: <sandbox-name>` and the browser pairing link. `booley doctor` passes the host check (`no container that Dev Containers created for this Project`). |

## Cleanup

Stop the disposable Project's Sandbox with `booley session down`, remove it
from Project Inventory with `booley projects forget --purge <project-root>`,
confirm `<run-owned-name>` is absent from `docker ps -a`, and release only the
run-owned entries listed in `resources.md`.
