---
title: Demo
document: Hosted demo
description: Try Booley in your browser - a session of your own on the PicoRV32 RISC-V core, with an agent on a sponsored model and nothing to install.
---

<div class="doc-prose demo" markdown>

# Try Booley in your browser

You get Booley UI on a small RISC-V CPU, with an agent that changes the RTL
while Booley simulates, synthesizes and measures the result. A walkthrough opens
with your session.

<p class="demo__go"><a class="demo__btn" href="https://gw.booley.dev/demo">
Open the demo</a></p>

If every machine is busy, you wait in line and get the next free one.

## Limits

| What | Limit |
|---|---|
| Session length | 90 minutes |
| Without activity | The session ends after 10 minutes |
| Sessions | One at a time, 3 a day per GitHub account |
| Sponsored model | $2 of use a month per GitHub account |
| GitHub account | At least 30 days old |

**Session clock**, at the top of a thread, shows the time left and warns you
before the end. Copy out what you want to keep before then.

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

## What Booley keeps

Your GitHub id and usage counts, to apply the limits. Prompts and answers aren't
logged. With your own key, prompts skip Booley's gateway and go straight to the
vendor.

## On your own machine

The same project runs locally with no time limit, on your own agent account.
[Install Booley](https://booley.dev/docs/install/), then follow
[the demo's README](https://github.com/boldaxolotl/booley-prj-picorv32#readme).

</div>
