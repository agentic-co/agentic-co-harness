# Session sweep

Work asked for in an interactive Claude Code session is lost when nothing files
it. The sweep reads finished sessions and picks out:

- work you asked for that outlives the session,
- a turn that ended waiting on you (a decision, a login, an answer, an approval),
- something the assistant deferred or promised,
- a follow-up or a recurring need.

Work finished inside the session and plain questions are left out.

Each candidate is either `owner_waiting` (a work item for you, filed as by
`work new --key`) or `agent_work` (a pending bead with task class `agent`). By
default they are only **proposed**, and nothing is filed until you accept it.

## Set up

In the node's `config.yaml`:

```yaml
extensions: [agentco_harness.ext.session_sweep]   # needed for the schedule only
extension_settings:
  session_sweep:
    enabled: true
    propose: true                  # false: file directly
    projects_dir: ~/.claude/projects
    cwd_prefixes: []               # if set, only sessions started under these
    exclude_cwd_prefixes: []       # sessions that worked under these are never read
    idle_minutes: 20               # a scheduled run leaves newer sessions alone
    max_per_session: 5
    max_per_run: 15
    model_tier: worker
    timeout_s: 600
    model_workdir: ~/accounts/main # optional; default: executor.account_workdir
```

`projects_dir` is where Claude Code keeps transcripts. Unset, it is
`$CLAUDE_CONFIG_DIR/projects`, else `~/.claude/projects`. Set it when the node
is for one account: a scheduler and a terminal may not have the same
`CLAUDE_CONFIG_DIR`.

`agentic-co doctor` says whether the sweep is on and the directory exists.

## What a node reads

- Only transcripts under its `projects_dir`. That is the boundary between
  companies: give each node its own account's directory, or split a shared one
  with `cwd_prefixes` and `exclude_cwd_prefixes`. A path or link that leads
  outside is refused.
- Not headless runs (`claude -p`, the SDK, so no bead run is ever filed from),
  and not sessions started inside a node directory.
- Of a session, only what you typed and the assistant's final reply of each
  turn. No tool call, tool result, system text, hook output or pasted block.
- Passwords, keys, tokens and URL query strings are masked before the text
  reaches the model or the disk. The masking is by pattern and can miss one.

## Commands

```sh
agentic-co sessions sweep                   # sessions active in the last 24h
agentic-co sessions sweep --since 7d
agentic-co sessions sweep --session <id>    # one session, no idle wait
agentic-co sessions sweep --dry-run         # show candidates, write nothing
agentic-co sessions proposals
agentic-co sessions accept 1 3              # or --all
agentic-co sessions dismiss 2               # never proposed again
```

A dry run still calls the model; its cost is not recorded.

## How a candidate is checked

- It must quote the session verbatim, at most 12 words, from the turn it names.
  Otherwise it is dropped.
- It is filed once: by key `sweep:<session>:<turn>:<title>`, by the quoted words,
  and not at all when an open bead or a waiting proposal has nearly the same
  title, or the session names an item that does (it filed it itself).
- Anything that would send, post, publish, push, merge, deploy, pay or delete is
  `owner_waiting`, whatever the model says. The word check is English; the model
  is asked to write titles and bodies in English.
- An answer you write on one of these items only starts a read-only preparation
  ([work pickup](work-pickup.md)), never a code change.

With `propose: false`, `agent_work` beads run like any other agent bead, on text
a model took from your session. Keep the default until you trust the proposals.

A session is marked swept only after its candidates are written. A model failure
leaves it for the next run, as long as it is still inside `--since`.

## On a schedule

With the extension loaded, a recurring row runs the sweep in the node's cycle:

```sh
agentic-co recurring add "Session sweep" --every 1h --type session_sweep
```

## From a Claude Code hook

In `~/.claude/settings.json` (of the account the node reads):

```json
{
  "hooks": {
    "Stop": [
      {"hooks": [{"type": "command", "command": "agentic-co -c /path/to/node/config.yaml sessions hook"}]}
    ],
    "SessionEnd": [
      {"hooks": [{"type": "command", "command": "agentic-co -c /path/to/node/config.yaml sessions hook"}]}
    ]
  }
}
```

- `Stop` (after each reply) only notes that the session is in use, so a scheduled
  run waits for it to go quiet.
- `SessionEnd` starts a sweep of that session in the background and returns at
  once.

The hook always exits 0 and prints nothing to the session. Errors, and the output
of the background sweep, go to `sessions/hook.log` beside the node's task store.
