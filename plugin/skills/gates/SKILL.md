---
name: gates
description: List and answer the human gates a hub has assigned to you, with `agentic-co partition`. Only runs when the user invokes it by name.
disable-model-invocation: true
---

# Human gates

A wrapper over `agentic-co partition`. A gate answer is a signed statement made
in the user's name, so this skill runs only when the user invokes it, and every
answer is confirmed first. Nothing here is automatic.

Needs the optional extra: `pip install 'agentco-harness[partition]'`, and
`AGENTCO_PARTITION_SECRET` in the environment (the transport secret the hub's
operator gave you; it is never stored). The partition directory is the one made by
`agentic-co partition init`; use `$AGENTIC_CO_PARTITION_DIR` if set, otherwise ask
the user for the path.

## Steps

1. See what is waiting:

   ```sh
   agentic-co partition gates "$AGENTIC_CO_PARTITION_DIR"
   ```
2. For a gate the user wants to answer, state the item id, its title and its check
   back to them, and ask for the verdict (pass or fail) and a reason in their own
   words. Do not infer a verdict or write the reason for them.
3. After an explicit yes, send it:

   ```sh
   agentic-co partition answer "$AGENTIC_CO_PARTITION_DIR" <item> --pass|--fail --reason "<reason>"
   ```
4. Late answers: `agentic-co partition held <dir>` lists answers the hub is
   holding; `agentic-co partition confirm <dir> <item>` re-signs one from the
   user's own record. Same rule: ask before confirming.

Setting up a partition (`partition init`) involves handing a key to the hub's
operator and reading a fingerprint over a second channel. Point the user at
`docs/partition.md` rather than doing it for them.
