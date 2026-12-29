- **Project Setup.** `/booley-setup` now runs from start to finish in one agent
  chat on the host. It starts the Sandbox itself, asks which flows Booley should
  run and why, and asks you to approve the plan once. It asks you to sign in last,
  after checking that you are ready. Lint warnings in your design no longer stop
  it; it lists them at the end with a recommended fix, along with every file it
  created or changed. ASIC synthesis and FPGA stay off when your repository has
  no synthesis flow of its own, and the setup report is written only with
  `/booley-setup --report`
  ([Setup](https://github.com/boldaxolotl/Booley/blob/main/docs/user/SETUP.md)).
