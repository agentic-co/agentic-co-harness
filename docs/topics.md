# Topic records

A topic is a vendor, a project or a workstream. Its record is one shared memory
item on the node's hub, revised in place as new chat threads, tickets and
meetings arrive. A brief or a ritual reads the record and only then looks for
what is newer.

## Set up

1. Turn on memory writes ([install](install.md#memory-writes-optional)). The hub
   and its drainer must know the `memory_revise` verb.
2. Create the record once (`agentic-co memory remember`), deliver it, and take its
   id from `agentic-co memory search`.
3. List the topic in `topics.yaml`, beside the node's task store:

```yaml
topics:
  - slug: vendor-alpha
    title: Vendor Alpha
    item_id: mem-0123456789ab
    match:                         # any one of these is enough
      containers: [C0EXAMPLE]      # inbox container ids
      ticket_keys: [EXM-12]
      ticket_prefixes: [ALPHA]     # ALPHA-1, ALPHA-2, ...
      terms: [Vendor Alpha]        # whole words, in a summary or a meeting
```

4. Say what feeds it, in `config.yaml`:

```yaml
extensions: [agentco_harness.ext.topic_memory]
extension_settings:
  topic_memory:
    inboxes: [inbox-slack.yaml]    # inbox triage configs; see "Sources" below
    meetings_dir: meetings         # optional
    link_limit: 40                 # links kept per section
    lookback_days: 14              # how far back day logs are read
    max_inputs: 60                 # per topic per run; the rest wait
    model_tier: worker
    timeout_s: 600
    ask_links: 6                   # links `ask` may open for one question
    wait_s: 30                     # how long `show --refresh` and `ask` wait for the drainer
    model_workdir: ~/accounts/main # optional; see below
```

The model runs under the same account environment as the feeds. `model_workdir`
names the directory; without it, the `workdir` of the first inbox's feed profile
is used. When that directory, or one above it, has an `.envrc`, the run is
started through `direnv exec`; otherwise it uses the machine's own login. A
failed run is reported as `model_failed: auth`, `timeout`, `exit_nonzero`,
`truncated`, `not_launched` or `egress_denied`.

Give paths in full: a relative one is read from the directory the command runs in.

`meetings_dir` is this node's own folder, one sub-folder per meeting holding
`meeting.json` (a `title`, optionally a start time) and `summary.json` (any
shape; its text is read). A folder with no summary yet is looked at again. Nothing
outside the folder is opened, so put only this company's meetings in it.

## Sources

The sources are every inbox config that any `extension_settings` section lists
under `inboxes` (this one, `owed_replies`, any other). Connect one and it is read
from the next run on: chat, tickets, code hosts, mail. A thread or ticket is read
whole through that inbox's feed profile. A source that cannot be read is named in
the record under **Not reached** and in answers; its inputs wait, except where
nothing can read its threads (mail, for one) or a later read would fail the same way
(a deleted thread, a ticket with no link), where the inbox's paraphrase is used.
A Teams thread whose first message is not found on the channel's two newest
pages is read without it, and listed.

## Proposals

```sh
agentic-co topic proposals          # recurring subjects with no topic yet
agentic-co topic accept <slug>      # create its record and list it
agentic-co topic dismiss <slug>     # never propose it again
```

Inbox day-log entries of the last `lookback_days` that no listed topic matches
are grouped by ticket prefix, then by container. A group of at least
`min_entries` over at least `min_days` days is written to
`topics/proposals.json` with its match rule, the words that recur in the inbox's
paraphrases, and three links. The words are for you to read; the match rule is
the prefix or the container only. Direct messages and the Teams `chats` container
are not proposed. The scheduled task refreshes the file.

```yaml
extension_settings:
  topic_proposals:
    owner: <label owner>      # required to accept: who the new record belongs to
    level: internal
    layer: shared
    min_entries: 3
    min_days: 2
```

`accept` queues the record (`memory_create`). The hub names it, so the topic is
added to `topics.yaml` once the drainer has published it: at once if that happens
within `wait_s`, else on the next `topic proposals` or scheduled run.

## Ask

```sh
agentic-co topic ask "what seat price did Vendor Alpha give?" [--topic vendor-alpha] [--json]
```

The topic is the one named, else the one whose title, terms or ticket keys the
question uses, else the one the hub's memory search finds. The record is updated
first. If it does not hold every word the question turns on, the newest links are
opened, read in memory only, and one tool-less model run answers with a link per
claim and an "as of" time. A claim citing anything else is dropped. A claim is
never cut short: past twenty the answer says how many more there are, and one
that quotes a source is left out and counted, with its link. No matching
topic is answered "not in memory". **Owner notes** are not sent to the model: the
command prints them as they are, labelled, under the answer (`owner_notes` in
`--json`). In code: `topic_memory.ask(config, question)`.

## Use

```sh
agentic-co topic list
agentic-co topic show vendor-alpha              # the record on the hub
agentic-co topic show vendor-alpha --refresh    # update first, then show
agentic-co topic update --all
agentic-co recurring add "Topic records" --every 1d --type topic_record_update
```

An update only queues a revision; the drainer publishes it, and the next run
reads the receipt. Until then the topic is `in_flight` and nothing else is pushed
for it. A refused revision (the record changed meanwhile, or the hub said no)
keeps its inputs for the next run.

`topic check` and the scheduled task fail while the last revision was refused or
lost, until one is published. The same refusal twice in a row stops the topic for
24 hours (`refused_twice`), so no model run is paid for one that will not be
taken. After fixing the cause, delete `topics/<slug>.refusal.json` to retry now.

As a ritual source ([the ritual settings](../asops/company-rituals/)):

```yaml
extension_settings:
  ritual:
    sources:
      - {name: vendor-alpha, kind: command, argv: [agentic-co, -c, /path/to/node/config.yaml, topic, show, vendor-alpha]}
```

## The record

`Owner notes`, `State`, `Open actions`, `Open questions`, `People`, `Meetings`,
`Threads`, `Tickets`. Write corrections under **Owner notes**: they are kept
exactly and are not sent to the model. `People` is kept too. The model writes only
`State`, `Open actions` and `Open questions`; code writes the links. To keep the
record under 20,000 characters the oldest links go first.

## Agent actions

Off unless switched on:

```yaml
extension_settings:
  topic_memory:
    agent_actions: true
    agent_actions_per_day: 2       # new beads per topic per day
    owner_names: [Sam]             # optional, besides the inboxes' own users
    agent_web: false               # optional: web search and fetch
```

After an update, and on `agentic-co topic actions <slug>`, each open action held
by the node's owner is sorted by one tool-less model run into `prepare`
(research, find a document, summarise, draft) or `owner_only` (decide, send,
approve, attend, anything touching production, money or other people). Anything
but a clean `prepare` is `owner_only`, and so is an action holding a web
address. The owner is matched by exact name, ignoring case: `owner_names`, the
node's `hub.human`, and each inbox's `user_id` and `user_name`.

A `prepare` action becomes one bead for the `topic-reader` executor, which the
cycle provides when `agentco_harness.ext.topic_memory` is under `extensions:`.
The bead holds the action, the topic, the record's item id and the record's
links, and asks for at most 400 words with a source link per claim. The run's
text output is stored on the bead by the code; the agent writes nothing.

### What the prepared-action agent can and cannot reach

The action was derived from messages, so the limit is enforced, not asked for.

- **It can** call the tools in `allowed_tools` of each connected inbox's feed
  profile, less any whose name looks like a write (a `write_allowed_ack` counts
  only for a name that starts with get, list, read or search) and any a profile
  denies. These read everything that account can see, not only this topic's
  channels, tickets or repositories. It can also load tool definitions
  (`ToolSearch`), and search and fetch the web when `agent_web: true`.
- **It cannot** run a shell, read or write local files, start other agents, use
  skills, or call any other tool, including one the machine's settings allow: a
  `PreToolUse` hook blocks every name outside the list. `@path` mentions in the
  action are defused. `work` and `topic ask` do not run these beads, chat on
  them is not answered, and a failed run opens no follow-up bead.
- **`agent_web` is a way out.** A fetched address can carry what the run has
  read to any server. Leave it off unless that is acceptable.
- **It trusts the profile.** A tool that changes something under a name that
  reads like a lookup would be allowed if a feed profile lists it.
- **What it reads** is not saved as a session (`--no-session-persistence`). Hooks
  configured on the machine still run and could log it. The answer is kept in
  the bead store and `topics/prepared/`, and its first sentence goes into the
  shared record.

Nothing is filed, and `topic check` says why, when the extension is not listed,
managed settings turn hooks off, or there is no read tool to give.

The same action never files twice: it is matched without case, punctuation,
dates and "(since …)", and a rewording within `lookback_days` that shares 0.8 of
its words (and every number) counts as the same. An action matching the
clean-room list is never filed, and nothing is filed when the node has no list.
A failed bead is reported by `topic check` and filed again at most once a day.

A finished bead's answer is written to `topics/prepared/<slug>/<bead id>.md`,
and the next update adds one line under **Prepared for you** in the record: date,
bead id, the answer's first sentence, and that path. `topic ask` can cite it.
`topic check` also lists actions waiting for a bead and finished beads not yet
attached.

## What starts an update

A message the inbox triage logged, a meeting in the folder, or the daily sweep.

The triage does not log your own messages, so **a conversation where only you
posted starts no update until the daily run sweeps the topic's listed
containers**. Once a day, each container under `match.containers` that an inbox
allowlists is read for your messages, back to the last sweep (the first time,
`lookback_days`). The sweep does not find:

- your reply in an older thread that the channel history does not list;
- anything in a container the topic does not list (a term or ticket match alone
  sweeps nothing);
- your messages in Teams `chats`, which the adapter cannot read by sender.

A sweep reads at most 30 pages per container (`adapter_options.max_pages` in the
inbox config overrides it). One that stops there is listed as **sweep
incomplete**, and the next day's sweep starts from the same point.

Once a thread is matched by any message in it, it is read whole, your replies
and the first message included.

## Limits

- Threads are read only in containers the inbox allowlists.
- Message and meeting text is held in memory and never written by this feature.
  The model run that reads it saves no session and runs no hooks; the feed runs
  that fetch it save no session. Hooks configured on the machine still run during
  feed runs, and a hook that logs tool results would log what was read.
- A sentence or line of the model's answer that repeats eight words of a source
  (or a whole short message from a strict-retention inbox) is left out, and the
  run result counts it as `withheld`. A section this would empty keeps its
  earlier text (`state_kept_previous` and its two siblings).
- A hand-added section whose header only starts with a known name (a
  `## Meetings (old)` beside `## Meetings`) is kept as it is, so the record can
  carry both.
- The record holds permalinks. A clean-room list that names your chat host under
  `internal_domains` refuses the whole revision (`clean_room_refused`).
