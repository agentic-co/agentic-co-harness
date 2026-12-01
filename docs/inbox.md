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
   then the mentions sweep. A per-run time budget is checked between containers; the
   rest are skipped and counted. A fetch stages its cursor only after it completes.
5. Triage (deterministic floor, then the labeller), write the brief, update the
   open-loop ledger, and only then commit watermarks. A crash before the commit means the
   next run re-fetches the same items (duplicated, never lost).
6. Send urgent pings (after the commit, so a crash cannot double-ping).

The bead result is counts and codes only, never message text.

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
```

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
             "inbox_config": "/path/on/kijiji/inbox.yaml"}}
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
