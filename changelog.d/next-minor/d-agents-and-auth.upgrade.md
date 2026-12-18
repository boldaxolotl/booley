- **In-Sandbox Agent sign-in and retired `[agent]` keys.** `subscription`
  Sandboxes now sign in inside the Sandbox instead of copying host logins, and
  stored Claude `setup-token` (`booley auth --cli claude`) is removed.
  `booley init --provider`, `BOOLEY_PRIMARY_PROVIDER`, and `[agent]` `clis`,
  `default`, and `provider` are retired (`booley.toml` files routing Specialists
  to Codex fail and print the `[models]` lines to add).
  - **Action:** Add any needed `[models]` entries, delete retired `[agent]` keys
    and `BOOLEY_PRIMARY_PROVIDER`, run `booley session refresh` and
    `booley session up`, and sign in to Claude or Codex once inside Booley UI
    (enable Codex device-code sign-in in ChatGPT settings if needed). Stored
    OpenAI API keys (`booley auth --cli codex`) and `CLAUDE_CODE_OAUTH_TOKEN`
    still work
    ([#7237](https://github.com/boldaxolotl/booley/issues/7237),
    [#7286](https://github.com/boldaxolotl/booley/issues/7286)).
