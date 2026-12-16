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

Each cycle, in this order: report status of linked beads, file new human beads, mirror the human's hub items down.

| Direction | What | Rule |
|---|---|---|
| up | a bead assigned `human:<name>` | filed as an item for `<name>` under key `rt:<actor>:<bead key or id>`; re-runs are no-ops |
| status up | done, decline, snooze | reported with `resolve`; once each |
| down | hub items assigned to `hub.human` | become `human:<human>` beads, shown by `agentic-co me` |
| status down | done or failed on the hub, taken away, snoozed | the local bead is closed or snoozed next cycle |

Agent beads are not filed: they are executed here. For the runtime to answer for its person, the hub's key
table must say `"owner": "<human>"` on this runtime's key; otherwise the hub refuses with `not_the_assignee`
and the refusal is recorded on the bead (`work list` shows it).

```
agentic-co work new "Approve vendor" --assign dana --kind decision [--body TEXT]
agentic-co work list [--all] [--json]
agentic-co work done <id|hub-item-id> [-r RESULT]
agentic-co work decline <id> [--reason R]   # closed here, returned to the hub's pool
agentic-co work snooze <id> 2d
```
