# Feeds

**A directory + a Claude account + a tool allowlist = a feed.**

A feed profile is a directory bound by direnv (`.envrc`) to one Claude config
(`CLAUDE_CONFIG_DIR`, possibly a Bedrock setup), plus a per-connection list of
read-only tools. The harness runs `direnv exec <workdir> claude -p ...` (plain `claude -p` when no
`.envrc` exists in the workdir or above it: a machine with a single Claude login needs no direnv), so the
child inherits that directory's account and MCP servers. Slack, Jira, Teams and
Azure DevOps (messages, email, tasks) all use the same mechanism; only the
profile's tool lists differ.

Code: `agentco_harness/feeds/` (`profile.py`, `preflight.py`, `runner.py`,
`templates/*.yaml`). The Slack and Jira templates ship verified; the others (GitHub,
Azure DevOps, Outlook, Teams) are headed UNVERIFIED until probed on a node.

## The tool list is enforced

`--allowedTools` only adds to what the machine's and the account's settings already
allow. So every run also carries a `PreToolUse` hook that blocks any call whose tool
is not in `allowed_tools`: inbox reads, labelling, thread reads and sweeps alike. A
profile that must write (a draft, say) lists that one tool with its
`write_allowed_ack`, and nothing else gets through.

The hook also lets through what the CLI needs: `ToolSearch`, `StructuredOutput`, and
`Read` of a listed tool's result that the CLI saved to a file because it was too
large. Other built-ins (`Bash`, `Read`, `Grep`) are blocked. Other hooks run as
before; the run forces `disableAllHooks` off, and no feed runs where managed settings
turn hooks off.

## Adding a connection

1. Copy `agentco_harness/feeds/templates/<kind>.yaml` somewhere outside the repo.
2. Create the workdir with an `.envrc` that exports the account's
   `CLAUDE_CONFIG_DIR` (and any provider variables), then `direnv allow` it.
3. Set `workdir` and `mcp_server` (the name `claude mcp list` prints).
4. Probe tool names headlessly from the workdir: `direnv exec <workdir> claude mcp list`,
   then a small `claude -p` run that asks the server to list its tools. Copy the
   exact names.
5. Fill `allowed_tools` (read-only, explicit, full `mcp__<server>__<tool>` names) and
   `denied_tools` (every write tool the server exposes).
6. Load the profile (`load_profile`) and run `preflight`; fix whatever it reports.

## Jira (verified 2026-12-01)

Server: the Atlassian remote MCP (`https://mcp.atlassian.com/v2/mcp`), shown by
`claude mcp list` as `atlassian`. It exposes 19 tools; the template allows five, all read:

| tool | use |
|------|-----|
| `mcp__atlassian__atlassianUserInfo` | the user's accountId |
| `mcp__atlassian__getAccessibleAtlassianResources` | cloudId and site URL (for `workspace_base_url`) |
| `mcp__atlassian__searchJiraIssuesUsingJql` | the filter search (`jql`, `fields`, `maxResults`, `nextPageToken`, `responseContentFormat`) |
| `mcp__atlassian__getJiraIssue` | one issue (allowed, unused by the adapter today) |
| `mcp__atlassian__listJiraIssueComments` | comments when the search result truncates them |

Denied by name: `addOrEditJiraIssueComment`, `createJiraIssue`, `editJiraIssue`,
`transitionJiraIssue`, `createConfluenceContent`, `updateConfluenceContent`,
`executeWrite`, `executeDestructive`, plus `executeRead`, `discover`, `search`,
`searchConfluence`, `getConfluenceContent` (the generic gateways run arbitrary named
operations; the rest are out of scope). There is no "list projects" tool outside the
`executeRead` gateway, so projects are not listed.

Caveats found live:

- **Atlassian is project-scoped.** In a company's own config dir the `atlassian` server can live
  under `projects[<workdir>]` in `.claude.json`, so it exists only when `claude` is launched
  *from* the workdir. `direnv exec <dir>` does not chdir. The runner and preflight therefore
  pass `cwd=profile.workdir` to every subprocess. From any other cwd the run finds no
  `mcp__atlassian__*` tools and the model reaches for a `mcp__plugin_atlassian_*` name that is
  not allowlisted (an empty, apparently successful result). Slack is user-level and unaffected.
- `listJiraIssueComments` trips the write-verb guard ("comment"); the template carries a
  reasoned `write_allowed_ack` for exactly that tool.
- The Jira run is slower than Slack (a search plus embedded comments for every issue);
  set `max_turns` to about 30 in your private profile and keep filters narrow.

## What validation refuses

- any `*` in a tool list (a wildcard silently admits future write tools);
- an allowed tool whose name carries a write verb (send, post, create, update,
  delete, remove, react, upload, schedule, draft, comment, transition, assign,
  edit, write, add) unless `write_allowed_ack` gives a reason for that exact tool;
- `Bash`, `Write`, `Edit` in `allowed_tools`;
- `--dangerously-skip-permissions` anywhere in the profile;
- an empty `denied_tools`.

## Hub requests, harness executes

The hub files an hourly recurring bead per feed. The harness on the machine
that holds the account pulls the bead, runs preflight, then runs the feed and
reports the structured result back. The hub never holds the account.

Both steps return values rather than raising: `PreflightFailure` and
`FeedFailure` have a `.notice()` for the caller to surface loudly. An empty hour
must never look like a quiet inbox, so a failed run is reported as a failure,
never as zero items. A run whose output is missing, not JSON, or violates
`output_schema` is a failure.

## Traps

- **`--strict-mcp-config`**: without a matching `--mcp-config` it drops every MCP
  server, plugin-provided ones included. The runner never emits it.
- **Wildcards**: `mcp__server__*` allows tools added later. Always list names.
- **SSO / OAuth expiry**: an MCP that needs auth looks connected to nobody. Preflight
  checks `claude mcp list` each run and reports "MCP needs auth" or "SSO expired"
  with the profile's `refresh_hint`.
- **claude.ai connectors vs plugin MCPs**: claude.ai connectors belong to a
  claude.ai account and are not available under Bedrock. MCP servers provided by
  plugins are. For a Bedrock-bound feed, use the plugin MCP.
- **Untrusted text**: message bodies are data. The prompt goes to the child on
  stdin; no shell is involved at any point.

## Progress lines

Every run prints two lines to stderr, so a long read is not silent: `[feed] <profile name>: <what>…`
when it starts, and the same label with `ok` or `failed: <reason>` and the duration when it ends.
Nothing read from the source is in them.
