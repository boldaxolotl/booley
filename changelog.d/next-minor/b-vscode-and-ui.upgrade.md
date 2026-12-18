- **VS Code Dev Containers, VaporView, `booley chat`, and `booley worktree`
  subcommands removed.** VS Code Reopen in Container (`booley session prepare`),
  bundled VS Code extensions, VaporView/Viewer Bridge,
  `.devcontainer/devcontainer.json` generation, `booley chat` (bare `booley`
  prints help), `booley worktree new/list/rm/gc`, and `S<n>` session handles are
  removed. Repos may track their own `.devcontainer/`; `booley init` and
  `booley session refresh` remove unchanged 0.5.x-generated
  `.devcontainer/devcontainer.json`.
  - **Action:** Remove any Dev Containers container (`docker stop` / `docker rm`
    per `booley host doctor`), run `booley session refresh` then `booley session
    up`, use Booley UI (T3 Code) and the built-in Waveform Viewer (`bwave gui`
    without `--append`), and delete `[worktree]` `chat` and `gc_older_than` from
    `booley.toml`
    ([#4757](https://github.com/boldaxolotl/booley/issues/4757),
    [#6097](https://github.com/boldaxolotl/Booley/issues/6097),
    [#6098](https://github.com/boldaxolotl/Booley/issues/6098),
    [#6099](https://github.com/boldaxolotl/Booley/issues/6099),
    [#7059](https://github.com/boldaxolotl/booley/issues/7059)).
