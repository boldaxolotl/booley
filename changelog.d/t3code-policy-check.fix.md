- Sandbox start now checks that `.devcontainer/t3code-policy.json` still holds
  the T3 Code policy Booley issued, and refuses a `.devcontainer/` folder that
  Git tracks, as `booley init` and `booley doctor` already did.
