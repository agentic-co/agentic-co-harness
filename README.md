# AgentCo Harness

> **Setting this up on a machine?** Go straight to [`docs/install.md`](docs/install.md).

A standalone runtime for agentic work: a local bead store, a heartbeat cycle
that decomposes, triages, dispatches and verifies beads, human executors as
first-class assignees, and a doctor that tells you what is broken before the
first cycle silently no-ops.

It is the second product of the AgentCo split:

| | **AgentCo Hub** (`agentic-co-hub`, public) | **AgentCo Harness** (`agentic-co-harness`, this repo) |
|---|---|---|
| What it is | The coordination plane: scope claims, snapshot pointers, fenced leases, ASOP storage, gate routing, the human decision router | The execution runtime: beads, cycles, executors, RCA, schedules, doctor |
| Runs alone? | Yes — any harness (Codex, Claude Code, your own) connects directly | Yes — solo operators run it with no server at all |
| Together | The Harness is one Hub participant (reference **L2 worker** — pull, report, attest; publishing off by default) | The Harness applies the Hub's ASOPs and reports outcomes |

The Harness descends from the private v1 monolith (`alex/agentco-v1`) with the
personal pipelines removed and replaced by extension seams. Nothing in this
package knows about a particular company, calendar, mailbox, ticket system or
assistant.

## Status

**Release 1.0.0** is the runtime made correct for a connected node: one runtime, one identity,
one or more hubs, requiring hub 1.1 and `asop-spec>=0.6.1,<1`. What is in it and what is
deliberately not is stated in [`docs/v1-scope.md`](docs/v1-scope.md#build-status-what-100-ships)
and summarised in [`CHANGELOG.md`](CHANGELOG.md). In short, 1.0 ships: config discovery,
the connections registry and per-instance identity, the `hub` connection kind, hub-of-origin keys,
fresh fences, lease renewal, per-rung gate attestations, scope claims, opt-in automatic intake,
`hub.workdir_roots`, the outbox writer with its clean room, memory write and search, digest-pinned
procedure versions in the store, and the Claude Code plugin. **Deferred past 1.0:** A1 (hub items as a
separate journal type), A8's named-check restriction, a Bedrock connection kind, B2 (report and attest
through the outbox) and B3's drainer-per-cycle.

Phases 0–3 of 4 are done: the runtime is extracted, it speaks the ASOP contract,
it runs procedures locally with no server, and it participates in a coordination
plane as a level-three client. The suite is green with a fake LM — no network, no
keys in CI.

| Phase | Outcome |
|---|---|
| **P0 (done)** | v1 core extracted into `agentco_harness`; retro / feeds / sources replaced by registries; RCA escalation target configurable |
| **P1 (done)** | Shared ASOP contract package (`asop-spec`, published on its own and pinned here as `>=0.6.1,<1`) — gate schema, attestation shapes, refusal vocabulary. Both products validate against it |
| **P2 (done)** | ASOP runtime inside the Harness (create, apply, maintain procedures locally) + the executor backend seam; config lost its v1-only blocks |
| **P3 (done)** | Optional Hub client — an L2 worker on the plane (pull, report, attest), publishing off by default. Proven end to end: one plane, one procedure, three participants from three vendors |
| P4 | v1 hub migrates onto the Harness + a LifeOS extension pack that re-registers what P0 removed |
| Done | The ASOP contract lives in its own package, `asop-spec`, and both products pin a version |

### Proven, not asserted

`scripts/e2e/two_harnesses.py` stands up a plane, authors the `feature-dev`
procedure on it, files one run bound to three different participants, and drives
it to completion while checking every claim the contract makes. All five modes are
green ([details](scripts/e2e/README.md)):

| mode | what it adds | checkpoints |
|---|---|---|
| deterministic | the pipeline, no model in the loop | 22/22 |
| `--claude-code mcp --agy mcp` | two other vendors' CLIs as real participants | 22/22 |
| `--live` | this runtime dispatches a real model for its own steps | 22/22 |
| `--gate judged` | a declared verifier answers, and three usurpations are refused | 25/25 |
| all of the above at once | | 25/25 |

## Install

From a release (no clone; macOS, Linux, or WSL2):

```sh
curl -fsSL https://github.com/agentic-co/agentic-co-harness/releases/latest/download/install.sh | sh
agentic-co --version
agentic-co upgrade --dry-run     # later: agentic-co upgrade
```

The installer verifies the wheel against the release's `SHA256SUMS`. Details,
pinning, restarts and WSL2: [`docs/runbooks/install-and-upgrade.md`](docs/runbooks/install-and-upgrade.md).

**To use it on a machine, follow [`docs/install.md`](docs/install.md).** It is
written so a person or a coding agent can follow it step by step: requirements,
install, first node, what `doctor` should print on a fresh node, a first task.

From a clone, for contributors:

```sh
uv venv && uv pip install -e ".[dev]"      # runtime + tests (pulls the DSPy test double)
uv pip install -e "."                       # runtime only — no in-process model needed
uv run pytest -q
```

Console script: `agentic-co` (v1 and the Hub both claim `agentco`).

### Claude Code plugin

The repository is also a Claude Code plugin marketplace (MCP tools, a session-start briefing and
four skills; see [`plugin/README.md`](plugin/README.md)):

```sh
claude plugin marketplace add agentic-co/agentic-co-harness
claude plugin install agentic-co@agentic-co
```

`agentic-co` and `agentco` must be on the `PATH` of the shell that starts Claude Code.

## The shape

```
agentic-co init                 # config.yaml + tasks.jsonl in the current dir
agentic-co tasks create "..."   # every unit of work is a bead
agentic-co cycle                # recurring → triage → dispatch → verify, once
agentic-co daemon               # the same, forever
agentic-co me                   # the human queue: what depends on you
agentic-co doctor               # preflight, classified by consequence (exit 0/1/2)
agentic-co pull / report        # the cross-machine lease protocol (worker side)
agentic-co sop create f.yaml    # a procedure, versioned — an ASOP (see below)
agentic-co sop activate ID 1    # only an active version files runs
agentic-co sop run ID --input k=v --bind role=agent
```

A bead is a JSONL line. The store is append-only and quarantine-preserving: a
corrupt line is reported by `doctor`, never executed, never dropped. Watermarks
and heartbeats move only on genuine completion.

## Extension seams

v1 hard-wired its owner's pipelines into the cycle. The Harness exposes the
same three points as registries in `agentco_harness.orchestrator`:

```python
from agentco_harness.orchestrator import (
    register_cycle_handler,      # task metadata `type` → handler(orch, task, now) -> bool
    register_completion_hook,    # hook(orch, task) after a bead goes DONE; isolated
    register_source_factory,     # factory(config) -> [source]; source.poll() -> events
)
from agentco_harness.backends import (
    register_executor_backend,   # name + egress route + execute(orch, task) -> bool
)
```

A handler owns its task type end to end (claim, complete or fail). An
unregistered type is *not* skipped — it takes the ordinary executor path. Hooks
are isolated: one bad extension prints a warning and the cycle continues. With
no source factories registered, `observe()` is a heartbeat-only no-op.
`tests/test_extension_seams.py` pins this contract.

A backend is what an ASOP role binding names: bind `implementer` to `forge`
and `forge` must be a registered backend. `claude`, `zai`, `forge` and
`planner` are built in; registering another makes it dispatchable, known to
`doctor`, and gated by egress under the route it declared.

`agentco_harness.ext` ships opt-in source factories that name a vendor rather
than a company, so they live in the package instead of a company's own
extension module. `agentco_harness.ext.github_source` polls one or more
GitHub repos (issues, pull requests, releases) via `gh api` or a bare token,
with a per-repo poll interval and a seen-id cursor so an unchanged item is
not re-classified every cycle:

```yaml
extensions:
  - agentco_harness.ext.github_source
extension_settings:
  github_source:
    repo: "owner/name"            # or: repos: ["owner/a", "owner/b"]
    events: ["issues", "pull_requests", "releases"]   # default: all three
    poll_interval: "15m"          # default: every cycle
```

Opting in like this — rather than the retired `sources:` config block — is
what `agentco_harness.extensions`' loader and `register_source_factory` are
for; see that module's docstring for why an unregistered source used to be
silently absent.

## ASOPs

The runtime keeps procedures in `asops.jsonl` beside the queue, versioned,
and speaks the ASOP v3 contract (`asop-spec`, the package the Hub also
imports; the hub's own client package is a separate, pinned dependency used for request signing and outbox line ids). An ASOP is an ordered sequence of
steps for one type of task; `agentic-co sop run` files a parent bead pinned to
the version and one bead per step, each carrying its step's text and gate.
The full definition, verbs and decisions are in the contract's `ASOP.md`.

**Revising and activating are policed** by the contract's revision policy
(`asop.revision`, ASOP.md §6.4) — the same four rules, from the same
implementation, the Hub enforces. A human passes all four. An agent may not
touch a procedure carrying a `money` or `irreversible` step, may not demote a
human step to an agent one (deleting it included), may not undo a change a
person made, and may not `retire` at all. Activation follows §8.1: human, or
agent under that policy, and a version nobody has ever activated is judged
absolutely rather than by diff. Two operator declarations tune it, with the
same names and semantics the Hub reads: `AGENTCO_PROTECTED_TAGS` ADDS to
`money`/`irreversible` and can never remove them, and `AGENTCO_HUMANS` names
the people — where it is declared, `--by`/`--author` decide the kind and the
`--by-kind` flag stops being the caller's own word.

Automated escalations (an RCA loop that exhausts its cycles) land on
`humans.escalate_to` in `config.yaml` (`human:<name>`; default `human:operator`).

**The ASOP router** (`agentco_harness.asop_router`, `asop_router:` in
config, OFF by default) is a second classification step: after a polled
event becomes a plain bead, it asks whether the bead is actually an
instance of one of this node's ACTIVE procedures. A confident MATCH pins a
run to that procedure's current version (the same path `sop run` uses) and
retires the plain bead onto it; a near-miss with no confident match but a
history of similar completed work is tagged CANDIDATE for a human to
consider drafting a procedure for; anything else is PLAIN — unrouted,
exactly as if the router were off. A wrong match is worse than none, so
every failure mode (low confidence, an unbound role, a missing input, an
LM error) degrades to PLAIN or leaves the match unfiled rather than
guessing:

```yaml
asop_router:
  enabled: true
  confidence_threshold: 0.7
  candidate_min_similar: 3
  bindings:
    implementer: forge
    validator: claude
```

**Intake approval** (`intake.require_approval`, OFF by default) is the
"inverse shadow" execution mode: nothing a polled event turns into a bead
runs on its own. A bead is born `PENDING_APPROVAL` on its first append
(never `PENDING`-then-flipped) and `agentco doctor`'s existing
defense-in-depth guard covers it exactly as it already covers a
planner-proposed subtask. The ASOP router respects it too — a MATCH found
while approval is held is decided and recorded (`asop_route.held: true`) but
never filed; `approve task` (or `approve all`) is what actually files the
run, promoting an unrouted bead to `pending` exactly as before and retiring
a routed one onto its new run:

```yaml
intake:
  require_approval: true
```

## Two-machine lane

`scripts/two-machine/agentco-pull-forced-command.sh` is the hub-side SSH
forced command that lets a worker machine `pull` and `report` beads over a
fenced lease and nothing else — every argument is validated, every call
audited, and a denied call is logged with its reason. The worker-side script
was v1's and is company-specific; a generic one arrives with P4.

## Provenance

Carried over from v1 as-is: module docstrings that narrate the incidents each
invariant came from. They mention the original deployments by name because
that is the evidence; nothing executes against them.

Agent-authored commits carry the bead id (`(ac-xxxxxxxx)`) that produced them.

## Licence

[Apache License 2.0](LICENSE). Apache rather than MIT for the explicit patent grant,
which matters when the thing being adopted is infrastructure inside a company — the
same reasoning the Hub and the ASOP contract are licensed under.

Copyright 2026 The AgentCo Authors.
