"""Owed replies: from "someone is waiting on you" to a draft you can send yourself.

The inbox triage already knows what is waiting (its open-loop ledger and the assigned-issue
snapshot). This module turns each into ONE work item for the person, closes it when the source
says it is answered, and, selectively, reads the whole thread and drafts a reply. It never sends,
posts, comments or replies: its outputs are work items on this node (and this node's hub) and,
only where placement is turned on, an unsent draft in the person's own drafts in the chat tool.

The procedure is two ASOPs (`asops/owed-replies/`), worked by the `owed-replies` executor
backend; a step's ROLE says which function here does it, and the drafting step's text is what
the model is told, so revising the ASOP changes what it does.

Off unless configured (`docs/owed-replies.md`):

    extensions: [agentco_harness.ext.owed_replies]
    extension_settings:
      owed_replies:
        human: dana
        inboxes: [/path/inbox-chat.yaml]        # the inbox triage configs to follow
        drafting: {enabled: true}
        placement: {enabled: false}             # put drafts in the destination's drafts

Run files live in `<node dir>/owed/`: `current.json` names the run directory the gate checks.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import click

from . import untrusted
from .beads import Task, TaskStatus
from .feeds.profile import ProfileError, load_profile, write_verb_of
from .filelock import lock_exclusive, unlock
from .inbox.brief import shares_verbatim_span
from .inbox.codehost import REASONS
from .inbox.daily import AssignedTracker
from .inbox.handler import InboxConfig, load_inbox_config
from .inbox.ledger import OpenLoopLedger
from .lifecycle import open_lifecycle
from .owed_sources import (ON_THE_ITEM, ContextUnavailable, DraftNotPlaced, ItemRef, ThreadContext,
                           get_owed_source)

BACKEND = "owed-replies"
TRACK_ASOP = "owed-reply-track"
DRAFT_ASOP = "owed-reply-draft"
CLOSE_ROLE = "recorder"                 # the track step `owed_close_out` does
#: What the track step writes when it closes an item itself.
REPLIED, MOVED_ON = "you replied", "no longer assigned to you, or done"
META = "owed_reply"
ASKS = ("decision", "fact", "status", "commitment")
_LIVE = (TaskStatus.PENDING, TaskStatus.BLOCKED, TaskStatus.IN_PROGRESS)
_FINAL = (TaskStatus.DONE, TaskStatus.SKIPPED, TaskStatus.CANCELLED)
ASSIGNED_CAP = 50   # the Jira snapshot's row limit: a full snapshot cannot prove an issue left
_DIVIDER = "\n\n--- owed reply ---\n"
DRAFT_TITLE = f"{DRAFT_ASOP} "


class OwedError(Exception):
    """A refusal with a reason a person can act on."""


# ------------------------------------------------------------------------ config

@dataclass(frozen=True)
class Drafting:
    enabled: bool = False
    urgent: bool = True
    older_than_hours: float = 24.0
    max_per_run: int = 3
    tier: str = "worker"
    timeout_s: int = 600
    voice: str = ""                     # a file of the person's own writing
    knowledge: tuple[str, ...] = ()     # globs of local notes
    history_days: float = 3.0


@dataclass(frozen=True)
class CloseOut:
    enabled: bool = True
    max_per_run: int = 5
    max_age_days: float = 7.0           # items closed longer ago are left alone


@dataclass(frozen=True)
class Placement:
    enabled: bool = False
    draft_tool: str = ""                       # the one draft-creating tool
    profiles: tuple[tuple[str, str], ...] = () # (inbox config path or source name, profile path)


@dataclass(frozen=True)
class Settings:
    inboxes: tuple[str, ...] = ()
    human: str = ""
    drafting: Drafting = field(default_factory=Drafting)
    close_out: CloseOut = field(default_factory=CloseOut)
    placement: Placement = field(default_factory=Placement)

    @property
    def configured(self) -> bool:
        return bool(self.inboxes)


def settings(config) -> Settings:
    raw = (getattr(config, "extension_settings", None) or {}).get("owed_replies") or {}
    if not isinstance(raw, dict):
        raise OwedError("extension_settings.owed_replies must be a mapping")
    d = raw.get("drafting") or {}
    c = raw.get("close_out") or {}
    if not isinstance(c, dict):
        raise OwedError("owed_replies.close_out is a mapping")
    inboxes = raw.get("inboxes") or []
    if not isinstance(d, dict) or not isinstance(inboxes, list):
        raise OwedError("owed_replies.drafting is a mapping and owed_replies.inboxes a list")
    unknown = sorted(set(d) - set(Drafting.__dataclass_fields__)) + \
        sorted(set(c) - set(CloseOut.__dataclass_fields__)) + \
        sorted(set(raw) - {"inboxes", "human", "drafting", "close_out", "placement"})
    p = raw.get("placement") or {}
    if not isinstance(p, dict) or not isinstance(p.get("profiles") or {}, dict):
        raise OwedError("owed_replies.placement is a mapping and placement.profiles a mapping")
    unknown += sorted(set(p) - set(Placement.__dataclass_fields__))
    if unknown:
        raise OwedError(f"unknown owed_replies key(s): {', '.join(unknown)}")
    try:
        drafting = Drafting(
            enabled=d.get("enabled") is True, urgent=bool(d.get("urgent", True)),
            older_than_hours=float(d.get("older_than_hours", 24)), max_per_run=int(d.get("max_per_run", 3)),
            tier=str(d.get("tier", "worker")), timeout_s=int(d.get("timeout_s", 600)),
            voice=str(d.get("voice") or ""), knowledge=tuple(str(k) for k in d.get("knowledge") or ()),
            history_days=float(d.get("history_days", 3)))
        close = CloseOut(enabled=c.get("enabled", True) is True, max_per_run=int(c.get("max_per_run", 5)),
                         max_age_days=float(c.get("max_age_days", 7)))
    except (TypeError, ValueError) as e:
        raise OwedError(f"owed_replies.drafting or close_out: {e}") from e
    placement = Placement(p.get("enabled") is True, str(p.get("draft_tool") or ""),
                          tuple((str(k), str(v)) for k, v in (p.get("profiles") or {}).items()))
    return Settings(tuple(str(x) for x in inboxes), str(raw.get("human") or ""), drafting,
                    close_out=close, placement=placement)


def node_dir(config) -> Path:
    return Path(config.tasks_path).expanduser().resolve().parent


def run_root(config) -> Path:
    return node_dir(config) / "owed"


def _human(config) -> str:
    return settings(config).human or config.hub.human or os.environ.get("USER") or "me"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _write(path: Path, doc: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)   # may hold message text
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise OwedError(f"{path.name} is missing or unreadable ({type(e).__name__})") from e


def _line(text: str, limit: int) -> str:
    out = " ".join(str(text or "").split())
    return out if len(out) <= limit else out[: limit - 1].rstrip() + "…"


# ------------------------------------------------------------- 1. what is waiting

def _conversation_key(source: str, thread: str) -> str:
    return f"{source}:{thread}"


def collect(config) -> dict:
    """What the inboxes report right now: per conversation, open loops and assigned issues.

    Read from the inbox triage's own local state; nothing is fetched. An inbox that cannot be
    read is listed in `errors` and nothing of its source is closed.
    """
    conversations: dict[str, dict] = {}
    closed: dict[str, str] = {}      # loop key -> ledger status, when no longer open
    assigned_seen: dict[str, dict] = {}
    errors: list[str] = []
    for path in settings(config).inboxes:
        try:
            inbox = load_inbox_config(path)
            source = get_owed_source(inbox.source)
            ledger = OpenLoopLedger(inbox.state_path)
            records = ledger.entries()
            if ledger.path.exists():
                json.loads(ledger.path.read_text(encoding="utf-8"))  # a corrupt ledger reads as empty
        except Exception as e:  # noqa: BLE001 - one bad inbox is reported, not fatal
            errors.append(f"{Path(path).name}: {type(e).__name__}")
            continue

        def conv(thread: str, **ref) -> dict:
            key = _conversation_key(inbox.source, thread)
            return conversations.setdefault(key, {
                "conversation": key, "source": inbox.source, "inbox": str(path), "loops": [],
                "assigned": None, "ref": asdict(ItemRef(source=inbox.source, **ref))})

        for loop_key, v in records.items():
            if v.get("status") != "open":
                closed[loop_key] = v.get("status") or "closed"
                continue
            ref = dict(container=v.get("container", ""), thread_ts=v.get("thread_ts", ""),
                       item_ts=v.get("item_ts", ""), permalink=v.get("permalink", ""),
                       container_kind=v.get("container_kind", ""))
            thread = source.thread_id(ItemRef(source=inbox.source, **ref))
            c = conv(thread, **ref)
            c["loops"].append({"key": loop_key, "first_seen": v.get("first_seen", ""),
                               "who": v.get("author_name") or v.get("author") or "unknown",
                               "summary": v.get("summary", ""), "urgent": bool(v.get("urgent")),
                               "permalink": v.get("permalink", ""), "item_ts": v.get("item_ts", ""),
                               "code": v.get("code")})

        if inbox.assigned_jql:
            snap = AssignedTracker(inbox.state_path).path
            try:
                rows = json.loads(snap.read_text(encoding="utf-8"))
                present = {k: r for k, r in rows.items() if not r.get("gone_at")}
            except (OSError, json.JSONDecodeError, AttributeError):
                continue        # no snapshot yet, or unreadable: proves nothing
            base = inbox.workspace_base_url.rstrip("/")
            for key, row in present.items():
                link = f"{base}/browse/{key}" if base else ""
                c = conv(source.thread_id(ItemRef(source=inbox.source, ticket=key)),
                         ticket=key, permalink=link)
                c["ref"]["ticket"] = key
                if str(row.get("status_category", "")).lower() != "done":
                    c["assigned"] = {"key": key, "title": row.get("summary", ""), "status": row.get("status", ""),
                                     "blocked": bool(row.get("blocked")), "first_seen": row.get("first_seen", ""),
                                     "permalink": link}
            assigned_seen[str(path)] = {"keys": sorted(present), "complete": len(present) < ASSIGNED_CAP}
    live = [c for c in conversations.values() if c["loops"] or c["assigned"]]
    return {"generated_at": _now().isoformat(), "conversations": live, "closed": closed,
            "assigned": assigned_seen, "errors": errors}


# ------------------------------------------------------------ 2. file and close

def meta_of(task: Task) -> dict:
    return dict((task.metadata or {}).get(META) or {})


def items(beads) -> list[Task]:
    return [t for t in beads.list() if meta_of(t).get("conversation")]


def _render(meta: dict) -> str:
    """The item's description, rebuilt from its state so a re-run never stacks sections."""
    status = meta.get("status")
    out: list[str] = []
    if meta.get("source_note"):
        out.append(meta["source_note"])
    if status == "ready":
        lead = _placed_line(meta)
        out.append(f"{lead}DRAFT, not sent. Send it yourself.\nAsk: {meta.get('ask')}\n\n{meta.get('draft')}")
        out.append("Evidence:\n" + "\n".join(f"- {e['claim']} [{e['source']}]" for e in meta.get("evidence") or []))
        unverified = meta.get("unverified") or []
        out.append("Unverified:\n" + ("\n".join(f"- {u}" for u in unverified) or "- nothing listed"))
    elif status == "needs_human":
        out.append(f"NO DRAFT: only you know this.\nAsk: {meta.get('ask')}\nMissing: {meta.get('missing')}")
    elif status == "drafting":
        out.append("A draft is being prepared.")
    elif status in ("context_failed", "context_unsupported", "draft_failed"):
        what = {"context_failed": "CONTEXT NOT FETCHED", "draft_failed": "DRAFT FAILED",
                "context_unsupported": "CONTEXT NOT FETCHED (not implemented for this source)"}[status]
        out.append(f"{what}: {meta.get('reason')}\nNothing was drafted. "
                   f"Retry: agentic-co owed draft <this item's id>")
    elif status == "stale":
        out.append("New messages arrived after the last draft, which was removed.")
    if meta.get("close_out"):
        from . import owed_close_out

        out.append(owed_close_out.render(meta["close_out"]))
    old = meta.get("old_draft")
    if old:
        out.append(f"An older draft may still be in {old['where']}: {old['link']}\n"
                   "It cannot be deleted from here. Check it or discard it before sending.")
    body = meta.get("base_body", "")
    return body + (_DIVIDER + "\n\n".join(out) if out else "")


def _link(meta: dict) -> str:
    return meta.get("link") or (meta.get("ref") or {}).get("permalink") or ""


def _placed_line(meta: dict) -> str:
    """The first line of the draft section: where the draft is and how to get there."""
    placed = meta.get("placed") or {}
    if placed.get("ok") and not placed.get("stale"):
        return f"Draft is in {placed['where']}: {placed['link']}\n"
    link = _link(meta)
    if not link:
        return ""
    why = placed.get("detail") if not placed.get("stale") else ""
    return f"Draft is below. Open: {link}\n" + (f"Not placed there: {why}\n" if why else "")


def _retire_placed(meta: dict) -> None:
    """The draft this item had is out of date; one already in the destination stays there."""
    placed = meta.get("placed")
    if not placed or placed.get("stale"):
        return
    if placed.get("ok"):
        meta["old_draft"] = {"where": placed["where"], "link": placed["link"]}
    meta["placed"] = {**placed, "stale": True}


def save_meta(beads, task: Task, meta: dict) -> None:
    beads.update(task.id, description=_render(meta), metadata={**(task.metadata or {}), META: meta})


def _when(loop: dict) -> float:
    try:
        return float(loop.get("item_ts") or 0)
    except ValueError:
        return 0.0


def _describe_code(c: dict) -> tuple[str, str, str]:
    """(title, body, first_seen) for a pull request, issue or work item on a code host."""
    loops = sorted((x for x in c["loops"] if x.get("code")), key=_when)
    threads = next((x["code"]["threads"] for x in reversed(loops) if x["code"].get("threads")), None)
    still_open = _current(loops, (threads or {}).get("closed") or [])
    latest = (still_open or loops)[-1]
    code = latest["code"]
    title = next((x["code"]["title"] for x in reversed(loops) if x["code"].get("title")), "")
    what = {"pr": "PR", "issue": "Issue", "workitem": "Work item"}[code["kind"]]
    mark = "!" if c["source"] == "ado" and code["kind"] == "pr" else "#"
    name = f"{code['repo']}{mark}{code['number']}"
    who = latest["code"].get("who") or latest["who"]
    lines = [
        f"{what}: {latest['permalink'].split('#')[0].split('?')[0]}",
        f"Repository: {code['repo']}  {what} {mark}{code['number']}: {title or '(no title)'}",
        f"Why: {REASONS.get(code.get('reason'), 'addressed to you')}",
        f"From: {who}",
        f"Asked: {_line(latest['summary'], 280)}",
    ]
    if threads:
        lines.append(f"Review threads: {threads['open']} open, {threads['resolved']} resolved")
    lines += _waiting_lines(still_open)
    first = min(x["first_seen"] for x in c["loops"])
    lines.append(f"Waiting since {first[:16]} UTC. Source: {c['source']}.")
    return _line(f"{name}: {title}" if title else name, 160), "\n".join(lines), first


def _current(loops: list[dict], closed: list[str]) -> list[dict]:
    """Oldest first: what is still open. Comments stay one each unless their thread is resolved;
    a review or a state (review requested, checks failing) is superseded by the next one."""
    out: dict[tuple, dict] = {}
    for x in loops:
        if x["permalink"] in closed:
            continue
        code = x["code"]
        if code.get("type") in ("review_comment", "issue"):
            key: tuple = ("comment", x["key"])
        else:
            key = (code.get("type") or code.get("reason"), code.get("who"))
        out.pop(key, None)
        out[key] = x
    return list(out.values())


def _waiting_lines(loops: list[dict]) -> list[str]:
    if not loops:
        return ["Nothing open in what was last read; answer or close it."]
    lines = ["Waiting on you, newest first:"]
    for x in loops[::-1][:10]:
        who = x["code"].get("who") or x["who"]
        lines.append(f"- {who}: {_line(x['summary'], 280)} {x['permalink']}".rstrip())
    if len(loops) > 10:
        lines.append(f"- and {len(loops) - 10} earlier")
    return lines


def _asked(c: dict) -> dict:
    """What a close-out compares against: the latest ask, and a ticket's status at the time."""
    out: dict = {}
    if c["loops"]:
        latest = max(c["loops"], key=_when)
        out = {"asked": latest["summary"], "asked_ts": latest.get("item_ts", "")}
    if c["assigned"]:
        out.setdefault("asked", c["assigned"]["title"])
        out["source_status"] = c["assigned"]["status"]
    return out


def _describe(c: dict) -> tuple[str, str, str]:
    """(title, body, first_seen) for a new item."""
    if any(x.get("code") for x in c["loops"]):
        return _describe_code(c)
    loops = sorted(c["loops"], key=lambda x: x["first_seen"])
    a = c["assigned"]
    lines = []
    if a:
        title = f"{a['key']}: {a['title'] or 'assigned to you'}"
        lines.append(f"Assigned to you: {a['key']} ({a['status']}) {a['permalink']}".rstrip())
    else:
        title = f"Reply to {loops[0]['who']}: {loops[0]['summary']}"
    for x in loops[:10]:
        lines.append(f"Waiting on you: {x['who']}: {_line(x['summary'], 280)} {x['permalink']}".rstrip())
    first = min([x["first_seen"] for x in loops] + ([a["first_seen"]] if a else []))
    lines.append(f"Waiting since {first[:16]} UTC. Source: {c['source']}.")
    return _line(title, 160), "\n".join(lines), first


def _conversation_link(c: dict) -> str:
    """The ticket itself when there is one, else the first waiting message."""
    if c["assigned"] and c["assigned"]["permalink"]:
        return c["assigned"]["permalink"]
    loops = sorted(c["loops"], key=lambda x: x["first_seen"])
    return next((x["permalink"] for x in loops if x["permalink"]), "")


def _is_urgent(c: dict) -> bool:
    return any(x["urgent"] for x in c["loops"]) or bool(c["assigned"] and c["assigned"]["blocked"])


def plan_filing(config, state: dict) -> dict:
    """What `apply` would do, writing nothing: `file`, `update` and `close` lists."""
    beads = open_lifecycle(config.tasks_path)
    mine = items(beads)
    open_by_conv = {meta_of(t)["conversation"]: t for t in mine if t.status in _LIVE}
    used: dict[str, set] = {}
    for t in mine:
        m = meta_of(t)
        used.setdefault(m["conversation"], set()).update(m.get("loop_keys") or [])
    seen_conv = {c["conversation"]: c for c in state["conversations"]}
    plan: dict = {"file": [], "update": [], "close": []}
    for key, c in seen_conv.items():
        task = open_by_conv.get(key)
        if task is not None:
            m = meta_of(task)
            fresh = [x["key"] for x in c["loops"] if x["key"] not in (m.get("loop_keys") or [])]
            joined = bool(c["assigned"]) and not m.get("assigned_key")
            if fresh or joined or (_is_urgent(c) and not m.get("urgent")):
                plan["update"].append({"bead": task.id, "conversation": key, "new_loops": fresh})
            continue
        fresh_loops = [x for x in c["loops"] if x["key"] not in used.get(key, set())]
        if fresh_loops:
            anchor = min(x["first_seen"] for x in fresh_loops) + min(x["key"] for x in fresh_loops)
        elif c["assigned"] and not c["loops"]:
            anchor = c["assigned"]["first_seen"]
        else:
            continue            # already closed by hand; the same messages do not come back
        digest = hashlib.sha256(f"{key}|{anchor}".encode()).hexdigest()[:24]
        natural = f"owed:{digest}"
        if beads.find_by_natural_key(natural) is None:
            plan["file"].append({"conversation": key, "natural_key": natural,
                                 "loops": [x["key"] for x in fresh_loops]})
    for key, task in open_by_conv.items():
        m = meta_of(task)
        c = seen_conv.get(key)
        if c is not None:
            continue            # something is still open in it
        statuses = [state["closed"].get(k) for k in m.get("loop_keys") or []]
        ticket = m.get("assigned_key")
        if ticket:
            snap = state["assigned"].get(m.get("inbox"))
            if snap and snap["complete"] and ticket not in snap["keys"]:
                plan["close"].append({"bead": task.id, "why": MOVED_ON})
        elif "closed" in statuses:
            plan["close"].append({"bead": task.id, "why": REPLIED})
        elif statuses and all(s in ("expired", "dismissed") for s in statuses) and not m.get("source_note"):
            plan["update"].append({"bead": task.id, "conversation": key, "new_loops": [], "dropped": True})
    return plan


def apply(config, state: dict) -> dict:
    """File new conversations, refresh changed ones, close answered ones. Idempotent."""
    from .ritual import sync_hub
    from . import owed_close_out

    beads = open_lifecycle(config.tasks_path)
    plan = plan_filing(config, state)
    by_conv = {c["conversation"]: c for c in state["conversations"]}
    name = _human(config)
    filed, updated, closed = [], [], []
    for entry in plan["file"]:
        c = by_conv[entry["conversation"]]
        title, body, first = _describe(c)
        meta = {"conversation": c["conversation"], "source": c["source"], "inbox": c["inbox"], "ref": c["ref"],
                "loop_keys": entry["loops"], "assigned_key": (c["assigned"] or {}).get("key"),
                "first_seen": first, "urgent": _is_urgent(c), "base_body": body, "status": None,
                "link": _conversation_link(c), **_asked(c)}
        task = beads.create(title=title, description=body, assigned_to=f"human:{name}", source="owed-reply",
                            metadata={"work_kind": "task", "data_class": "CONFIDENTIAL", META: meta},
                            natural_key=entry["natural_key"])
        filed.append(task.id)
    for entry in plan["update"]:
        task = beads.get(entry["bead"])
        m = meta_of(task)
        if entry.get("dropped"):
            m["source_note"] = ("The inbox stopped tracking this thread without seeing a reply from you. "
                                "Close it yourself if it needs nothing.")
        else:
            c = by_conv[entry["conversation"]]
            m["loop_keys"] = sorted(set(m.get("loop_keys") or []) | set(entry["new_loops"]))
            m["assigned_key"] = m.get("assigned_key") or (c["assigned"] or {}).get("key")
            m["urgent"] = bool(m.get("urgent")) or _is_urgent(c)
            m["ref"] = c["ref"]
            m["link"] = m.get("link") or _conversation_link(c)
            if c["loops"]:
                m.update({k: v for k, v in _asked(c).items() if k != "source_status"})
            if entry["new_loops"]:
                if m.get("status") != "drafting":     # an answer about an older message
                    m.pop("instruction", None)
                    m.pop("previous_draft", None)
                _retire_placed(m)
                m.pop("source_note", None)
            m["base_body"] = _describe(c)[1]
            if entry["new_loops"] and m.get("status") in ("ready", "needs_human"):
                for k in ("draft", "evidence", "unverified", "missing", "ask"):
                    m.pop(k, None)
                m["status"] = "stale"
        save_meta(beads, task, m)
        updated.append(task.id)
    for entry in plan["close"]:
        task = beads.get(entry["bead"])
        cancel_runs(beads, task.id, "the reply is no longer owed")
        beads.report_result(task.id, task.lease_attempt, TaskStatus.DONE, result=entry["why"])
        closed.append(task.id)
    # With a close-out step next, it syncs: a resolve then carries what happened.
    error = sync_hub(config) if (filed or updated or closed) and not owed_close_out.active(config) else None
    return {"filed": filed, "updated": updated, "closed": closed, "sync_error": error,
            "source_errors": state["errors"]}


# --------------------------------------------------------------- 3. what to draft

def _draft_runs(beads, item_id: Optional[str] = None) -> list[Task]:
    """Parent beads of draft runs that are not finished."""
    out = []
    for t in beads.list():
        if t.parent_id is not None or t.status in _FINAL or not t.title.startswith(DRAFT_TITLE):
            continue
        if item_id is None or ((t.metadata or {}).get("run") or {}).get("inputs", {}).get("item") == item_id:
            out.append(t)
    return out


def cancel_runs(beads, item_id: str, reason: str) -> None:
    for parent in _draft_runs(beads, item_id):
        _cancel_tree(beads, parent.id, reason)


def _cancel_tree(beads, parent_id: str, reason: str) -> None:
    steps = [t for t in beads.list() if t.parent_id == parent_id]
    for t in [*steps, beads.get(parent_id)]:
        if t is not None and t.status not in (*_FINAL, TaskStatus.FAILED):
            beads.cancel(t.id, by="owed-cleanup", reason=reason)


def due_for_draft(config, now: Optional[datetime] = None) -> list[str]:
    """Items to draft now: enabled, not already handled, and urgent or old enough."""
    d = settings(config).drafting
    if not d.enabled:
        return []
    now = now or _now()
    beads = open_lifecycle(config.tasks_path)
    busy = {((p.metadata or {}).get("run") or {}).get("inputs", {}).get("item") for p in _draft_runs(beads)}
    due = []
    for t in items(beads):
        m = meta_of(t)
        if t.status not in _LIVE or t.id in busy or m.get("status") not in (None, "stale") \
                or (t.metadata or {}).get("snoozed_until"):
            continue
        try:
            age = now - datetime.fromisoformat(m["first_seen"])
        except (KeyError, ValueError, TypeError):
            age = timedelta(0)
        urgent = bool(m.get("urgent")) and d.urgent
        if urgent or age >= timedelta(hours=d.older_than_hours):
            due.append((not urgent, -age.total_seconds(), t.id))
    return [i for *_, i in sorted(due)][: max(0, d.max_per_run)]


def file_run(config, asop_id: str, inputs: dict, title: str) -> Task:
    """File a run of one of the two ASOPs, every role bound to this backend."""
    from asop.errors import Refusal

    from .asop_store import AsopStore
    from .backends import resolve

    if resolve(BACKEND) is None:
        raise OwedError("add `agentco_harness.ext.owed_replies` to this node's `extensions:` first")
    store = AsopStore(config.asops_path)
    record = store.get(asop_id)
    if record is None:
        raise OwedError(f"no active ASOP {asop_id!r}: `agentic-co sop create asops/owed-replies/{asop_id}.yaml "
                        f"--author you --id {asop_id}`, then `agentic-co sop activate {asop_id} 1`")
    bindings = {role: _human(config) if spec["kind"] == "human" else BACKEND
                for role, spec in record.roles.items()}
    try:
        return store.run(asop_id, inputs=inputs, bindings=bindings, beads=open_lifecycle(config.tasks_path),
                         title=title)
    except Refusal as e:
        raise OwedError(f"{e.code}: {e.message}") from e


def request_draft(config, item_id: str, instruction: Optional[list[str]] = None) -> Task:
    """The draft run for one item: the open one if there is one, else a new one.

    With `instruction` (the person's own answers on the item, oldest first) it is always a
    new run, written as they ask, and it replaces any run still open."""
    beads = open_lifecycle(config.tasks_path)
    task = beads.get(item_id)
    if task is None or not meta_of(task).get("conversation"):
        raise OwedError(f"{item_id} is not an owed-reply item")
    if task.status not in _LIVE:
        raise OwedError(f"{item_id} is {task.status.value}; nothing is owed on it")
    running = _draft_runs(beads, item_id)
    if running and instruction is None:
        return running[0]
    n = sum(1 for t in beads.list() if t.parent_id is None and t.title.startswith(f"{DRAFT_TITLE}{item_id} "))
    parent = file_run(config, DRAFT_ASOP, {"item": item_id}, f"{DRAFT_TITLE}{item_id} #{n + 1}")
    if running:
        with _locked(run_root(config)):      # no step of the old run is half way through
            for old in running:
                _cancel_tree(beads, old.id, "the person answered; drafting again from the answer")
    task = beads.get(item_id)
    meta = meta_of(task)
    if instruction is not None:
        meta["instruction"] = list(instruction)
        if meta.get("draft"):
            meta["previous_draft"] = meta["draft"]
    for k in ("draft", "evidence", "unverified", "missing", "ask", "reason"):
        meta.pop(k, None)
    _retire_placed(meta)
    save_meta(beads, task, {**meta, "status": "drafting"})
    return parent


# --------------------------------------------------------------- context and model

def open_feed(inbox: InboxConfig):
    """`open_feed(schema)` for one inbox: the same profile and runner the hourly triage uses."""
    from .feeds import PreflightFailure, load_profile, preflight, run_feed

    def opener(schema: Optional[dict]) -> Callable[[str], Any]:
        profile = load_profile(inbox.feed_profile)
        pf = preflight(profile)
        if isinstance(pf, PreflightFailure):
            raise ContextUnavailable("the feed preflight failed (check the inbox brief)")
        if schema is not None:
            profile = dataclasses.replace(profile, output_schema=schema)
        return lambda prompt: run_feed(profile, prompt, do_preflight=False, what="thread context read")

    return opener


def run_model(config, bead: Task, prompt: str, tier: str, timeout: int) -> str:
    """One tool-less model call through the executor, checked, attributed and costed."""
    from .cost import record_run
    from .egress import check_egress
    from .executor import extract_result_text, run_claude_text_only
    from .usage import attributed

    meta = {"data_class": "CONFIDENTIAL"}
    check_egress("claude", meta, routes_path=config.egress.routes_path, store_dir=config.store_dir,
                 supervised=False)
    model = config.tiers.model_for(tier)
    with attributed(bead_id=bead.id, lane=BACKEND, tasks_path=str(config.tasks_path),
                    data_class="CONFIDENTIAL", requested_model=model):
        res = run_claude_text_only(prompt, timeout=timeout, model=model, cwd=str(run_root(config)))
    record_run(config.tasks_path, task_id=bead.id, agent="claude", exec_result=res,
               data_class="CONFIDENTIAL", task_type=DRAFT_ASOP, requested_model=model)
    if not res.success:
        raise OwedError(f"model run failed: {_line(res.error, 160)}")
    return extract_result_text(res.output)


def _knowledge(config, meta: dict) -> list[dict]:
    """What this node already knows: configured notes, and its own beads naming the ticket."""
    import glob

    out = []
    for pattern in settings(config).drafting.knowledge:
        pattern = os.path.expanduser(pattern)
        full = pattern if os.path.isabs(pattern) else str(node_dir(config) / pattern)
        for path in sorted(glob.glob(full), key=os.path.getmtime, reverse=True)[:5]:
            try:
                out.append({"source": os.path.basename(path), "text": Path(path).read_text(errors="replace")[:4000]})
            except OSError:
                out.append({"source": os.path.basename(path), "text": "", "unreadable": True})
    ticket = (meta.get("ref") or {}).get("ticket") or meta.get("conversation", "").split(":", 1)[-1]
    if re.fullmatch(r"[A-Z][A-Z0-9_]*-\d+", ticket):
        word = re.compile(rf"(?<![\w-]){re.escape(ticket)}(?![\w-])")
        for t in open_lifecycle(config.tasks_path).list():
            if not meta_of(t) and word.search(t.title):
                out.append({"source": f"bead {t.id}", "text": f"[{t.status.value}] {t.title}"})
    return out[:20]


def gather_context(config, item_id: str) -> dict:
    """The full context for one item, or `ContextUnavailable` / `NotImplementedError`."""
    beads = open_lifecycle(config.tasks_path)
    task = beads.get(item_id)
    if task is None or not meta_of(task):
        raise OwedError(f"{item_id} is not an owed-reply item")
    meta = meta_of(task)
    source = get_owed_source(meta["source"])
    if hasattr(source, "history_days"):
        source.history_days = settings(config).drafting.history_days
    try:
        inbox = load_inbox_config(meta["inbox"])
        ctx: ThreadContext = source.fetch_context(ItemRef(**meta["ref"]), inbox, open_feed(inbox))
    except (NotImplementedError, ContextUnavailable):
        raise
    except Exception as e:  # noqa: BLE001 - a reason code only; the text is never repeated
        raise ContextUnavailable(f"{type(e).__name__} while reading the thread") from e
    out = {"item": item_id, "title": task.title, "waiting": meta["base_body"], "thread": ctx.to_dict(),
           "knowledge": _knowledge(config, meta)}
    if meta.get("instruction"):
        out["instruction"] = meta["instruction"]
        if meta.get("previous_draft"):
            out["previous_draft"] = meta["previous_draft"]
    return out


def build_prompt(config, step: dict, context: dict) -> str:
    voice = ""
    path = settings(config).drafting.voice
    if path:
        try:
            voice = Path(os.path.expanduser(path)).read_text(errors="replace")[:4000]
        except OSError:
            voice = ""
    mistakes = untrusted.lessons_block(step.get("common_mistakes")) or "Common mistakes:\n(none recorded)"
    # The person's own words are the one part of the material that is an instruction, so they stay
    # outside the fence.
    material = {k: v for k, v in context.items() if k != "instruction"}
    asked = "".join(f"- {_line(a, 2000)}\n" for a in context.get("instruction") or [])
    return (
        "You prepare a reply for a person to read, edit and send themselves. You have no tools and "
        "you send nothing.\n\n"
        f"## Procedure step: {step.get('name')}\n{step.get('purpose', '')}\n\n"
        f"Done when: {step.get('definition_of_done', '')}\n\n{mistakes}\n\n"
        "## Output\nReturn ONLY one JSON object:\n"
        '{"ask": "decision|fact|status|commitment", "needs_human": true|false, "missing": "string", '
        '"draft": "string", "evidence": [{"claim": "string", "source": "string"}], "unverified": ["string"]}\n'
        "When needs_human is true, `missing` states exactly what only the person knows and `draft` is empty. "
        "Otherwise `draft` is the reply in the person's voice, `evidence` says what each claim rests on "
        "(a message number, a note or a bead, in your own words) and `unverified` lists every claim the "
        "material does not prove.\n\n"
        + (f"## How the person writes (style only, not facts)\n{voice}\n\n" if voice else "")
        + (("## What the person told you to write\n"
            "Their own answers about this item, oldest first; where two disagree the later one wins. Write "
            "the reply they ask for. A yes, a date or a commitment they give here is theirs to give, and its "
            "source is \"the person's instruction\". Where they ask you to send, post or schedule something, "
            "write the text only: you send nothing. `previous_draft` in the material is what you wrote "
            f"before and they have read.\n{asked}\n") if asked else "")
        + "## Material\nMessages with mine=true are the person's own.\n"
        + untrusted.fence(material, source="the conversation and the node's notes", indent=1)
    )


def parse_draft(text: str) -> dict:
    """The model's answer, validated. Raises rather than attaching something half-formed."""
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        doc = json.loads(m.group(0)) if m else None
    except json.JSONDecodeError:
        doc = None
    if not isinstance(doc, dict):
        raise OwedError("the model did not return a JSON object")
    problems = check_draft(doc)
    if problems:
        raise OwedError("; ".join(problems))
    if doc.get("needs_human") is True:
        doc["draft"], doc["evidence"] = "", []
    return doc


def check_draft(doc: dict) -> list[str]:
    problems = []
    if doc.get("ask") not in ASKS:
        problems.append(f"ask must be one of {', '.join(ASKS)}")
    if not isinstance(doc.get("needs_human"), bool):
        problems.append("needs_human must be true or false")
    elif doc["needs_human"]:
        if not str(doc.get("missing") or "").strip():
            problems.append("needs_human without saying what is missing")
    else:
        if not str(doc.get("draft") or "").strip():
            problems.append("no draft")
        ev = doc.get("evidence")
        if not isinstance(ev, list) or not ev or not all(
                isinstance(e, dict) and e.get("claim") and e.get("source") for e in ev):
            problems.append("a draft needs evidence, each with a claim and a source")
        if not isinstance(doc.get("unverified"), list):
            problems.append("unverified must be a list, empty only when everything is proven")
    return problems


def attach(config, item_id: str, doc: dict, context: dict) -> str:
    """Put the draft (or what is missing) on the item. The item stays open."""
    beads = open_lifecycle(config.tasks_path)
    task = beads.get(item_id)
    if task is None or task.status not in _LIVE:
        return "item_closed"
    meta = meta_of(task)
    # The model was shown the scrubbed text, so a quote of it has to be caught too.
    texts = [t for m in context["thread"]["messages"] for t in {m["text"], untrusted.scrub(m["text"])}]

    def paraphrased(text: str) -> str:   # evidence is a pointer, not a copy of somebody's message
        out = _line(text, 280)
        return "(quote withheld, see the source)" if any(shares_verbatim_span(out, t) for t in texts) else out

    if doc["needs_human"]:
        meta.update(status="needs_human", ask=doc["ask"], missing=_line(doc["missing"], 500))
    else:
        unverified = [_line(u, 280) for u in doc["unverified"] if str(u).strip()]
        if context["thread"].get("truncated"):
            unverified.append("the thread was too long to read whole")
        meta.update(status="ready", ask=doc["ask"], draft=str(doc["draft"]).strip()[:4000],
                    evidence=[{"claim": paraphrased(e["claim"]), "source": _line(e["source"], 120)}
                              for e in doc["evidence"][:12]],
                    unverified=unverified[:12])
    meta.pop("reason", None)
    meta["link"] = _link(meta)
    meta["drafted_at"] = _now().isoformat()
    save_meta(beads, task, meta)
    return meta["status"]


# ------------------------------------------------------------ place the draft

def _placement_profile(cfg: Settings, meta: dict) -> str:
    """The profile for this item's inbox (by config path), else for its source."""
    profiles = dict(cfg.placement.profiles)

    def real(p: str) -> str:
        return os.path.realpath(os.path.expanduser(p))

    for key, path in profiles.items():
        if real(key) == real(meta.get("inbox") or ""):
            return os.path.expanduser(path)
    return os.path.expanduser(profiles.get(meta.get("source", ""), ""))


#: `send_draft`, `draft_publish`: the verb acts on the draft. `send_message_draft` does not match.
_SENDS_A_DRAFT = re.compile(r"(?:send|post|publish|schedule|submit)[_-]?drafts?|"
                            r"drafts?[_-]?(?:send|post|publish|schedule|submit)")


def check_placement_profile(path: str, draft_tool: str) -> None:
    """Refuse any profile that could do more to the destination than create a draft."""
    name = draft_tool.split("__")[-1].lower()
    if "draft" not in name:
        raise OwedError("placement.draft_tool must name a tool with 'draft' in its name")
    if _SENDS_A_DRAFT.search(name):
        raise OwedError("placement.draft_tool names a tool that sends a draft, not one that saves it")
    try:
        profile = load_profile(path)
    except ProfileError as e:
        raise OwedError(f"placement profile refused: {e}") from e
    if draft_tool not in profile.allowed_tools:
        raise OwedError("the placement profile does not allow placement.draft_tool")
    extra = [t for t in profile.allowed_tools if t != draft_tool and write_verb_of(t)]
    if extra:
        raise OwedError(f"the placement profile allows another write tool: {', '.join(extra)}")


def place(config, item_id: str) -> tuple[str, str]:
    """Put the item's draft in the destination's drafts, at most once per text.

    Returns (status, why). Every outcome short of a placed draft leaves the draft on the item.
    """
    cfg = settings(config)
    if not cfg.placement.enabled:
        return "off", "placement is not enabled on this node"
    beads = open_lifecycle(config.tasks_path)
    task = beads.get(item_id)
    if task is None or task.status not in _LIVE:
        return "item_closed", "the item is closed"
    meta = meta_of(task)
    draft = meta.get("draft")
    if meta.get("status") != "ready" or not draft:
        return "no_draft", "there is no draft to place"
    source = get_owed_source(meta["source"])
    inbox = load_inbox_config(meta["inbox"])
    ref = ItemRef(**meta["ref"])
    meta["link"] = _link(meta) or source.item_link(ref, inbox)

    def record(entry: dict, status: str) -> tuple[str, str]:
        meta["placed"] = entry
        save_meta(beads, task, meta)
        return status, entry["detail"] or entry["where"]

    def entry(ok: bool, detail: str = "", where: str = ON_THE_ITEM, link: str = "") -> dict:
        return {"where": where, "link": link or meta["link"], "at": _now().isoformat(), "ok": ok,
                "detail": detail}

    if not source.supports_drafts:
        return record(entry(False, "this source has no private drafts"), "unsupported")
    digest = hashlib.sha256(draft.encode()).hexdigest()
    history = dict(meta.get("placed_drafts") or {})
    if digest in history:
        before = history[digest]
        if before["ok"]:
            meta.pop("old_draft", None)      # the one in the destination is this text
            record(before, "already_placed")
            return "already_placed", "this text was placed before"
        return record(before, "not_placed")
    path = _placement_profile(cfg, meta)
    try:
        if not path:
            raise OwedError("no placement profile for this source")
        check_placement_profile(path, cfg.placement.draft_tool)
    except OwedError as e:
        return record(entry(False, str(e)), "not_placed")

    # Recorded before the call: if this process dies now, the same text is not placed twice.
    history[digest] = entry(False, "an earlier attempt did not report back; check your drafts")
    meta["placed_drafts"] = history
    save_meta(beads, task, meta)
    unknown, done, reason = False, None, ""
    try:
        opener = open_feed(dataclasses.replace(inbox, feed_profile=path))
        done = source.place_draft(ref, draft, inbox, opener)
        if done is None:
            reason = "the source placed nothing"
    except DraftNotPlaced as e:
        unknown, reason = e.unknown, str(e)
    except (ContextUnavailable, NotImplementedError) as e:
        reason = str(e)
    except Exception as e:  # noqa: BLE001 - a reason code only
        unknown, reason = True, f"{type(e).__name__} while placing"

    task = beads.get(item_id)          # the call takes a while; the item may have moved on
    meta = meta_of(task)
    meta["link"] = _link(meta) or source.item_link(ref, inbox)
    history = dict(meta.get("placed_drafts") or {})
    if done is not None:
        result = entry(True, "", done.where, done.link)
        history[digest] = result     # an older, different draft is still noted on the item
    else:
        if unknown:
            reason += " (a draft may exist there; the same text is not tried again)"
            history[digest] = entry(False, reason)
        else:
            history.pop(digest, None)
        result = entry(False, reason)
    meta["placed_drafts"] = history
    meta["placed"] = result
    if task.status not in _LIVE or meta.get("draft") != draft:
        _retire_placed(meta)
    if task.status in _LIVE:
        save_meta(beads, task, meta)
    return ("placed", done.where) if done is not None else ("not_placed", reason)


def would_place(config, item_ids: list[str]) -> tuple[int, str]:
    """For a dry run: how many of these drafts would go to a destination, and why none if none."""
    from .asop_store import AsopStore

    cfg = settings(config)
    if not cfg.placement.enabled:
        return 0, "placement is off"
    record = AsopStore(config.asops_path).get(DRAFT_ASOP)
    if record is None or not any(s.role == "placer" for s in record.steps):
        return 0, f"the active {DRAFT_ASOP} has no place step"
    beads = open_lifecycle(config.tasks_path)
    count, why = 0, ""
    for item_id in item_ids:
        meta = meta_of(beads.get(item_id))
        if not get_owed_source(meta["source"]).supports_drafts:
            continue
        try:
            path = _placement_profile(cfg, meta)
            if not path:
                raise OwedError("no placement profile for this source")
            check_placement_profile(path, cfg.placement.draft_tool)
            count += 1
        except OwedError as e:
            why = str(e)
    return count, why


# ---------------------------------------------------------------- steps and gates

def _step_collect(config, bead, run_dir, item) -> str:
    state = collect(config)
    _write(run_dir / "loops.json", state)
    return f"{len(state['conversations'])} conversation(s) waiting, {len(state['errors'])} source error(s)"


def _step_file(config, bead, run_dir, item) -> str:
    out = apply(config, _read(run_dir / "loops.json"))
    _write(run_dir / "filed.json", out)
    return ", ".join(f"{k} {len(out[k])}" for k in ("filed", "updated", "closed"))


def _step_select(config, bead, run_dir, item) -> str:
    picked, failed = [], []
    for item_id in due_for_draft(config):
        try:
            picked.append({"item": item_id, "run": request_draft(config, item_id).id})
        except OwedError as e:
            failed.append({"item": item_id, "reason": str(e)})
    _write(run_dir / "selected.json", {"selected": picked, "failed": failed})
    if failed:
        raise OwedError(f"{len(failed)} draft run(s) not filed: {failed[0]['reason']}")
    return f"{len(picked)} draft run(s) filed"


def _step_context(config, bead, run_dir, item) -> str:
    context = gather_context(config, item)
    _write(run_dir / "context.json", context)
    return f"{len(context['thread']['messages'])} message(s), {len(context['knowledge'])} local note(s)"


def _step_draft(config, bead, run_dir, item) -> str:
    d = settings(config).drafting
    context = _read(run_dir / "context.json")
    prompt = build_prompt(config, (bead.metadata or {}).get("step") or {}, context)
    doc = parse_draft(run_model(config, bead, prompt, d.tier, d.timeout_s))
    _write(run_dir / "draft.json", doc)
    return "needs the person" if doc["needs_human"] else "drafted"


def _step_attach(config, bead, run_dir, item) -> str:
    status = attach(config, item, _read(run_dir / "draft.json"), _read(run_dir / "context.json"))
    _write(run_dir / "attached.json", {"item": item, "status": status})
    return status


def _step_close_out(config, bead, run_dir, item) -> str:
    from . import owed_close_out

    return owed_close_out.step(config, bead, run_dir, item)


def _step_place(config, bead, run_dir, item) -> str:
    try:
        status, why = place(config, item)
    except Exception as e:  # noqa: BLE001 - placing never fails a drafting run
        status, why = "not_placed", f"{type(e).__name__} while placing"
    _write(run_dir / "placed.json", {"item": item, "status": status, "why": why})
    return f"{status}: {why}"


#: (ASOP, step role) -> (what does it, what its gate checks)
STEPS = {
    (TRACK_ASOP, "collector"): (_step_collect, "loops"),
    (TRACK_ASOP, "filer"): (_step_file, "filed"),
    (TRACK_ASOP, CLOSE_ROLE): (_step_close_out, "closed_out"),
    (TRACK_ASOP, "selector"): (_step_select, "selected"),
    (DRAFT_ASOP, "collector"): (_step_context, "context"),
    (DRAFT_ASOP, "drafter"): (_step_draft, "draft"),
    (DRAFT_ASOP, "publisher"): (_step_attach, "attached"),
    (DRAFT_ASOP, "placer"): (_step_place, "placed"),
}
CHECKS = ("loops", "filed", "closed_out", "selected", "context", "draft", "attached", "placed")
PLACE_OUTCOMES = ("placed", "already_placed", "not_placed", "off", "unsupported", "no_draft", "item_closed")


def check(what: str, root: Path) -> list[str]:
    """The gate for a step, over the files of the run being completed. Needs no config."""
    try:
        run_dir = root / _read(root / "current.json")["dir"]
        doc = _read(run_dir / f"{what}.json")
        if what == "loops":
            return [] if isinstance(doc.get("conversations"), list) and isinstance(doc.get("errors"), list) \
                else ["loops.json has no conversations/errors"]
        if what == "filed":
            out = [] if all(isinstance(doc.get(k), list) for k in ("filed", "updated", "closed")) \
                else ["filed.json is incomplete"]
            return out      # an unread inbox is reported by `owed run`; it must not block the others
        if what == "closed_out":
            return [] if all(isinstance(doc.get(k), list) for k in ("recorded", "unread", "retry", "failed")) \
                else ["closed_out.json is incomplete"]
        if what == "selected":
            return [f"{f['item']}: {f['reason']}" for f in doc.get("failed") or []]
        if what == "context":
            return [] if (doc.get("thread") or {}).get("messages") else ["the context has no messages"]
        if what == "draft":
            return check_draft(doc)
        if what == "placed":
            return [] if doc.get("status") in PLACE_OUTCOMES and doc.get("why") else ["no placement outcome"]
        return [] if doc.get("status") in ("ready", "needs_human", "item_closed") else ["nothing was attached"]
    except (OwedError, KeyError, AttributeError, TypeError) as e:
        return [str(e)]


@contextmanager
def _locked(root: Path):
    """One step at a time per node, so the gate checks the files of the step that wrote them."""
    root.mkdir(parents=True, exist_ok=True)
    with open(root / ".lock", "w") as fh:
        lock_exclusive(fh)
        try:
            yield
        finally:
            unlock(fh)


def _fail_item(config, item: str, status: str, reason: str) -> None:
    beads = open_lifecycle(config.tasks_path)
    task = beads.get(item)
    if task is not None and task.status in _LIVE and meta_of(task):
        save_meta(beads, task, {**meta_of(task), "status": status, "reason": _line(reason, 300)})


def work_step(config, bead_id: str) -> bool:
    """Do one step bead of either ASOP: claim, act, report. The gate decides if it is done."""
    beads = open_lifecycle(config.tasks_path)
    root = run_root(config)
    with _locked(root):
        bead = beads.get(bead_id)
        meta = (bead.metadata or {}) if bead else {}
        asop_id = (meta.get("sop_ref") or {}).get("asop_id")
        role = (meta.get("step") or {}).get("role")
        if bead is None or bead.parent_id is None or bead.status in _FINAL:
            return False
        claimed = beads.claim(bead.id, BACKEND)
        if claimed is None:
            return False
        parent = beads.get(bead.parent_id)
        item = (((parent.metadata or {}).get("run") or {}).get("inputs") or {}).get("item")
        sub = f"items/{item}" if asop_id == DRAFT_ASOP else "track"
        if item is not None and not re.fullmatch(r"ac-[0-9a-f]{4,32}", str(item)):
            item, sub = None, "track"
        run_dir = root / sub
        run_dir.mkdir(parents=True, exist_ok=True)
        fn, failure = None, None
        status = "context_failed" if role == "collector" else "draft_failed"
        try:
            if (asop_id, role) not in STEPS:
                raise OwedError(f"no action for role {role!r} of {asop_id!r}")
            fn, _what = STEPS[(asop_id, role)]
            _write(root / "current.json", {"dir": sub, "bead": bead.id})
            result = fn(config, bead, run_dir, item)
            done = beads.report_result(bead.id, claimed.lease_attempt, TaskStatus.DONE, result=result)
            if done is None or done.status is not TaskStatus.DONE:
                failure = f"the step's gate did not pass ({done.status.value if done else 'gone'})"
        except NotImplementedError as e:
            failure, status = str(e), "context_unsupported"
        except Exception as e:  # noqa: BLE001 - visible on the bead and the item, never silent
            failure = str(e) if isinstance(e, (OwedError, ContextUnavailable)) else type(e).__name__
        if failure is not None:
            current = beads.get(bead.id)
            if current.status is TaskStatus.IN_PROGRESS:
                beads.report_result(bead.id, claimed.lease_attempt, TaskStatus.FAILED, result=_line(failure, 300))
            elif current.status is not TaskStatus.DONE:
                beads.cancel(bead.id, by="owed-cleanup", reason=_line(failure, 300))
            _cancel_tree(beads, bead.parent_id, "an earlier step failed")
            if asop_id == DRAFT_ASOP and item and role != "placer":   # the draft stays
                _fail_item(config, item, status, failure)
        if asop_id == DRAFT_ASOP and (failure is not None or role == "publisher"):
            for name in ("context.json", "draft.json"):      # message text is not kept
                (run_dir / name).unlink(missing_ok=True)
        return failure is None


def work_run(config, parent_id: str) -> bool:
    """Work a run's steps in order, now. False only when a step failed; a step for a person waits."""
    beads = open_lifecycle(config.tasks_path)
    while True:
        step = next((t for t in beads.ready() if t.parent_id == parent_id and t.assigned_agent == BACKEND), None)
        if step is None:
            return True
        if not work_step(config, step.id):
            return False


def execute(orch, task: Task) -> bool:
    """The `owed-replies` backend: the node's cycle picks up any step not yet worked."""
    if task.parent_id is None:
        return False
    return work_step(orch.config, task.id)


# ------------------------------------------------------------------------- CLI

def _config(ctx):
    from .config import Config
    return Config.load(ctx.obj["config_path"])


def _configured(ctx):
    config = _config(ctx)
    try:
        cfg = settings(config)
    except OwedError as e:
        raise click.ClickException(str(e))
    if not cfg.configured:
        click.echo("owed replies is off on this node (no extension_settings.owed_replies.inboxes)")
        return None
    return config


@click.group("owed")
def owed_group():
    """Replies you owe: one work item each, closed when you answer, with a draft when it matters.

    Nothing here sends, posts or comments anything. With placement on, a draft is also saved,
    unsent, in your own drafts where the tool has them.
    """


@owed_group.command("run")
@click.option("--dry-run", is_flag=True, help="Show what would be filed, closed and drafted; write nothing.")
@click.pass_context
def owed_run(ctx, dry_run):
    """File and close items from the inboxes, then draft the due ones. Meant for the scheduler."""
    from . import owed_close_out
    config = _configured(ctx)
    if config is None:
        return
    beads = open_lifecycle(config.tasks_path)
    state = collect(config)
    for e in state["errors"]:
        click.echo(f"source not read: {e}", err=True)
    plan = plan_filing(config, state)
    if dry_run:
        for k in ("file", "update", "close"):
            for row in plan[k]:
                click.echo(f"would {k}: {row.get('conversation') or row.get('bead')}")
        for item_id in owed_close_out.due(config):
            click.echo(f"would close out: {item_id}")
        due = due_for_draft(config)
        count, why = would_place(config, due)
        click.echo(f"would draft: {len(due)} of the items already filed; nothing written")
        click.echo(f"would place: up to {count} draft(s) in the destination" + (f" ({why})" if why else ""))
        return
    unfinished = [t for t in beads.list() if t.parent_id is None and t.title.startswith(f"{TRACK_ASOP} ")
                  and t.status not in (*_FINAL, TaskStatus.FAILED)]
    closing = owed_close_out.active(config)
    if not closing and (waiting := owed_close_out.due(config)):
        click.echo(f"close-out: {len(waiting)} closed item(s) not recorded; the active {TRACK_ASOP} has no "
                   "close-out step (docs/owed-replies.md, Upgrading)", err=True)
    try:
        # A quiet hour files no run: nothing to record and no beads to pile up.
        if not unfinished and (any(plan.values()) or due_for_draft(config)
                               or closing and owed_close_out.due(config)):
            stamp = _now().strftime("%Y-%m-%dT%H:%M:%S")
            unfinished = [file_run(config, TRACK_ASOP, {"period": stamp}, f"{TRACK_ASOP} {stamp}")]
    except OwedError as e:
        raise click.ClickException(str(e))
    ok = all([work_run(config, t.id) for t in unfinished])
    drafts = _draft_runs(beads)
    ok = all([work_run(config, p.id) for p in drafts]) and ok
    report = {"items_open": sum(t.status in _LIVE for t in items(beads)), "drafts_worked": len(drafts)}
    click.echo(json.dumps(report))
    if not ok or state["errors"]:
        raise SystemExit(1)


@owed_group.command("draft")
@click.argument("ref")
@click.pass_context
def owed_draft(ctx, ref):
    """Draft the reply for one item now (by local id or hub item id). Never sends it."""
    from .hub_sync import info_of

    config = _configured(ctx)
    if config is None:
        return
    beads = open_lifecycle(config.tasks_path)
    task = beads.get(ref) or next((t for t in beads.list() if info_of(t).get("item_id") == ref), None)
    if task is None:
        raise click.ClickException(f"no work item {ref!r}")
    try:
        parent = request_draft(config, task.id)
    except OwedError as e:
        raise click.ClickException(str(e))
    ok = work_run(config, parent.id)
    click.echo(beads.get(task.id).description)
    if not ok:
        raise SystemExit(1)


@owed_group.command("list")
@click.option("--all", "everything", is_flag=True, help="Closed items too, with what happened at the source.")
@click.pass_context
def owed_list(ctx, everything):
    """Open owed replies and where each draft stands."""
    from . import owed_close_out
    beads = open_lifecycle(_config(ctx).tasks_path)
    rows = [t for t in items(beads) if everything or t.status in _LIVE]
    if not rows:
        click.echo("nothing owed")
    for t in rows:
        state = meta_of(t).get("status") or "no draft"
        record = meta_of(t).get("close_out")
        if t.status not in _LIVE:
            state = t.status.value
        click.echo(f"{t.id}  {state:<20} {t.title}")
        if everything and record:
            for line in owed_close_out.render(record).splitlines():
                click.echo(f"    {line}")


@owed_group.command("check")
@click.argument("what", type=click.Choice(CHECKS))
@click.option("--dir", "root", default="owed", type=click.Path(file_okay=False), show_default=True)
def owed_check(what, root):
    """The gate for a step: exit 0 only if that step's file is sound."""
    problems = check(what, Path(root))
    for p in problems:
        click.echo(f"FAIL {p}", err=True)
    if problems:
        raise SystemExit(1)
    click.echo(f"ok {what}")
