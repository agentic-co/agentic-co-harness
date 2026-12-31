"""Work items, both ways, between this runtime's beads and its hub (hub ADR 0019).

The runtime has two relations to a hub's queue. Agent work is PULLED under a
lease and executed (`hub_client.pull_and_mirror`). This module is the other one:
work that belongs to a PERSON. It has no lease, because a person never pulls.

  * UP    a local bead assigned to `human:<name>` is filed on the hub as an item
          assigned to `<name>`, under the natural key `rt:<actor>:<bead key or id>`.
          Every cycle re-runs the sweep and the key makes that a no-op, so feeds,
          inbox triage, recurring definitions and `work new` all reach the hub by
          one rule, with no per-source code.
  * TEXT  when the title or description of a bead filed UP changes, the hub item is
          revised (hub `work revise`), so the hub does not show the text it was filed
          with. A hub without the route leaves the old text there and the rest syncs.
  * STATUS  completing, declining or snoozing the bead is reported with the hub's
          `resolve` verb. A hub that already closed the item wins, see DOWN.
  * DOWN  hub items assigned to `hub.human` become local human beads (they show in
          `agentic-co me`). An item that was completed, failed or taken away on
          the hub closes its local bead on the next cycle.

Only human beads go up. An agent bead is executed here and needs no queue
elsewhere, and filing it assigned to this node would hand it back through intake.

A bead is linked to its hub item by `metadata.hub_sync`; a bead pulled under a
lease carries `metadata.hub` instead and is never touched here.

A plane is advisory (hub_client §9): unreachable or refusing means this cycle
syncs nothing and the cycle goes on. One bead's refusal is recorded on that bead
(`hub_sync.error`) and the sweep continues.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from .beads import Beads, Task, TaskStatus, natural_key_of
from .hub_client import HUB_KEY, HubClient, HubRefusal, HubUnreachable, client_from_config
from .humans import HUMAN_PREFIX, is_human_assigned

SYNC_KEY = "hub_sync"
_OPEN = (TaskStatus.PENDING, TaskStatus.BLOCKED, TaskStatus.IN_PROGRESS)
_CLOSED_LOCALLY = (TaskStatus.DONE, TaskStatus.SKIPPED, TaskStatus.CANCELLED, TaskStatus.FAILED)
_MAX_KEY = 150
#: The hub's bounds on a revised title and description; a filing uses the same,
#: so what was filed and what is revised are cut at one place.
TITLE_MAX = 500
DESCRIPTION_MAX = 20_000
#: A hub answer that will not change for the same text, so it is not sent again.
_FINAL_STATUS = (400, 403, 404, 409, 422)


@dataclass
class SyncReport:
    filed: list[str] = field(default_factory=list)
    revised: list[str] = field(default_factory=list)
    reported: list[str] = field(default_factory=list)
    mirrored: list[str] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.filed or self.revised or self.reported or self.mirrored or self.closed or self.errors)

    def summary(self) -> str:
        return (f"filed {len(self.filed)}, revised {len(self.revised)}, reported {len(self.reported)}, mirrored {len(self.mirrored)}, "
                f"closed {len(self.closed)}, errors {len(self.errors)}")


def human_name(task: Task) -> Optional[str]:
    if task.assigned_to and is_human_assigned(task):
        return task.assigned_to[len(HUMAN_PREFIX):] or None
    return None


def own_key(client: HubClient, task: Task) -> str:
    """The key a bead is filed under. Stable for the life of the bead."""
    base = natural_key_of(task) or task.id
    key = f"rt:{client.actor}:{base}"
    if len(key) > _MAX_KEY:
        key = f"rt:{client.actor}:{hashlib.sha256(base.encode()).hexdigest()[:32]}"
    return key


def info_of(task: Task) -> dict:
    return dict((task.metadata or {}).get(SYNC_KEY) or {})


def kind_of(task: Task) -> str:
    return str((task.metadata or {}).get("work_kind") or "task")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def local_text(task: Task) -> tuple[str, str]:
    """The title and description this bead shows on the hub."""
    return task.title[:TITLE_MAX], (task.description or "")[:DESCRIPTION_MAX]


def _digest(title: str, description: str) -> str:
    return hashlib.sha256(json.dumps([title, description]).encode()).hexdigest()[:16]


def _note(beads: Beads, task: Task, **fields) -> Task:
    beads.annotate(task.id, {SYNC_KEY: {**info_of(task), **fields}})
    return beads.get(task.id) or task


def _fail(report: SyncReport, beads: Beads, task: Task, e: Exception) -> None:
    msg = f"{task.id}: {e}"
    report.errors.append(msg)
    try:
        _note(beads, task, error=str(e)[:300], error_at=_now())
    except Exception:  # noqa: BLE001 - recording the error must not stop the sweep
        pass


# ------------------------------------------------------------------ UP

def parse_option(text: str) -> dict:
    """`LABEL|PRO;PRO|CON;CON` as the hub's option shape. Pros and cons are optional."""
    label, _, rest = text.partition("|")
    pros, _, cons = rest.partition("|")
    if not label.strip():
        raise ValueError(f"an option needs a label: {text!r}")
    split = lambda v: [x.strip() for x in v.split(";") if x.strip()]  # noqa: E731
    return {"label": label.strip(), "pros": split(pros), "cons": split(cons)}


def _up_metadata(client: HubClient, task: Task) -> dict:
    """What a person's item carries to the hub.

    A decision also carries the two fields a person needs to choose, `summary` and
    `options` (the hub's ritual view reads exactly these, hub ADR 0018), and is marked
    with both `work_kind` (this runtime's own word) and `kind` (the ritual convention),
    so a hub that reads only one still lists it as a decision.
    """
    meta = task.metadata or {}
    kind = kind_of(task)
    out: dict = {"work_kind": kind, "description": local_text(task)[1],
                 "runtime": client.actor}
    if kind == "decision":
        out["kind"] = "decision"
    if isinstance(meta.get("work_summary"), str) and meta["work_summary"]:
        out["summary"] = meta["work_summary"][:1000]
    if isinstance(meta.get("work_options"), list) and meta["work_options"]:
        out["options"] = meta["work_options"][:10]
    return out


def file_up(client: HubClient, beads: Beads, report: SyncReport) -> None:
    for task in beads.list():
        if task.status not in _OPEN or not is_human_assigned(task):
            continue
        if (task.metadata or {}).get(HUB_KEY) or info_of(task).get("item_id"):
            continue
        name = human_name(task)
        if not name:
            continue
        try:
            made = client.create_work(
                local_text(task)[0], natural_key=own_key(client, task), assigned_agent=name,
                metadata=_up_metadata(client, task))
        except HubRefusal as e:
            _fail(report, beads, task, e)
            continue
        item = made.get("item") or {}
        beads.annotate(task.id, {SYNC_KEY: {
            "item_id": item.get("id"), "hub_id": client.origin_id(), "direction": "up",
            "assignee": name, "filed_at": _now(),
            # What the hub holds, not what was sent: a repeated key returns the
            # earlier item, and `push_text` then brings it up to date.
            "text": _digest(item.get("title") or "", (item.get("metadata") or {}).get("description") or ""),
            "declines_pushed": len((task.metadata or {}).get("decline_history") or [])}})
        report.filed.append(task.id)


# ------------------------------------------------------------------ TEXT

def push_text(client: HubClient, beads: Beads, report: SyncReport) -> None:
    """Revise the hub item of a bead filed up whose title or description changed.

    Runs before `push_status`, so a bead completed with a last change sends the
    text while the hub item is still open. A bead synced before the text was
    recorded is sent once; the hub ignores text equal to what it holds. A hub
    that cannot take a revision (no route, or not allowed to this credential)
    is asked once per sweep and again next cycle.
    """
    origin = None
    for task in beads.list():
        info = info_of(task)
        if not info.get("item_id") or info.get("closed") or info.get("direction") != "up":
            continue
        if task.status not in _OPEN and task.status is not TaskStatus.DONE:
            continue
        title, description = local_text(task)
        digest = _digest(title, description)
        if digest in (info.get("text"), info.get("text_refused")):
            continue
        origin = origin or client.origin_id()
        if info.get("hub_id") != origin:
            continue
        try:
            client.revise_work(info["item_id"], title=title, description=description)
        except HubRefusal as e:
            why = f"hub text not updated: {e}"[:300]
            if e.code in ("revise_unsupported", "route_not_allowed"):
                if info.get("text_error") != why:     # said once, not every cycle
                    _note(beads, task, text_error=why)
                    report.errors.append(f"{task.id}: {why}")
                return
            if e.code == "work_conflict":
                # closed on the hub meanwhile; `pull_down` closes the bead
                _note(beads, task, text_refused=digest, text_error=None)
                continue
            _note(beads, task, text_error=why,
                  text_refused=digest if e.http_status in _FINAL_STATUS else None)
            report.errors.append(f"{task.id}: {why}")
            continue
        _note(beads, task, text=digest, text_refused=None, text_error=None)
        report.revised.append(task.id)


# ------------------------------------------------------------------ STATUS

def _decline_reason(task: Task) -> str:
    history = (task.metadata or {}).get("decline_history") or []
    if history:
        return str(history[-1].get("reason") or "")
    return str(((task.metadata or {}).get("retirement") or {}).get("reason") or "")


def push_status(client: HubClient, beads: Beads, report: SyncReport) -> None:
    for task in beads.list():
        info = info_of(task)
        if not info.get("item_id") or info.get("closed"):
            continue
        declines = len((task.metadata or {}).get("decline_history") or [])
        try:
            if task.status is TaskStatus.DONE:
                client.resolve(info["item_id"], "done", result=_short(task.result))
                _note(beads, task, closed=True, pushed="done", error=None)
            elif task.status in _CLOSED_LOCALLY and not info.get("closed_by_hub"):
                client.resolve(info["item_id"], "declined", result=_decline_reason(task))
                _note(beads, task, closed=True, pushed="declined", error=None)
            elif (task.status is TaskStatus.PENDING and not is_human_assigned(task)
                    and declines > int(info.get("declines_pushed") or 0)):
                # a plain `tasks decline`: it went back to the LOCAL queue; the hub item
                # goes back to the hub's pool, and this bead stops being synced.
                client.resolve(info["item_id"], "declined", result=_decline_reason(task))
                _note(beads, task, closed=True, pushed="declined", error=None)
            else:
                until = (task.metadata or {}).get("snoozed_until")
                if until and until != info.get("snoozed_pushed") and task.status in _OPEN:
                    client.resolve(info["item_id"], "snoozed", until=str(until))
                    _note(beads, task, snoozed_pushed=until, error=None)
                else:
                    continue
            report.reported.append(task.id)
        except HubRefusal as e:
            if e.code == "not_the_assignee" and task.status in _CLOSED_LOCALLY:
                _note(beads, task, closed=True, error=f"hub no longer lists this as yours: {e.message}"[:300])
            else:
                _fail(report, beads, task, e)


def _short(result: Optional[str]) -> Optional[str]:
    return result[:500] if result else None


# ------------------------------------------------------------------ DOWN

def _close_locally(beads: Beads, task: Task, item: dict, how: str, report: SyncReport) -> None:
    try:
        if how == "done":
            beads.report_result(task.id, task.lease_attempt, TaskStatus.DONE, result=item.get("result"))
        else:
            beads.retire(task.id, by="hub", reason=how)
        _note(beads, task, closed=True, closed_by_hub=True, error=None)
        report.closed.append(task.id)
    except Exception as e:  # noqa: BLE001 - a gated or odd bead is recorded, not fatal
        _fail(report, beads, task, e)


def pull_down(client: HubClient, beads: Beads, human: Optional[str], report: SyncReport) -> None:
    linked = {info_of(t).get("item_id"): t for t in beads.list() if info_of(t).get("item_id")}
    origin = client.origin_id()
    for item in client.list_work():
        task = linked.get(item.get("id"))
        status, assignee = item.get("status"), item.get("assigned_agent")
        if task is None:
            if (not human or assignee != human or status not in ("pending", "in_progress")
                    or item.get("leased_by") or str(item.get("natural_key") or "").startswith(f"rt:{client.actor}:")):
                continue
            meta = item.get("metadata") or {}
            created = beads.create(
                title=item.get("title") or item["id"],
                description=str(meta.get("description") or item.get("title") or ""),
                assigned_to=f"{HUMAN_PREFIX}{human}", source="hub",
                natural_key=f"hubwork:{origin}:{item['id']}",
                metadata={SYNC_KEY: {"item_id": item["id"], "hub_id": origin, "direction": "down",
                                     "assignee": human, "mirrored_at": _now()},
                          "work_kind": meta.get("work_kind") or "task", "origin": meta.get("origin") or "hub"})
            if created.status in _OPEN:
                report.mirrored.append(created.id)
                note_answers(beads, created, item)
            continue
        info = info_of(task)
        if info.get("closed") or task.status in _CLOSED_LOCALLY:
            continue
        note_answers(beads, task, item)
        if status == "done":
            _close_locally(beads, task, item, "done", report)
        elif status == "failed":
            _close_locally(beads, task, item, "failed on the hub", report)
        elif status == "pending" and assignee != info.get("assignee"):
            _close_locally(beads, task, item, f"reassigned on the hub to {assignee or 'the pool'}", report)
        else:
            until = (item.get("metadata") or {}).get("snoozed_until")
            if until and until != (task.metadata or {}).get("snoozed_until"):
                beads.annotate(task.id, {"snoozed_until": until, SYNC_KEY: {**info, "snoozed_pushed": until}})


def note_answers(beads: Beads, task: Task, item: dict) -> None:
    """Copy the answers the hub holds on an item onto its local bead."""
    meta = item.get("metadata") or {}
    answers = meta.get("answers")
    if isinstance(answers, list) and answers != (task.metadata or {}).get("work_answers"):
        beads.annotate(task.id, {"work_answers": answers, "answered_at": meta.get("answered_at")})


# ------------------------------------------------------------------ entry points

def sync(client: HubClient, beads: Beads, human: Optional[str]) -> SyncReport:
    """Changed text up, status up, new beads up, then the hub's view down. Raises `HubUnreachable`."""
    report = SyncReport()
    push_text(client, beads, report)
    push_status(client, beads, report)
    file_up(client, beads, report)
    pull_down(client, beads, human, report)
    return report


def sync_cycle(orch) -> Optional[SyncReport]:
    """Run at the start of each cycle (before intake). Never raises."""
    cfg = getattr(orch.config, "hub", None)
    if cfg is None or not cfg.url or not getattr(cfg, "sync", True):
        return None
    try:
        client = client_from_config(orch.config)
        if client is None:
            return None
        report = sync(client, orch.beads, cfg.human)
    except (HubRefusal, HubUnreachable) as e:
        print(f"[hub] work sync skipped: {e}")
        return None
    if report:
        print(f"[hub] work sync: {report.summary()}")
        for line in report.errors:
            print(f"[hub] work sync error: {line}")
    return report
