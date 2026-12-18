- **Sandbox and image builds.** `booley session refresh` and `booley session up
  --rebuild` warn about active Standalone Jobs before stopping the Sandbox.
  Sandbox images add `chrome-headless-shell` (+0.3 GB) for T3 Code's preview
  panel, retry transient download failures, reuse a BuildKit pip cache for
  `[sandbox].pip_requirements` (rebuilding once,
  [#6765](https://github.com/boldaxolotl/booley/issues/6765)), keep runtime-base
  image IDs on `booley bootstrap --force`, and let default Projects reuse local
  host images. Host Bootstrap no longer checks for VS Code, Dashboard Jobs show
  their T3 Code thread title, `booley_status` names the branch and checkout
  kind, and in-Sandbox T3 Code threads cannot invoke T3 Code's scheduling,
  linking, handoff, project, device, or secret-request tools.
