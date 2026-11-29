---
name: file-bead
description: File a new work item (a "bead") with `agentic-co tasks create`, attached to an existing goal bead. Use when the user asks to file, track or queue a task in agentic-co.
---

# File a bead

A wrapper over `agentic-co tasks create`. It adds no logic of its own.

Convention: every bead has a parent goal. The goal is the deliverable; the new
bead is one of its sub-beads (`--parent`). A bead with no parent goal is a loose
end by construction, and `agentic-co doctor` flags it.

## Steps

1. Know the goal. If the user named a goal bead id, use it. Otherwise run
   `agentic-co tasks list` and offer the goal beads that match what the user
   described. If none fits, **stop and ask** which goal this serves, or whether a
   new goal bead should be filed first. Never invent a goal id and never file the
   bead without one unless the user explicitly says it is a top-level goal.
2. Confirm the title and a one-paragraph description with the user if they were
   not given.
3. File it:

   ```sh
   agentic-co tasks create "<title>" --description "<description>" --parent <goal-bead-id>
   ```

   Useful optional flags (see `agentic-co tasks create --help`): `--priority`,
   `--agent`, `--assign human:<name>`, `--blocked-by <id>`, `--dod "<what is true
   when done>"`, `--verify-check "<command>"`, `--due <ISO-8601>`.
4. Report the id the command prints. If the command fails, show its message as
   written and stop; do not retry with different flags to get past a refusal.
