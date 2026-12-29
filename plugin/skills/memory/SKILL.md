---
name: memory
description: Search the hub's shared memory, or queue an item to remember, via `agentic-co memory`. Experimental. Use only when the user asks to recall from or save to shared hub memory.
---

# Shared memory (experimental)

A wrapper over `agentic-co memory search|get|history|remember|revise`, which
call `agentco_harness/memory.py`.

Be honest with the user about the state of this feature:

- Hub `/memory` is **experimental and off by default**. It exists only when the
  hub operator sets `AGENTCO_MEMORY=on`. A hub with it off answers
  `memory_disabled`; there is no local fallback, so report that and stop.
- `remember` does not talk to the hub directly. It queues one `memory_create` line
  in the local outbox, and only if the node's config enables the `knowledge`
  verb class (`outbox.enabled_classes`), which is off until the owner turns it on.
  A clean-room check runs first and refuses text with internal names, secrets,
  emails and similar. Delivery is the outbox drain's job, not this command's.
- The hub applies labels, clearance and layers. This skill guesses none of them.

## Search

```sh
agentic-co memory search "<query>"
```

Add `--cold` for cold-tier items, `--json` for raw output. Results are only what
this credential is cleared for. Needs `hub.url` configured and the hub secret in
the environment.

## Remember

Ask the user for every field; do not make up the owner label, level or
provenance. The provenance is a pointer to the bead or run the item came from,
never the content itself.

```sh
agentic-co memory remember --owner <owner> --level <level> --layer personal|shared|public \
  --title "<title>" --body "<text>" \
  --provenance-kind <bead|run> --provenance-ref <id> [--kind <kind>] [--tag <t>]...
```

## Read one and revise it

```sh
agentic-co memory get <item_id>
agentic-co memory history <item_id>
agentic-co memory revise <item_id> --expected-version <n> [--title <t>] [--body <text>] [--tag <t>]...
```

Read the item first and pass the version you read. `revise` queues one
`memory_revise` line; the hub refuses it if the item has moved on since.

`--body-file -` reads the text from stdin. A refusal (class off, clean room,
malformed field) prints its code; show it as written.
