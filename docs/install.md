# Install and first run

Written for a person or a coding agent to follow step by step. Every step has a
check. If a check fails, stop and read [Troubleshooting](#troubleshooting)
instead of improvising.

**If you are a coding agent asked to set this up:** do sections 1–3 in order and
record each command's output. Do not install the `[lm]` extra, do not run
`agentic-co daemon`, do not set a hub URL, token or API key, and do not create
schedules or recurring tasks on a first run. If `doctor` reports something
other than the findings listed in section 3, report it as written; do not
"fix" it.

## What this is

`agentic-co` is one Python package. It keeps a local file of tasks ("beads"),
runs a cycle that dispatches them to a headless agent CLI, verifies the result,
and tells you what is broken (`doctor`). It needs no server, no hub and no
account beyond the agent CLI you already use.

## Requirements

| Need | Check |
|---|---|
| Linux, macOS, or WSL2 on Windows | Native Windows no longer fails at import: file locks go through `agentco_harness/filelock.py` (`msvcrt` there). It is not tested in CI, so WSL2 stays the supported path. |
| Python 3.11 or newer | `python3 --version` |
| `uv` | `uv --version` (install below) |
| `git` | `git --version` (the install fetches this repository) |
| Network access to `github.com` | The repository is public; no token is needed. |
| Claude Code (`claude`) on `PATH` and logged in | `claude --version`. Only needed to have beads *executed* by the `claude` backend. Install, `init` and `doctor` work without it. |

No `uv` yet:

```sh
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
```

## 1. Install

```sh
uv tool install "git+https://github.com/agentic-co/agentic-co-harness"
agentic-co --help
```

Check: `agentic-co --help` prints a command list that includes `init`,
`tasks`, `cycle` and `doctor`.

Without `uv` (needs Python 3.11+):

```sh
python3 -m pip install --user "git+https://github.com/agentic-co/agentic-co-harness"
export PATH="$HOME/.local/bin:$PATH"
agentic-co --help
```

The installed script is `agentic-co`. (`agentco` is a different, older
product.)

## 2. Create a node

A node is a directory holding `config.yaml` and `tasks.jsonl`. Use a directory
of your own, not an existing project.

```sh
mkdir -p ~/work-node && cd ~/work-node
agentic-co init --company
```

Check: it prints `Created config.yaml` and `Created tasks.jsonl`, then creates
`company/` (a folder skeleton; it reports `Registered 21 documents`) and
`.agentco/`. The live task file is `tasks.jsonl` in this directory; the
`tasks.jsonl` inside `.agentco/` stays empty.

Plain `agentic-co init` creates only `config.yaml` and `tasks.jsonl`. It is
the minimal form, and `doctor` then reports `company/` missing (section 3).
Running `agentic-co init --company` afterwards also works and keeps your
existing `config.yaml`.

Which config a command uses, in order: `--config/-c PATH`, then the
`AGENTIC_CO_CONFIG` environment variable, then the nearest `config.yaml` (or
`.agentco/config.yaml`) found by searching upward from the current directory,
then `config.yaml` in the current directory. So `agentic-co doctor` works from
any subdirectory of a node. `init` always creates its config in the current
directory and never adopts a parent's.

Two defaults in the generated `config.yaml` worth knowing:

- `llm.default_provider` is `openai`. That only matters for in-process model
  calls; beads dispatched to `claude` use that CLI's own login.
- `triage.model` is `none` on an install without the `[lm]` extra (which is
  what a pinned install is), and a DSPy-style model name when the extra is
  present. Triage is the optional LM step that orders the queue; with it off,
  beads run in queue order. A node created by an older version, or one that
  names a triage model while the extra is missing, fails doctor with
  `BROKEN lm.layer`: set `triage.model: none`, or install the extra.
- `notify.enabled` is `true` and points at `http://localhost:31337/notify`. If
  you have no notification service there, set `notify.enabled: false`.

## 3. Run doctor

```sh
agentic-co doctor; echo exit=$?
```

Exit codes: `0` clear, `1` something is BROKEN, `2` something is DEGRADED.

**A node made with `init --company` exits 2 today**, with exactly these two
findings:

| Finding | What it says | Read it as |
|---|---|---|
| `DEGRADED llm.provider_key` | The default provider has no API key. | Only affects in-process model calls. |
| `DEGRADED egress.policy` | No `inference-routes.json`. Every non-Anthropic route is denied; Anthropic (`claude`) dispatch is unaffected. | Expected until you configure other vendors. |

A node made with plain `init` exits 1: it adds `BROKEN company.dir` (`company/`
is missing, so agent documents would be discarded). That message tells you to
run `agentco init --company`; the command in this package is
`agentic-co init --company`.

`INFO` lines (`lm.layer`, `memory.prerequisites`, `identity.connections`,
`usage.telemetry`) are context, not findings. `INFO (lm.layer)` says the LM
layer is not installed and nothing needs it.

Any other `BROKEN` or `DEGRADED` line is new information. Report it as printed.

`doctor` does **not** check that `claude` is installed. If it is missing, the
first bead that needs it fails with
`claude binary 'claude' not found on PATH — cannot execute task`. Run
`claude --version` yourself.

## 4. A first task

Needs `claude` installed and logged in.

```sh
agentic-co tasks create "Write ok to result.txt" \
  -d "In the current directory create a file named result.txt containing exactly the word ok. Do nothing else." \
  --agent claude --task-class agent --timeout 300 --max-turns 10 \
  --verify-check 'test "$(cat result.txt)" = ok'
agentic-co cycle
agentic-co tasks list
```

A bead needs an executor: `--agent claude` as above, or `--assign human:<name>`
for a person. A bead with neither makes `doctor` report
`BROKEN queue.dispatchability`.

`--verify-check` is the bead's definition of done: a bead only reaches `done`
when that shell command exits 0. If the bead does not reach `done`, run
`agentic-co tasks show <id>` and `agentic-co attention`; they say why. Then
`agentic-co runs`, `agentic-co usage` and `agentic-co cost` show what the run
recorded.

Run `agentic-co <command> --help` before using a flag you have not seen here.

## A login that needs an account environment (optional)

The claude executor gives its child a cleaned environment: provider credentials in your
shell do not reach it. If the login needs them (a cloud-provider account loaded by
direnv, say), name the directory whose `.envrc` sets them up:

```yaml
executor:
  account_workdir: ~/accounts/work   # relative paths are read from the node directory
```

Claude beads, their store-backed and planner forms, and bead chat replies then run as
`direnv exec <account_workdir> claude ...`, in the same directory as before. `.envrc`
must be allowed (`direnv allow`) and `direnv` on the cycle's `PATH`. The account supplies
the credentials, so no unattended API key is added. A node with an `identity:` ignores
this: its connections are the only source of credentials. Other executors are unchanged.

## Memory writes (optional)

Writing a memory item to a hub (`agentic-co memory remember`, or `memory revise`
for one that exists) is off until two prerequisites are met. Both fail closed: without them the write is refused, and
nothing is written to disk.

1. **Enable the `knowledge` class.** `outbox.enabled_classes` defaults to
   `[work]`. Memory writes are class `knowledge`.
2. **Give the node a clean-room list.** Everything that leaves the node is
   checked against a private list of names that must not leave. It is a file
   called `clean-room.json` beside `tasks.jsonl` (or the path in
   `outbox.clean_room_path`, or `$AGENTCO_CLEAN_ROOM`). It needs
   `"schemaVersion": 1` and a non-empty `internal_names`; an empty list is
   refused because it cannot be told apart from a forgotten one.

```yaml
# config.yaml
outbox:
  enabled_classes: [work, knowledge]
```

```json
{
  "schemaVersion": 1,
  "internal_names": ["Exampleco", "Project Bluebird"],
  "never_leave": ["internal-codename"],
  "people": ["Alex Example"],
  "internal_domains": ["corp.example.com"]
}
```

Only `schemaVersion` and `internal_names` are required. Keep this file out of
version control: it is the list of what you do not want published. Terms match
whole words, case-insensitively.

`agentic-co doctor` reports this as `memory.prerequisites`: `INFO` when memory
is not set up, `DEGRADED` when it is half set up (for example a clean-room file
exists but `knowledge` is not enabled), and `BROKEN` only when
`outbox.clean_room_path` names a file that cannot be loaded. Reading memory
(`agentic-co memory search`, `get`, `history`) needs a hub (see
[connections](connections.md#the-hub-kind-and-the-hub-block)) but neither prerequisite.

```sh
agentic-co memory get <item_id>        # the item and its version
agentic-co memory history <item_id>    # who changed it, and when
agentic-co memory revise <item_id> --expected-version 3 --body-file note.md
```

`revise` takes `--title`, `--body` or `--body-file`, `--kind`, `--tag` (repeat it;
the list replaces the old one), and `--provenance-kind` with `--provenance-ref`.
It queues one `memory_revise` outbox line; it does not talk to the hub, so a stale
`--expected-version` is refused when the line is delivered. The hub must know the
`memory_revise` verb. A title is at most 200 characters, a body 20,000, and there
are at most 20 tags of 64. The whole outbox line is also limited to 64 KiB, which
a long body in a non-Latin script can reach first.

## Claude Code plugin (optional)

Connects a Claude Code profile to the runtime and a hub: MCP tools, a session-start briefing and
skills for filing beads, health checks, answering gates and memory. Run, with `agentic-co` and
`agentco` on `PATH`:

```sh
claude plugin marketplace add agentic-co/agentic-co-harness
claude plugin install agentic-co@agentic-co
```

Inside a running session the same steps are `/plugin marketplace add ...` and `/plugin install ...`.
Environment variables and uninstall are in [`plugin/README.md`](../plugin/README.md).

## Upgrading from 0.1.0

See [`CHANGELOG.md`](../CHANGELOG.md#upgrade-notes-from-010). Existing nodes keep working; run
`agentic-co doctor` after upgrading.

## Leave alone on a first run

`agentic-co daemon`, schedules and recurring tasks, and the hub (`hub.url`) are
all optional. Nothing in sections 1–4 needs them.

## Sharing what happened

To hand a run to someone else for review without sending task text, use the
metadata-only export: [`docs/audit.md`](audit.md).

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `agentic-co: command not found` | `~/.local/bin` is not on `PATH`: `export PATH="$HOME/.local/bin:$PATH"`. |
| `ModuleNotFoundError: fcntl` at startup | A version before the portable lock. Upgrade, or run it inside WSL2. |
| Python is older than 3.11 | `uv` can fetch one: `uv python install 3.12`, then reinstall. Or use a newer system Python. |
| The install cannot reach `github.com` | Network or proxy policy. Nothing else here works around it; carry a built wheel to the machine instead (`uv build --wheel` from a clone). |
| `claude binary 'claude' not found on PATH` | Claude Code is not installed or not on `PATH` for the shell that runs `agentic-co`. |

Contributors: the editable-install and test steps are in the
[README](../README.md#install).
