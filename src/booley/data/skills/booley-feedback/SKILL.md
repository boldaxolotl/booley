---
name: booley-feedback
description: Draft a sanitized GitHub issue for Booley bugs, documentation contradictions, confusing behavior, opinions, or feature wishes for manual user review and submission.
---

# Draft Booley feedback

Prepare a sanitized GitHub issue draft for the user to review and file manually.
Booley never submits or sends feedback automatically. Do not run `gh`, open a
browser, or send email; print the draft in chat only.

1. **Collect environment facts locally:**
   - Run `booley --version`.
   - Record the OS (`uname -srm` or host OS, without hostnames), whether this
     session runs inside the Sandbox, and relevant EDA tool versions.
2. **Gather the report details:**
   - For bugs or documentation contradictions, capture reproduction steps,
     observed vs. expected behavior, and inspect installed Booley source if
     available. Provide a verified workaround when practical.
   - For opinions, friction, or feature wishes, keep the user's words without
     demanding a reproduction.
3. **Omit private details:**
   - Leave out private project names, repository URLs, local usernames,
     hostnames, host/checkout paths, and proprietary module or Target names,
     unless the user confirms an open-source project may keep its names.
4. **Present the complete Markdown draft:**
   - Show the full issue title and body for the user to inspect and edit.
   - Point them to `https://github.com/boldaxolotl/Booley/issues/new` for public
     issues, or `boldaxolotl@proton.me` for private reports.
