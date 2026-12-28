# Inbox triage (hourly)

Hub requests, harness executes. The hub files one hourly recurring bead of type
`inbox_triage`; the harness on the machine that holds the Slack account (the node
that owns the feed profile) pulls it and runs the handler. The hub never touches
the account.

Code: `agentco_harness/inbox/handler.py` (run + cycle handler),
`inbox/urgent.py` (pings), `ext/inbox_triage.py` (registers the handler).

## What one run does

1. Reserve the hourly period (`schedules.reserve`, key `inbox_triage_run` + UTC hour).
   A second cycle or a second bead in the same hour returns `duplicate` and does nothing.
2. Outside working hours: record a heartbeat (`skipped:outside_working_hours`) and stop.
3. Preflight the feed. On failure: write the loud `FEED FAILED` notice to the brief,
   send a content-free `feed_failed` ping, record a failed heartbeat, fail the bead.
4. Fetch each allowlisted container, then replies in threads you owe an answer in,
   then the mentions sweep, then (Slack) one search for your OWN recent messages, used only
   to close loops, and (Jira, with `assigned_jql`) one snapshot of your assigned issues. A per-run time budget is checked between containers; the
   rest are skipped and counted. A fetch stages its cursor only after it completes.
5. Dedupe (one item per container + ts: the same message can come from the channel read,
   a thread and the sweep), triage (deterministic floor, then the labeller), write the hourly
   brief, update the open-loop ledger (open new loops, close answered ones, expire stale
   ones), rewrite the daily brief, and only then commit watermarks. A crash before the commit means the
   next run re-fetches the same items (duplicated, never lost).
6. Send urgent pings (after the commit, so a crash cannot double-ping).

The bead result is counts and codes only, never message text.

Two sources share all of this: `source: slack` (default) and `source: jira`. The key picks
the adapter from the inbox-adapter registry through `handler.build_inbox_adapter`; nothing
else in the handler changes. Watermarks are stored per source (`jira` + filter id).

## Node config (private, never in the repo)

A YAML file on the node, named by the bead's `metadata.inbox_config` or the env var
`AGENTIC_CO_INBOX_CONFIG`.

```yaml
user_id: U0XXXXXXX
allowlist: [C0AAAAAAA, D0BBBBBBB]
workspace_base_url: https://<workspace>.slack.com
feed_profile: ~/feeds/slack-work/profile.yaml
output_dir: ~/vault/inbox          # brief-YYYY-MM-DD.md land here
state_dir: ~/.local/state/inbox    # watermarks.json, open.json, urgent.jsonl (default output_dir/.state)
keywords: [outage, p0]
working_hours:                     # default Mon-Fri 08:00-18:00, local zone
  days: [mon, tue, wed, thu, fri]
  start: "08:00"
  end: "18:00"
  timezone: America/Sao_Paulo      # omit for this machine's zone
  # always: true                   # 24x7
time_budget_minutes: 12
sweep_mentions: true
triage_agent: claude               # must be allowed CONFIDENTIAL by egress policy
urgent_reasons: [mention, keyword] # floor reasons that ping (dm also available)
max_pings_per_run: 5
urgent:
  sink: file                       # default; see below
  path: ~/.local/state/inbox/urgent.jsonl
silent_periods: 3
daily_dir: ~/vault/brief           # daily-YYYY-MM-DD.md; may be shared by several sources
loop_max_age_days: 14
# jira only:
# assigned_jql: assignee = currentUser() AND statusCategory != Done
```

## The two briefs

- `brief-YYYY-MM-DD.md` in `output_dir`: the hourly **log**, one appended section per run,
  listing only what arrived since the last run. Useful for auditing a run.
- `daily-YYYY-MM-DD.md` in `daily_dir` (default `output_dir`): the brief you **read**. It is
  rewritten after every run from durable state, so it always covers the whole day:
  1. **Urgent**: open loops that triggered an urgent ping.
  2. **Waiting on you**: every open loop in the ledger, oldest first, with its age. A loop
     stays here across hours and days until you answer it or it expires.
  3. **Your issues** (Jira with `assigned_jql`): blocked first, then in progress, then to do,
     with due date, priority, sprint, and a `Was → Now today` marker when the status changed
     today. Issues that left the query today (done or reassigned) are listed once.
  4. **Missed today** (addressed to you, labelled fyi), **Knowledge today**, **Unclassified**.
  A footer counts the day's runs, failures, and the fyi/noise items not listed.

  Several sources can point `daily_dir` at the same folder: each writes its own section
  (`.sections/<day>/<source>.md`) and the file is composed from all of them, Slack first.

Names: the Slack run returns `author_name` next to the user id; the brief shows the name.

### When a loop closes

- a reply of yours in the loop's thread;
- any later message of yours in the same DM or group DM (people answer inline there);
- a later comment of yours on the same Jira issue;
- the thread going quiet for 14 days (Slack), or `loop_max_age_days` (default 14) since the
  loop was opened, for loops the run cannot follow.

A later message of yours elsewhere in a channel does not close a loop: it may be about
something else. Your own messages come from the channel reads and from one
`from:<@you>` search per run (metadata only; the text is not requested).

## Urgent pings

`build_urgent_payload()` is the only payload builder. It allowlists keys and shapes:
`kind`, `count`, `container_id`, `permalink`, `item_key`, `reason` (a short code). No text,
author, or summary can pass. The default sink appends JSON lines to a local file. The real
channel is chosen in config and added without touching the handler:

```python
from agentco_harness.inbox.urgent import register_urgent_sink
register_urgent_sink("my-channel", lambda cfg: MyNotifier(cfg))   # send(payload: dict)
```

then `urgent: {sink: my-channel, ...}`. A failing sink never fails the run (counted as `ping_errors`).

## Registering the handler

Add the extension module to the node config:

```yaml
extensions:
  - agentco_harness.ext.inbox_triage
```

An unregistered `inbox_triage` bead would take the ordinary executor path, so keep this
in step with the recurring bead.

## How the hub files the recurring bead (do not run until the account node is ready)

The recurring definition lives in the hub's `recurring.jsonl`; its `payload` becomes the
bead's metadata. Pin the bead to the node that holds the account with the node's
routing key as your hub does for other node-bound work.

```json
{"id": "inbox-triage-hourly", "title": "[Inbox] hourly triage",
 "schedule": {"every": "1h"}, "catch_up": "latest",
 "payload": {"type": "inbox_triage", "task_class": "agent",
             "inbox_config": "/path/on/node/inbox.yaml"}}
```

`catch_up: latest` matters: after downtime the hub spawns one bead, not a backlog. Each
hub spawn is already one-shot per period; the handler's own reservation covers the second
line of defence (retries, two nodes pulling).

## Silent hours

Every non-duplicate run leaves an observation row in `schedules.jsonl`
(subject `inbox_triage_run`): `ok`, `partial`, `skipped:outside_working_hours`, or
`failed:<code>`. `silent_gap(tasks_path, now)` returns the last three completed hourly periods
if ALL lack a row, meaning the handler did not execute at all (node down, bead never pulled).
Call it from any audit. The handler also checks itself: the first run after such a gap
records `silent_gap_periods` and sends a `silent_hours` ping. The stock
`schedules audit` only flags zero firings over its whole window, so it cannot see this on its own.

## Feed profile contract

The profile's `output_schema` must accept the adapter's contract
(`ext/slack_inbox.OUTPUT_SCHEMA`: `items[]` of `id, author, ts, permalink, text`, plus
optional `next_cursor`) and the labeller's `items[]` of `key, label, reason`. The shipped
`templates/slack.yaml` schema (`source, summary`) does not match either; adjust it in your
private copy.

## Jira source

Tool names follow the feed profile: a server registered as `plugin:atlassian:atlassian` gives
`mcp__plugin_atlassian_atlassian__*`, used from `allowed_tools` (or `adapter_options.tool_prefix`).
The default is `mcp__atlassian__`.

Same run, same brief, same ledger, watermarks and pings. Only the feed profile (Atlassian
tool list, see `docs/feeds.md`) and the adapter (`ext/jira_inbox.py`) differ. Private node
config (names are examples):

```yaml
source: jira
user_id: <your Atlassian accountId>   # from mcp__atlassian__atlassianUserInfo
workspace_base_url: https://<site>.atlassian.net
jql_filters:                          # these are the containers; their ids are the allowlist
  - id: mine
    jql: assignee = currentUser() OR reporter = currentUser() OR comment ~ currentUser()
feed_profile: /abs/path/jira-profile.yaml   # workdir ABSOLUTE (a literal ~ is not expanded)
output_dir: /abs/path/inbox-jira
working_hours: {days: [mon, tue, wed, thu, fri], start: "04:00", end: "20:00", timezone: America/Sao_Paulo}
sweep_mentions: false                 # there is no Jira mentions sweep
```

How it maps (all in code, the model only copies rows):

- Containers are the JQL filters. The adapter appends `AND updated >= -Nm ORDER BY updated ASC`
  (a relative window, so no user-timezone or minute-granularity surprises) and then applies the
  exact `ts > watermark` filter itself. Do not put `ORDER BY` in a filter (rejected).
- Items are comments (`ts` = created) and issue updates (`ts` = `updated`), as epoch seconds so
  watermarks, dedupe and brief ages work as for Slack. An issue update that is explained by a new
  comment on the same issue (within 60 s) is dropped; the comment is the item.
- `addressed_to_me` = the account id appears in the text or in the mention ids the run copied,
  OR the issue is assigned to / reported by the user (compared here). The model's own opinion
  is never read. Own items are never addressed and never triaged. Addressed items get
  `strict` retention, others `standard`.
- Permalink = `workspace_base_url` + `/browse/KEY-1` (+ `?focusedCommentId=ID`), always built
  here; dedupe key `KEY:comment-id` or `KEY:updated-ts`.
- Stage-then-commit watermark, rate-limit retry-once, no text in logs or errors: as Slack.

Caveats: an issue update carries no author and no diff (the search cannot say who or what
changed), so it appears as author `Jira` with the summary as text. A Jira loop closes when a
later comment of yours on the same issue is read (matched on the issue's permalink); otherwise
it expires after 14 days. The brief shows the commenter's display name, not an id.

`assigned_jql` adds one search per run returning key, title (kept, truncated to 120
characters), status, status category, priority, due date, sprint and a blocked flag (Flagged,
or an open "is blocked by" link). The snapshot lives in `state_dir/assigned.json`; a failed
snapshot keeps the previous one and is counted as `assigned_failed`.

## Outlook, Teams, GitHub and Azure DevOps sources (UNVERIFIED live)

Built against the published tool lists; each template is headed UNVERIFIED until the tool names
are confirmed on a node with `claude mcp list` and one probe run. Same run, same briefs, same
ledger as Slack and Jira.

### `source: outlook` (Microsoft 365 connector)

- `user_id`: your email address. `allowlist`: mail folder names (usually `[Inbox]`).
- One folder search per page after the watermark, oldest first, no `query` (the connector
  refuses a folder + date + query combination). Missing recipients or conversation id are read
  with `read_resource`, capped per run.
- Addressed to you = your address in **To** (not CC) and a sender that does not look automated
  (no-reply, notifications, newsletter, ...; extend with `adapter_options.automated_senders`).
  Email is never a `dm` container, so a newsletter cannot be forced into "needs reply".
- A loop closes when a later message of yours in the same conversation appears in Sent Items
  (one metadata-only search per run).

### `source: teams` (Microsoft 365 connector)

- `user_id`: your email/UPN; `user_name`: your display name (needed for channel mentions).
- `allowlist` entries: `chats` (every 1:1, group and meeting chat message sent to you, one
  search) and `team:<teamId>/channel:<channelId>` for channels you want read.
- A 1:1 chat is a `dm` (always surfaced). Group chats and channels count as addressed when your
  display name appears as a whole word. One search per run finds channel mentions of your name
  outside the allowlist; one finds your own messages, which close chat and thread loops.

On GitHub and Azure DevOps, a review request, an assignment, a mention and a review comment are
facts, not judgements: an item addressed to you is `needs_reply` whatever the labeller says, so it
opens a loop and [owed replies](owed-replies.md) can file it. Forced this way it does not ping.
The loop and the brief state keep the pull request or work item title (truncated to 120
characters); comment text is still never stored.

A message is identified by its own id on these two sources, so a pull request matching two
filters appears once and two comments in the same second stay two.

### `source: github` (GitHub MCP server)

- `user_id`: your login. `filters` (or `jql_filters`): `[{id, query}]` in GitHub search syntax,
  without `sort:` or `updated:` (the adapter adds them). Typical:
  `review-requested: is:pr is:open review-requested:@me`, `mentions: mentions:@me is:open`,
  `assigned: is:open assignee:@me`, `my-prs: is:pr is:open author:@me`.
- Addressed to you = a review requested from you, assigned to you, `@you` in a comment,
  failing checks on a PR you opened, or anyone else's comment, review comment or review body
  on a PR you opened. Comparisons are made in code from the raw rows.
- That last rule covers automatic reviewers that never mention you. Such an item has the reason
  `review_comment` (a mention keeps `mention`) and its brief line starts with
  `Review comment on your PR`. It pings only if `review_comment` is in `urgent_reasons`.
  A review with an empty body (a bare approval) is not a comment.

  ```yaml
  adapter_options:
    own_pr_comments: true            # false turns the rule off
    ignore_authors: ["noisy[bot]"]   # default: none. `[bot]` is optional. Affects this rule only
  ```

- The search tool follows the filter's own qualifier: `is:pr` uses `search_pull_requests`,
  `is:issue` uses `search_issues`, neither runs both (the server scopes each tool to its type).
- Tool names follow the profile. A plugin or connector registers the server under another name
  (`claude mcp list` shows `plugin:github:github`, tools are `mcp__plugin_github_github__<tool>`).
  In the node's profile set `mcp_server` to the listed name and write both tool lists with that
  prefix, **including `denied_tools`**, or the deny list matches nothing. The adapter takes the
  prefix from `allowed_tools`; `adapter_options.tool_prefix` overrides it. Only
  `mcp__[A-Za-z0-9_]+__` is accepted, and the run fails if the allowlist lacks a tool the
  prompt would name.
- A later comment, review comment or review of yours on the same issue or PR closes the loop.

Failing checks on a pull request you opened come from its check runs (`pull_request_read`,
`get_check_runs`), with legacy commit statuses as a fallback. They are seen only when the pull
request itself has been updated since the last run: a check that fails later without any other
change is not listed.

### `source: ado` (Azure DevOps MCP server)

For teams whose code lives in Azure DevOps. Server: microsoft/azure-devops-mcp, registered as
`ado`; profile `templates/ado.yaml`.

```yaml
source: ado
user_id: name@example.com                     # your sign-in name (uniqueName)
workspace_base_url: https://dev.azure.com/example-org   # required: links are built from it
filters:
  - {id: reviews, query: reviewer}            # open PRs you review (or reviewer:<project>)
  - {id: my-prs,  query: created}             # open PRs you opened (or created:<project>)
  - {id: work,    query: "assigned:Example"}  # work items assigned to you; project required
feed_profile: /abs/path/ado-profile.yaml      # workdir ABSOLUTE
output_dir: /abs/path/inbox-ado
# adapter_options:
#   own_pr_comments: true                     # as for GitHub
#   ignore_authors: ["Noisy Service"]         # unique name or display name; default none
#   user_guid: 00000000-0000-0000-0000-000000000000   # to match @<GUID> mentions on PRs you do not review
#   page_size: 10                             # open PRs per run of the list
#   max_pages: 5
```

- Addressed to you: a PR waiting for your vote (and the comments on it), anyone else's comment on
  a PR you opened (reason `review_comment`, as for GitHub), a mention of you, or a change by
  someone else to a work item assigned to you.
- Mentions are `@<your GUID>` in the comment. The GUID is taken from the reviewer list of PRs you
  review, or from `user_guid`.
- Tool names follow the profile, exactly as for GitHub (default prefix `mcp__ado__`). If the
  server is registered under another name, rewrite both tool lists with its prefix. A server name
  containing `-` is refused; register it as `ado`.
- A loop closes on a later comment of yours on the same PR, your vote on someone else's PR, or
  your own change to the work item. Otherwise it expires as for GitHub.

Limits:

- The pull request lists have no "last updated" date. A review request is dated by the PR's
  creation or a newer system comment (reviewer added, push, vote). One added without either, or
  older than the first-run lookback, is not surfaced.
- A fetch fails, instead of skipping PRs, if there are more than `max_pages x page_size` open ones.
- Build and policy failures on your PRs are not read.
- Work items: at most 200 per project; only title, state and who changed it, not comments.
