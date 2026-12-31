# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses semantic
versioning.

## [Unreleased]

### Added

- A changed title or description of a work item filed on the hub is now sent there (hub
  `work revise`), so a refreshed owed reply no longer shows its first text. That includes its
  draft and evidence. New `work update <id> [--title] [--body]` and the `work_revise` outbox
  verb. Against a hub without the route the bead records it and the sync goes on. See
  [docs/work-sync.md](docs/work-sync.md).

- Answering an owed reply drafts it: with owed-reply drafting on, work pickup gives your answer to
  the draft step as the instruction, saves the draft unsent where placement allows, and writes
  what happened on the item. See [docs/work-pickup.md](docs/work-pickup.md). Placement now also
  refuses a draft tool whose name says it sends a draft.

- Session sweep (`agentic-co sessions`, `ext/session_sweep.py`): reads finished Claude Code
  sessions and proposes, or files, what they asked for that nothing filed, on a schedule or from
  the Stop and SessionEnd hooks. Off by default; see [docs/sessions.md](docs/sessions.md).

- `executor.account_workdir`: claude beads run under that directory's account environment
  (`direnv exec`), for a login whose credentials come from it. `doctor` mentions it when
  feeds use an account workdir and the executor does not.

- Close-out of owed items: however an item closes, the next `owed run` reads its source once and
  records what happened, your note, and whether the source was still open. A new step of
  `owed-reply-track` (revise and activate it to turn it on), `close_out.*` settings and
  `owed list --all`. `sop revise` accepts a whole procedure file that names its own `asop_id`.
- One owed item per pull request: a later run updates it, with the open review comments and the
  count of open and resolved threads. Fixes: a pull request matching two inbox filters appeared
  twice, and two comments in the same second were collapsed into one.
- GitHub inbox: failing GitHub Actions checks on your own pull request are seen (check runs), not
  only legacy commit statuses.
- Each feed run prints a start and an end line to stderr (profile, what, duration, outcome), so
  `agentic-co cycle` is not silent during a long read.
- Jira inbox and owed context fetcher: a plugin- or connector-registered server works; the tool
  prefix comes from the feed profile.
- Owed replies cover GitHub and Azure DevOps: review requests, mentions, assignments, review
  comments and failing checks on your pull request become owed work items (link, repository,
  number, title, why, who asked, what is asked), with a context fetcher for drafts.
- Azure DevOps inbox source (`source: ado`, `ext/ado_inbox.py`): pull requests you review, comment
  threads on pull requests you opened, and work items assigned to you, read through the feeds
  runner. `templates/ado.yaml` is filled from the public source of microsoft/azure-devops-mcp
  (UNVERIFIED live).
- GitHub inbox: a comment, review comment or review body by anyone else on a PR you opened is now
  addressed to you, with the reason `review_comment`, so automatic reviewers surface without
  mentioning you. `adapter_options.own_pr_comments: false` turns it off; `ignore_authors` skips
  listed logins. The fetch prompt now asks for review threads and review summaries, and the
  template's `max_turns` is 40.

### Fixed

- GitHub inbox: a plugin- or connector-registered server works. The tool prefix comes from the
  profile's `allowed_tools` (or `adapter_options.tool_prefix`) instead of `mcp__github__`.
- GitHub inbox: filters with `is:pr` now use `search_pull_requests`. `search_issues` adds
  `is:issue` to the query, so they would have returned nothing. Review comments, which have no id
  field, are no longer dropped, and their permalinks use the right anchor.

### Added

- Owed replies (off by default): `agentic-co owed run|draft|list` and the ASOPs `owed-reply-track` and
  `owed-reply-draft` (`asops/owed-replies/`). What the inbox triage says is waiting on you becomes one work item
  per conversation, closed when you reply; urgent or old ones get a draft with evidence, never sent.
  See `docs/owed-replies.md`.
- Owed replies can save the draft, unsent, in the destination's drafts where the tool has them
  (`owed_replies.placement`, off by default, chat source only): a separate feed profile with one
  draft-creating tool, a fourth `place` step in `owed-reply-draft` (revise an existing node to v2),
  and a link to the conversation or ticket on every owed item.
- Company rituals: `agentic-co ritual gather|check|file|run` and the generic ASOPs `company-standup`,
  `company-standdown` and `company-weekly-retro` (`asops/company-rituals/`). Each node reads only the sources its
  own `extension_settings.ritual` config names and files decisions (with summary and options) and follow-ups as work
  items for the person on its own hub, idempotently. `work new` takes `--summary`, `--option` and `--key`; a decision
  is filed with `kind: decision`, its summary and its options so the hub's ritual view lists it.
- Work items both ways with the hub (hub ADR 0019): `HubClient.create_work`, `list_work`, `resolve`; a
  per-cycle sync (`hub_sync.py`) that files human beads up, reports done, decline and snooze, and mirrors the
  human's hub items down; `agentic-co work new|list|done|decline|snooze`. Config `hub.human`, `hub.sync`.
  See `docs/work-sync.md`.

### Changed

- `hub.intake` is now on by default when `hub.url` and `hub.executor` are both set; `intake: false` turns it off.

### Added

- `install.sh` and the `release.yml` workflow: install from a tagged GitHub Release
  (wheel verified against `SHA256SUMS`) without cloning.
- `agentic-co upgrade [--version vX.Y.Z] [--dry-run] [--restart CMD]` and
  `agentic-co --version`. Runbook: `docs/runbooks/install-and-upgrade.md`.

## [1.0.0] - unreleased

The first official release: one runtime connected correctly to one or more hubs. It requires
hub 1.1 (pinned by commit in `pyproject.toml` until the hub publishes a tag, then by that tag) and
`asop-spec>=0.6.1,<1`. Scope and per-item status: [`docs/v1-scope.md`](docs/v1-scope.md).

### Added
- Config discovery: `--config`, then `AGENTIC_CO_CONFIG`, then an upward search for `config.yaml`
  or `.agentco/config.yaml`, then `config.yaml` in the current directory.
- Machine-level connections registry and `agentic-co connect` (kinds `claude_code`, `agy`,
  `openai_compat`, `github`, `hub`), validated live; per-instance `identity:` wired into execution so
  no subprocess falls back to a machine credential.
- `hub` connection kind and `identity.hub`: the hub credential is part of the instance identity.
- Hub client correctness: idempotency key carries the hub's generated id and a report goes only to
  the hub of origin (`hub_of_origin_mismatch`); a re-lease takes the fresh attempt and a stale one is
  refused (`stale_attempt`); the lease is renewed while a pulled bead runs.
- Gate attestations: a staged gate sends one attestation per rung; judged and human gates report
  `done` without one.
- Scope claims for hub-pulled items, derived from the working directory's git origin; a conflict is a
  recorded refusal (`scope_conflict`).
- Opt-in automatic intake (`hub.intake`, `hub.intake_max_open`).
- `hub.workdir_roots`: a pulled item's `workdir` must sit under a configured root
  (`workdir_outside_roots`).
- Push outbox with a fail-closed clean-room pre-check; procedure proposals with provenance.
- Memory client: `agentic-co memory remember|search` over the hub's memory verb.
- Procedure versions pinned by content digest at the store level.
- Claude Code plugin and marketplace (`plugin/`, `.claude-plugin/`): MCP tools, session-start
  briefing and skills.
- Hub package as a pinned dependency; request signing and outbox line ids are the hub's own.
- `doctor` checks for the hub (`hub.reachable`, `hub.workdir_roots`) and memory prerequisites.

### Changed
- Prompts and messages say `agentic-co`, not `agentco`.
- `init` on an install without the `[lm]` extra writes `triage.model: none`.
- Native Windows no longer fails at import (portable file lock); WSL2 remains the supported path.

### Deferred (not in 1.0.0)
- A1: hub items as a separate journal type. Pulled items are still beads; local blocking and
  re-parenting on them are refused.
- A8: restricting hub gate checks to named checks (needs the hub's check library). Only `workdir`
  is confined.
- A Bedrock connection kind.
- B2: report and attest as outbox lines (still direct HTTP).
- B3: running the hub's outbox drainer once per cycle.
- D2 (execution refuses a digest mismatch), D3 (hub procedure fetch), E1-E3, F2 (orphan-bead check).

### Upgrade notes from 0.1.0
- **Config discovery.** Commands no longer look only in the current directory. If you relied on
  `config.yaml` being found only in the cwd, set `--config` or `AGENTIC_CO_CONFIG` explicitly, or
  check that no parent directory holds a `config.yaml` you did not intend. `init` still writes in the
  current directory and never adopts a parent's.
- **Hub connection kind.** If `hub.url` is set and `identity:` is declared, `identity.hub` is now
  required and the hub secret comes only from that connection, not `AGENTCO_HUB_SECRET`
  (`identity_hub_mismatch` if it was made for another url or actor). Without `identity:` nothing
  changes: `hub.secret_env` still applies.
- **New defaults.** `hub.intake` is off; `hub.workdir_roots` is unset, meaning unrestricted, and
  `doctor` reports an INFO line until you set it; `outbox.enabled_classes` stays `[work]`, so memory
  writes need `knowledge` enabled plus a clean-room file. A node whose config names a triage model
  without the `[lm]` extra fails `doctor` with `BROKEN lm.layer`: set `triage.model: none` or install
  the extra.
- **Idempotency keys.** Hub-pulled items now use `hub:<hub id>:<item id>` (the old form had no hub
  component), so a key from 0.1.0 will not match one made by 1.0.0.
- Run `agentic-co doctor` after upgrading and treat any new BROKEN line as real.
