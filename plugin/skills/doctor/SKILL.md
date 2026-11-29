---
name: doctor
description: Check that the agentic-co runtime is healthy and who it is acting as. Runs `agentic-co doctor` and `agentic-co hub status`. Use when something in agentic-co seems broken or the user asks for a health check or "who am I connected as".
---

# Doctor

A wrapper over two existing commands. Read-only.

1. Health: `agentic-co doctor`. Exit code 0 is all clear, 1 means at least one
   BROKEN finding, 2 means degraded only. Report the findings as written, grouped
   by class (broken first), and do not "fix" anything unasked.
2. Identity: `agentic-co hub status`. It prints `OK <hub url> as <actor>` when a
   hub is configured and accepts the actor's signature, and an error otherwise.
   "no plane configured" just means this node runs standalone.
   `agentic-co connect list` shows the saved connections (never any secrets).
3. If `agentic-co` is not found, the plugin cannot do anything: tell the user to
   install the runtime (see the repository's `docs/install.md`) into an
   environment that is on `PATH`.
