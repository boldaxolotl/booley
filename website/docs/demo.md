---
title: Demo
document: Hosted demo
description: Try Booley in your browser - a session of your own on the PicoRV32 RISC-V core, with an agent on a sponsored model and nothing to install.
---

<div class="doc-prose demo" markdown>

# Try Booley in your browser

The demo gives you a machine of your own with Booley UI open on a small RISC-V
CPU, PicoRV32. You talk to the agent, it changes the RTL, and Booley simulates,
synthesizes and measures the result. There is nothing to install and no model
account to set up. To work on your own RTL,
[install Booley](https://booley.dev/docs/install/) instead.

<p class="demo__go"><a class="demo__btn" href="https://gw.booley.dev/demo">
Sign in with GitHub and start</a></p>

Your machine takes 10 to 30 seconds to start. If every machine is busy, you
wait in line and get the next free one.

## What to do in it

The page you land on after sign-in is the guide. It has the commands and
prompts to paste, in this order:

1. Run a simulation and a synthesis yourself, one command each.
2. Ask the agent to do the same and to show you signals in a waveform.
3. Hand the agent a real change: add the RISC-V Zbb bit-manipulation extension,
   18 instructions, within a fixed area and timing budget. It works on its own
   for about 30 minutes.
4. Read the Measurement Report, which checks the finished commit against that
   budget.

Then build whatever you want on the core.

## Limits

| What | Limit |
|---|---|
| Session length | 90 minutes |
| Without activity | The session ends after 10 minutes |
| Sessions | One at a time, 3 a day per GitHub account |
| Sponsored model | $2 of use a month per GitHub account |
| GitHub account | At least 30 days old |

**Session clock**, at the top of a thread, shows the time left and warns you
before the end. When the session ends, the machine is wiped with everything in
it, so copy out what you want to keep.

## The model

The agent is Codex on GPT-6-Luna, which Booley pays for. It is a basic model:
fine for trying the demo, but don't use it for real chip design.

## Bring your own key

To use a stronger model, or to go on after the sponsored use runs out, switch
the session to your own Anthropic or OpenAI API key:

1. Open the terminal in Booley UI and run `booley-demo-own-key`.
2. Read the notice and type `yes`.
3. Choose the vendor and paste the key. It isn't shown.

Before you do, know that:

- The usage is billed to your own Anthropic or OpenAI account.
- Booley's maintainer runs the machine and can technically access it, including
  your key, while the session runs.
- The key is wiped with the machine when the session ends. Revoke it afterwards
  anyway.
- Only API keys work. To use a Claude plan or a ChatGPT sign-in,
  [run the demo on your own machine](#on-your-own-machine).

## Privacy

- **GitHub sign-in** shares only your public profile. Booley checks your account
  id and age, then revokes the sign-in token right away.
- **Prompts** on the sponsored model go to OpenAI through Booley's demo gateway.
  With your own key, they go straight to the vendor.
- **The gateway keeps** your GitHub id and usage counts, to apply the limits. It
  doesn't log prompts or answers.
- **Your files** stay on the machine and are wiped with it.

## On your own machine

The same project runs locally with no time limit, on your own agent account.
[Install Booley](https://booley.dev/docs/install/), then follow
[the demo's README](https://github.com/boldaxolotl/booley-prj-picorv32#readme).

</div>
