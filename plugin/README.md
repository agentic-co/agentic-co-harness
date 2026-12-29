# agentic-co plugin for Claude Code

Connects a Claude Code profile to the `agentic-co` runtime and an AgentCo hub.
Everything here is a thin wrapper over a command that already exists; the plugin
holds no business logic and no site configuration.

| Piece | What it does |
|---|---|
| MCP server `agentco` | Runs `agentco serve-mcp` (the hub's MCP surface). |
| SessionStart hook | Prints your queue at session start. Silent and exit 0 if nothing is configured or a binary is missing. |
| Skill `file-bead` | `agentic-co tasks create`, attached to a goal bead you name. |
| Skill `gates` | `agentic-co partition ...`. You invoke it; the model never does. |
| Skill `doctor` | `agentic-co doctor` plus `agentic-co hub status`. |
| Skill `memory` | `agentic-co memory search` / `get` / `history` / `remember` / `revise`. Experimental, see below. |

## Requirements

`agentic-co` and `agentco` must be on the `PATH` of the shell that starts Claude
Code (see `docs/install.md`). The plugin does not care which venv they live in.
Without them the MCP server fails to start and the hook stays silent.

## Install into one profile

From a shell, for the profile you want (for another profile, set its own
`CLAUDE_CONFIG_DIR` first):

```
claude plugin marketplace add agentic-co/agentic-co-harness
claude plugin install agentic-co@agentic-co
```

Or inside a running Claude Code session: `/plugin marketplace add agentic-co/agentic-co-harness`
(or a local clone's path), then `/plugin install agentic-co@agentic-co`.

Then set the variables below in an environment you keep private (a shell profile
or env file you do not commit) and restart Claude Code.

## Environment variables

All optional; unset ones are passed as empty strings and the hub's own defaults
apply. Nothing in the plugin names a host.

| Variable | Used by | Meaning |
|---|---|---|
| `AGENTCO_ACTOR` | MCP server, hook | Who you are on the hub. Setting it turns on the hub session hook. |
| `AGENTCO_REGISTRY_URL` | MCP server | Hub URL. Unset means local-files mode (see the hub's `docs/participation.md`). |
| `AGENTCO_SECRET` | MCP server | The actor's shared secret. Never put it in a file you commit. |
| `AGENTIC_CO_CONFIG` | hook, all skills | Path to the node's `config.yaml`. Setting it turns on the `agentic-co me` briefing. |
| `AGENTCO_HUB_SECRET` | `memory search` | Hub secret for the runtime's own hub client (unless `identity:` is declared in config). |
| `AGENTCO_PARTITION_SECRET` | `gates` | Transport secret for answering gates. Never stored. |
| `AGENTIC_CO_PARTITION_DIR` | `gates` | Path to your partition directory (from `agentic-co partition init`). |

## Shared memory is experimental

The hub's `/memory` is off unless its operator sets `AGENTCO_MEMORY=on`; a hub
without it answers `memory_disabled`. `memory remember` only queues an outbox
line, and only when the node's `outbox.enabled_classes` includes `knowledge`
(off by default). The clean room screens the text first.

## Uninstall

```
/plugin uninstall agentic-co@agentic-co
/plugin marketplace remove agentic-co
```

Remove the environment variables if you added them only for this.
