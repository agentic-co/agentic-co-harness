# Answering work items, and picking the answers up

## Answering

```
agentic-co work answer <id> "<text>" [--option <label>]
agentic-co work show <id> [--json]
agentic-co work list --json          # each row has answers, answeredAt, pickup
```

`<id>` is a local bead id or a hub item id, so an item another of your nodes filed can
be answered. The item stays open. With a hub the answer is sent to it directly
(`POST /work/{id}/answer`), so an unreachable or older hub is an error and nothing is
recorded. Without a hub it is recorded on the bead. The cycle's hub sync copies answers
given elsewhere onto this node's beads.

## Pickup

Off unless switched on:

```yaml
extensions: [agentco_harness.ext.topic_memory]   # for the read-only executor
hub: {human: sam}                                # whose items are picked up
extension_settings:
  work_pickup:
    enabled: true
```

Each cycle, after the hub sync, the answers not yet seen on each open item held by
`hub.human` are sorted by one tool-less model call (at most five a cycle):

| class | what happens |
|---|---|
| `act`, `prepare` | one agent bead for `topic-reader`: read tools only, as in [topics](topics.md) |
| `act`, `code` | one agent bead for `claude`, as `tasks create -a claude` would file it |
| `noted` | nothing; also what an unreadable model answer counts as |
| `owner_only` | nothing |

**Someone else's text never gets ordinary permissions.** A `code` bead is filed only for
an item this node wrote: `source` is `work-cli` (`work new`) or `manual`
(`tasks create --assign`), with none of the metadata `owed_reply`, `ritual_key`,
`origin`, `hub`, `rca_for`, `rca_root` or `topic_action`, and not mirrored down from
the hub. Everything else, and anything that cannot be told, gets a read-only bead. An
agent of this node that files an item quoting someone else is trusted like any other.

**A code check overrides the model.** If the answers, the title or the description hold
send, post, publish, push, merge, deploy, pay or delete (or a form of one), the item is
`owner_only`. It reads English only, and it is a check on words, not on what an agent
does: a `code` bead has the executor's ordinary permissions.

The bead's natural key is the item and the answer's time, so an answer is acted on
once. The bead id is kept on the local work item (`work show`), not on the hub.

- **Preparation done:** the item stays open. The result's first sentence and the file
  holding the whole text (`<node>/work-pickup/<bead>.md`) are written on the item as an
  answer starting `[agent result]`, which pickup never reads back. The sentence is left
  out when the node's clean-room list is missing or flags it. You close the item with
  `work done`.
- **Code bead done:** the item is completed, with a result that names the bead. The bead
  waits for verification first, like any agent bead.
- **Bead failed:** the item stays open; `work list` and the ritual `work` source say so.
  A new answer files a new bead.
- A later `owner_only` answer keeps a running code bead from closing the item.

`agentic-co work pickup --dry-run` prints what would happen and changes nothing (it still
makes the model call, and works while pickup is off). Switch it on for one node per hub:
two nodes would each file a bead for the same answer.
