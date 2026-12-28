# Owed replies

Someone asks you something: a direct message, a mention, a ticket assigned to you. The hourly
[inbox triage](inbox.md) notes it. Owed replies turns that note into one work item, closes it when
you answer, and, for the ones that matter, reads the whole thread and drafts a reply you can send
yourself. Off by default.

## What it does

| Step | What happens |
|---|---|
| file | One work item assigned to you per conversation or ticket (not per message), synced to the hub like any work item and shown in `agentic-co me`. Re-runs file nothing twice. |
| close | Closed when the triage ledger saw your reply, or an assigned ticket left your list. A thread the triage merely stopped tracking (14 quiet days) stays open and says so. |
| context | The full thread or ticket, read through the inbox's own read-only feed profile, plus your configured notes and this node's beads naming the ticket. |
| classify | decision, fact, status or commitment. If answering needs something only you know, there is no draft; the item says what is missing. |
| draft | Reply in your voice, the evidence it rests on, and what is unverified. |
| stop | The draft goes on the item (`tasks show <id>`, `owed list`, `work list`). The item stays open until your own reply closes it. |

## What it will never do

Send, post, comment, react or reply, anywhere. Sources are read through feed profiles that deny
write tools. The drafting model is started with no tools and no MCP servers, because the thread
it reads is other people's text.

## Enable it on a node

The node needs the inbox triage already running (its ledger is what is followed).

```bash
for a in owed-reply-track owed-reply-draft; do
  agentic-co sop create asops/owed-replies/$a.yaml --author you --id $a
  agentic-co sop activate $a 1
done
```

Filing and closing only:

```yaml
extensions:
  - agentco_harness.ext.owed_replies
extension_settings:
  owed_replies:
    human: dana                      # default: hub.human, else $USER
    inboxes:                         # your inbox triage config files
      - /path/on/node/inbox-chat.yaml
      - /path/on/node/inbox-tickets.yaml
```

Filing and drafting: add

```yaml
    drafting:
      enabled: true
      urgent: true                   # draft urgent items at once
      older_than_hours: 24           # and anything waiting this long
      max_per_run: 3
      tier: worker                   # a name from `tiers:`
      timeout_s: 600
      voice: ~/notes/how-i-write.md  # examples of your own writing
      knowledge: ["notes/*.md"]      # relative to the node directory
      history_days: 3                # how far back a direct chat is read
```

Then schedule `agentic-co owed run` after the inbox triage.

```
agentic-co owed run [--dry-run]     # file, close, draft what is due
agentic-co owed draft <item-id>     # draft one item now (works with drafting off)
agentic-co owed list                # open items and where each draft stands
```

## The two ASOPs

`asops/owed-replies/owed-reply-track.yaml` (collect, file, select) and `owed-reply-draft.yaml`
(gather, classify and draft, attach). Runs are ordinary ASOP runs with deterministic gates,
worked by the `owed-replies` executor backend: `owed run` works them at once, and the node's
cycle picks up any step left over. A run is filed only when there is something to do.

Revise them with `agentic-co sop revise` and `sop activate`. The drafting step's purpose,
definition of done and common mistakes are what the model is told, so a revision changes the
next draft. The other steps are done by code, chosen by the step's `role`: revising their text
documents the procedure but does not change what the code does, and a new role with no code
behind it fails visibly (a new step for a person waits for that person).

## Sources

| Source | Context fetcher |
|---|---|
| slack | yes, conversations on the inbox allowlist only |
| jira | yes: title, status, description, comments, linked keys |
| github | yes: description, comments, review comments and reviews of the pull request or issue |
| ado (UNVERIFIED live) | yes: comment threads of a pull request; description of a work item |
| outlook, teams | not yet. Items are filed and closed; a draft request says it is not implemented. |

Code-host items are titled `owner/repo#N: title` (`project/repo!N: title` for an Azure DevOps pull
request) and carry the link, repository, number, why it is yours, who asked and a short summary of
what is asked.

One pull request is one item, however many reviews and comments arrive: a later run rewrites the
same item. It lists the comments still open (review threads read as resolved are dropped, the
latest review replaces the reviewer's earlier one) and the count of open and resolved threads.
Thread state is as of the last run that saw the pull request change. Tool names follow the feed profile's `allowed_tools`, as in the inbox triage.

To add one, subclass `OwedSource` (`agentco_harness/owed_sources.py`): `thread_id(ref)` and
`fetch_context(ref, inbox_config, open_feed)`, then `register_owed_source(name, factory)`.

## Failures

A thread that cannot be read, or a draft that fails, is written on the item with the reason, and
the run's step is left `failed`. It is not retried on its own; `owed draft <id>` retries.
`owed run` exits non-zero when a step failed or an inbox could not be read, and an unread inbox
closes nothing.

## Limits

- **The hub gets the item when it is filed, not the draft.** The hub has no call to update an
  open item, so a draft added later is readable on the node only. (If the hub was unreachable at
  filing and the draft exists by the next sync, the draft goes up with the item.)
- The draft, evidence and summaries are stored in the node's `tasks.jsonl`. Message text read for
  context is held in a mode-0600 file under `<node>/owed/` and removed when the run ends.
- New messages on an item with a draft remove the draft; it is redone if still due.
