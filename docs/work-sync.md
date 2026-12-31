# Work items, both ways, with the hub

A person's work items (decisions, tasks) live on the hub and on this node, and stay in step.
Hub side: ADR 0019 (`runtimes file work`, `POST /work/{id}/resolve`). Code: `agentco_harness/hub_sync.py`.

```yaml
hub:
  url: https://hub.example
  actor: my-runtime
  human: dana          # the hub actor this runtime acts for; their hub items come down
  executor: claude     # with this set, agent work is pulled each cycle (intake) unless intake: false
  sync: true           # default; false turns the work sync off
```

Each cycle, in this order: send changed titles and descriptions, report status of linked beads, file new human
beads, mirror the human's hub items down.

| Direction | What | Rule |
|---|---|---|
| up | a bead assigned `human:<name>` | filed as an item for `<name>` under key `rt:<actor>:<bead key or id>`; re-runs are no-ops |
| text up | the title or description of a bead filed up changes (an owed reply's thread moves on, `work update`) | the hub item is revised with `POST /work/{id}/revise`; the hub keeps every earlier text |
| status up | done, decline, snooze | reported with `resolve`; once each |
| down | hub items assigned to `hub.human` | become `human:<human>` beads, shown by `agentic-co me` |
| status down | done or failed on the hub, taken away, snoozed | the local bead is closed or snoozed next cycle |

**Changed text.** The hub lets only the actor that filed an item revise it, so beads mirrored down are never
sent. A title is cut at 500 characters and a description at 20000, at filing and at revision. An owed reply's
description includes its draft and evidence, so those reach this node's hub too. A bead filed before the
text was tracked is sent once; the hub ignores text equal to what it holds. Against a hub without the route
(or a credential not allowed to reach it) the bead records `text_error` (`work list` shows it), the rest of the
sync goes on, and the text is sent once the hub takes it. A refusal that cannot change for the same text
(the item is closed, the hub's revision limit) is not sent again until the text changes.

The outbox also carries `work_revise` (`itemId`, `expected_version`, `title`/`description`), class `work`.
The sync above uses the signed client, not the outbox.

Agent beads are not filed: they are executed here. For the runtime to answer for its person, the hub's key
table must say `"owner": "<human>"` on this runtime's key; otherwise the hub refuses with `not_the_assignee`
and the refusal is recorded on the bead (`work list` shows it).

```
agentic-co work new "Approve vendor" --assign dana --kind decision [--body TEXT]
agentic-co work list [--all] [--json]
agentic-co work update <id|hub-item-id> [--title T] [--body TEXT]
agentic-co work done <id|hub-item-id> [-r RESULT]
agentic-co work decline <id> [--reason R]   # closed here, returned to the hub's pool
agentic-co work snooze <id> 2d
```
