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
| close out | When an item closes, by any path, the source is read once more and what happened is written down. See below. |
| attach | The draft goes on the item (`tasks show <id>`, `owed list`, `work list`). The item stays open until your own reply closes it. |
| place | Off by default. Where the destination has private drafts, the draft is also saved there, unsent, and the item links to it. Otherwise the item links to the conversation or ticket. |

## What it will never do

Send, post, comment, react or reply, anywhere. Sources are read through feed profiles that deny
write tools. The drafting model is started with no tools and no MCP servers, because the thread
it reads is other people's text. The one write that exists, when you turn placement on, creates a
draft only you can see; you still press send.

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
agentic-co owed list [--all]        # open items and where each draft stands; --all adds closed ones
```

## Close-out

Marking an item done only changes its status. The next `owed run` then reads its source once,
read-only, through the same source and feed profile as a draft, and writes a record: what was
asked, what happened since (your reply or review, a merge, a new commit, review threads, a ticket
status, or no visible change), who and when, the link, and your own note if the item's result has
one (`work done -r`, or a board's `marked done on the board: <note>`).

This covers items you closed (CLI or board), items the hub resolved (once a sync has pulled
them), items closed because the triage saw your reply, and declined ones. If you closed an item
and the source does not look settled, the record says `closed by the user with the source still
open`. It is not reopened and nothing pings. Settled means: you replied or reviewed since the last
ask, the pull request or ticket is merged, closed or done, or every review thread is resolved.
Code decides that; a model with no tools writes the one or two sentences, and no message text is
stored.

The record is on the work item (`tasks show`, `owed list --all`), on the loop's ledger entry, and
under "Closed today" in the inbox's day log, which the next triage run renders. When this node
resolves the hub item itself after seeing your reply, the summary goes up with the result. An item
already resolved on the hub cannot be updated.

```yaml
extension_settings:
  owed_replies:
    close_out:
      enabled: true          # the default
      max_per_run: 5
      max_age_days: 7        # items closed longer ago are left alone
```

A read that fails is retried on later runs, three tries in all, then recorded as `could not read
the source`. A source with no reader (Teams, Outlook) is recorded that way at once.

## Upgrading a node to the close-out step

Close-out is a step of `owed-reply-track`, so a node on the earlier version does not run it:
`owed run` says so and everything else works as before. Draft and activate the new version:

```bash
agentic-co sop revise owed-reply-track asops/owed-replies/owed-reply-track.yaml --author you
agentic-co sop activate owed-reply-track 2     # the number `revise` printed
```

## Put the draft in the destination (optional)

Off by default. It needs three things.

**1. A placement profile**, one per chat inbox, separate from the inbox's read-only profile (which
stays read-only). Its `allowed_tools` holds the one draft-creating tool. Deny every other write
tool of the server, above all the ones that send. Tool and server names below are examples; use
what `claude mcp list` and the server show on your node.

```yaml
name: chat-drafts
kind: chat
workdir: /path/on/node/feeds/chat          # directory with the .envrc, as for the read profile
mcp_server: chat-server                    # as shown by `claude mcp list`
data_class: CONFIDENTIAL
max_turns: 6
allowed_tools:
  - mcp__chat__send_message_draft
write_allowed_ack:
  mcp__chat__send_message_draft: creates an unsent draft only its owner sees
denied_tools:
  - mcp__chat__send_message
  - mcp__chat__schedule_message
  - mcp__chat__add_reaction
output_schema: {type: object}              # replaced by the adapter's own schema
```

**2. The node config**, under `owed_replies:`

```yaml
    placement:
      enabled: true
      draft_tool: mcp__chat__send_message_draft
      profiles:                            # keyed by inbox config path, or by source name
        /path/on/node/inbox-chat.yaml: /path/on/node/feeds/chat-drafts.yaml
```

**3. The four-step procedure.** A new node gets it from the commands above. A node whose active
`owed-reply-draft` is the three-step v1 keeps working and places nothing until revised. The
change set `sop revise` takes has no `asop_id` line:

```bash
sed '/^asop_id:/d' asops/owed-replies/owed-reply-draft.yaml > owed-reply-draft-v2.yaml
agentic-co sop revise owed-reply-draft owed-reply-draft-v2.yaml --author you
agentic-co sop activate owed-reply-draft 2    # or whatever version `revise` printed
```

Placement is refused (the draft stays on the item, with the reason) when the draft tool's name has
no `draft` in it or says it sends one (`send_draft`), the profile does not allow it, or the profile allows any other tool whose name
looks like a write. `owed run --dry-run` says how many drafts would be placed.

On the item, the first line of the draft section is `Draft is in <where>: <link>`, or
`Draft is below. Open: <link>`. The item keeps its link in `metadata.owed_reply.link` and the
outcome in `metadata.owed_reply.placed` (`where`, `link`, `at`, `ok`, `detail`, and `stale`).

### Limits of placement

- **The write check reads tool names.** A tool that writes under an innocent name is not caught,
  and `--allowedTools` does not undo permissions granted by the settings of the feed directory or
  of the account. Keep send tools in `denied_tools` and grant nothing extra there.
- **"Placed" is what the placing model reports.** The runtime checks the shape of its answer, not
  the destination. The draft text is handed to that model to copy; open the draft and read it
  before you send.
- **The same text is placed at most once per item.** If a placement run does not report back
  (timeout, unreadable answer), a draft may or may not exist; that text is not tried again.
- **Old drafts cannot be deleted.** When a new message makes a placed draft stale, the item says
  an older draft may still be there. Some tools allow one draft per conversation and will refuse
  the new one; the item then says so and the new draft is on the item.
- Tickets have no private draft (the only write would publish a comment), so nothing is written:
  the item links the ticket and you paste the draft. Sources without drafts behave the same.
- A draft that only needs you (`NO DRAFT`) places nothing.

## The two ASOPs

`asops/owed-replies/owed-reply-track.yaml` (collect, file, close out, select) and `owed-reply-draft.yaml`
(gather, classify and draft, attach, place). Runs are ordinary ASOP runs with deterministic gates,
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
`fetch_context(ref, inbox_config, open_feed)`, then `register_owed_source(name, factory)`. For a
tool with private drafts also set `supports_drafts = True` and implement
`place_draft(ref, draft_text, inbox_config, open_feed)` (and `item_link` if a permalink is not
enough).

## Failures

A thread that cannot be read, or a draft that fails, is written on the item with the reason, and
the run's step is left `failed`. It is not retried on its own; `owed draft <id>` retries.
`owed run` exits non-zero when a step failed or an inbox could not be read, and an unread inbox
closes nothing.

## Limits

- **The hub gets the item when it is filed, not the draft.** The hub has no call to update an
  open item, so a draft added later is readable on the node only, unless you asked for it by
  answering the item ([work pickup](work-pickup.md#on-an-owed-reply-the-answer-is-the-instruction-for-the-draft)). (If the hub was unreachable at
  filing and the draft exists by the next sync, the draft goes up with the item.)
- The draft, evidence and summaries are stored in the node's `tasks.jsonl`. Message text read for
  context is held in a mode-0600 file under `<node>/owed/` and removed when the run ends.
- New messages on an item with a draft remove the draft; it is redone if still due.
