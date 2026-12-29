"""Company rituals: the deterministic half of the `company-standup`, `company-standdown` and
`company-weekly-retro` ASOPs (`asops/company-rituals/`).

Each company runs its own standup, standdown and weekly retro on its own node, against its own
hub, and leaves the result where the person's ritual view already reads it: decisions as work
items for the person (`work_kind: decision` with a summary and options) and follow-ups as plain
work items. Nothing here names a company. What a node reads is declared in its own config:

    extension_settings:
      ritual:
        timezone: America/Sao_Paulo          # default UTC
        agent: analyst                       # the node's agent that works the steps (default analyst)
        sources:
          - {name: work, kind: work}          # this node's own work items (the default)
          - {name: briefs, kind: file, path: "brief/daily-*.md", newest: 1, max_chars: 6000}
          - {name: tracker, kind: command, argv: ["my-summary-tool", "--since", "{since}"]}

Isolation is structural. `gather` reads only this node's store, files and the commands the node's
own config names; `file` writes only through this node's own work path (and so only to the hub
whose credential the node holds). No verb takes another node's path or url.

Files live in a run directory, by fixed names:

    <dir>/context.json    {ritual, period, since, sources: [{name, kind, status, detail, text}]}
    <dir>/proposals.json  {decisions: [{title, summary, options: [{label, pros, cons}]}],
                           followups: [{title, body}], source_notes}      (written by the composer)
    <dir>/filed.json      {ritual, period, items: [{key, title, kind, bead, hub_item}]}

`status` is ok, stale or unverified, never silently absent: a source that could not be read is an
entry that says so.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import subprocess
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import click

RITUALS = ("standup", "standdown", "weekly-retro")
SOURCE_KINDS = ("work", "file", "command")
STATUSES = ("ok", "stale", "unverified")
TITLE_MAX = 200
SUMMARY_MAX = 500
MAX_DECISIONS = 7
MAX_FOLLOWUPS = 10
COMMAND_TIMEOUT_S = 60
TEXT_CAP = 8000


class RitualError(Exception):
    """A refusal with a reason a person can act on."""


# ----------------------------------------------------------------- the window

def _tz(name: Optional[str]) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except Exception as e:  # noqa: BLE001 - an unknown zone is a config error, said plainly
        raise RitualError(f"unknown timezone {name!r}") from e


def default_period(ritual: str, tz: ZoneInfo, now: Optional[datetime] = None) -> str:
    local = (now or datetime.now(timezone.utc)).astimezone(tz)
    if ritual == "weekly-retro":
        iso = local.isocalendar()
        return f"{iso[0]}-W{iso[1]:02d}"
    return local.date().isoformat()


def window_since(ritual: str, period: str, tz: ZoneInfo) -> datetime:
    """The start of what this ritual covers, as UTC.

    standup: since the previous evening's close (19:30). standdown: since the morning's open
    (04:00). weekly-retro: the seven days before Friday 16:30 of the ISO week.
    """
    if ritual not in RITUALS:
        raise RitualError(f"unknown ritual {ritual!r} (one of {', '.join(RITUALS)})")
    if ritual == "weekly-retro":
        m = re.fullmatch(r"(\d{4})-W(\d{2})", period)
        if not m:
            raise RitualError(f"a weekly-retro period is YYYY-Www, got {period!r}")
        try:
            friday = date.fromisocalendar(int(m.group(1)), int(m.group(2)), 5)
        except ValueError as e:
            raise RitualError(f"not an ISO week: {period!r}") from e
        end = datetime.combine(friday, time(16, 30), tzinfo=tz)
        return (end - timedelta(days=7)).astimezone(timezone.utc)
    try:
        day = date.fromisoformat(period)
    except ValueError as e:
        raise RitualError(f"a {ritual} period is YYYY-MM-DD, got {period!r}") from e
    if ritual == "standup":
        return datetime.combine(day - timedelta(days=1), time(19, 30), tzinfo=tz).astimezone(timezone.utc)
    return datetime.combine(day, time(4, 0), tzinfo=tz).astimezone(timezone.utc)


# ------------------------------------------------------------------- sources

def _entry(name: str, kind: str, status: str, detail: str, text: str = "", **extra) -> dict:
    return {"name": name, "kind": kind, "status": status, "detail": detail[:300],
            "text": text[:TEXT_CAP], **extra}


def _parse_ts(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        t = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _read_work(spec: dict, config, since: datetime) -> dict:
    """This node's own beads: what is open for people, what finished since the window opened, what is stuck."""
    from .hub_sync import human_name, kind_of
    from .lifecycle import open_lifecycle

    name = spec.get("name") or "work"
    try:
        tasks = open_lifecycle(config.tasks_path).list()
    except Exception as e:  # noqa: BLE001 - a store that cannot be read is a finding, not a crash
        return _entry(name, "work", "unverified", f"queue not readable: {type(e).__name__}")
    openh, doneh, stuck = [], [], []
    for t in tasks:
        status = t.status.value
        when = _parse_ts(getattr(t, "updated_at", None))
        person = human_name(t) is not None
        row = f"{t.id} [{kind_of(t) if person else 'agent'}] {status}: {t.title}"
        pickup = (t.metadata or {}).get("work_pickup") or {}
        if person and pickup.get("failed"):
            row += f" (pickup: agent bead {pickup.get('bead')} failed)"
        elif person and pickup.get("review"):
            row += f" (pickup: prepared by {pickup.get('bead')}, waiting for your review)"
        recent = bool(when and when >= since)
        if status in ("done", "skipped", "cancelled"):
            if recent:
                doneh.append(row)
        elif status == "failed":
            if recent:
                stuck.append(row)
        elif person:
            openh.append(row)
        elif status in ("blocked", "verify_failed", "awaiting_verify"):
            stuck.append(row)
    lines = [f"OPEN FOR PEOPLE ({len(openh)}):", *openh[:40], f"DONE SINCE ({len(doneh)}):", *doneh[:40],
             f"STUCK OR FAILED ({len(stuck)}):", *stuck[:40]]
    return _entry(name, "work", "ok", f"{len(tasks)} beads read", "\n".join(lines),
                  counts={"open": len(openh), "done": len(doneh), "stuck": len(stuck)})


def _read_file(spec: dict, base: Path) -> dict:
    name = spec.get("name") or "file"
    pattern = spec.get("path")
    if not isinstance(pattern, str) or not pattern:
        return _entry(name, "file", "unverified", "no path configured")
    pattern = os.path.expanduser(pattern)
    full = pattern if os.path.isabs(pattern) else str(base / pattern)
    hits = sorted(glob.glob(full), key=os.path.getmtime, reverse=True)
    if not hits:
        return _entry(name, "file", "unverified", "no file matched")
    newest = max(1, int(spec.get("newest") or 1))
    cap = max(200, min(int(spec.get("max_chars") or 4000), TEXT_CAP))
    parts, stale = [], False
    for path in hits[:newest]:
        age_h = (datetime.now().timestamp() - os.path.getmtime(path)) / 3600
        stale = stale or age_h > float(spec.get("max_age_hours") or 36)
        try:
            body = Path(path).read_text(errors="replace")
        except OSError as e:
            return _entry(name, "file", "unverified", f"unreadable: {type(e).__name__}")
        parts.append(f"--- {os.path.basename(path)} ({age_h:.0f}h old)\n{body[:cap]}")
    return _entry(name, "file", "stale" if stale else "ok", f"{min(newest, len(hits))} file(s) read",
                  "\n".join(parts))


def _read_command(spec: dict, since: datetime, period: str) -> dict:
    name = spec.get("name") or "command"
    argv = spec.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        return _entry(name, "command", "unverified", "argv must be a non-empty list of strings")
    argv = [a.replace("{since}", since.isoformat()).replace("{period}", period) for a in argv]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_S, check=False)
    except FileNotFoundError:
        return _entry(name, "command", "unverified", "command not found")
    except subprocess.TimeoutExpired:
        return _entry(name, "command", "unverified", f"timed out after {COMMAND_TIMEOUT_S}s")
    if proc.returncode != 0:
        return _entry(name, "command", "unverified", f"exit {proc.returncode}")
    return _entry(name, "command", "ok", "exit 0", proc.stdout)


def settings(config) -> dict:
    raw = (getattr(config, "extension_settings", None) or {}).get("ritual") or {}
    if not isinstance(raw, dict):
        raise RitualError("extension_settings.ritual must be a mapping")
    return raw


def gather(config, ritual: str, period: str) -> dict:
    """Read every configured source once, read-only. A source that fails is an entry, not an absence."""
    cfg = settings(config)
    since = window_since(ritual, period, _tz(cfg.get("timezone")))
    base = Path(config.tasks_path).resolve().parent
    entries = []
    for spec in cfg.get("sources") or [{"name": "work", "kind": "work"}]:
        spec = spec if isinstance(spec, dict) else {}
        kind = spec.get("kind")
        if kind == "work":
            entries.append(_read_work(spec, config, since))
        elif kind == "file":
            entries.append(_read_file(spec, base))
        elif kind == "command":
            entries.append(_read_command(spec, since, period))
        else:
            entries.append(_entry(spec.get("name") or "?", str(kind), "unverified",
                                  f"unknown source kind (one of {', '.join(SOURCE_KINDS)})"))
    return {"ritual": ritual, "period": period, "since": since.isoformat(),
            "generated_at": datetime.now(timezone.utc).isoformat(), "sources": entries}


# ---------------------------------------------------------------------- checks

def check_context(ctx: dict) -> list[str]:
    problems = []
    if ctx.get("ritual") not in RITUALS:
        problems.append("context has no valid ritual")
    srcs = ctx.get("sources")
    if not isinstance(srcs, list) or not srcs:
        return problems + ["context has no sources"]
    for s in srcs:
        if not isinstance(s, dict) or not s.get("name"):
            problems.append("a source has no name")
        elif s.get("status") not in STATUSES:
            problems.append(f"source {s['name']!r} has status {s.get('status')!r}, not ok/stale/unverified")
        elif not s.get("detail"):
            problems.append(f"source {s['name']!r} has no detail line")
    return problems


def _points(v) -> list[str]:
    raw = [v] if isinstance(v, str) else v if isinstance(v, list) else []
    return [" ".join(x.split()) for x in raw if isinstance(x, str) and x.strip()]


def check_proposals(doc: dict, ctx: Optional[dict] = None) -> list[str]:
    """What a person can act on: every decision explains itself and offers a real choice."""
    if not isinstance(doc, dict):
        return ["proposals.json must be an object"]
    decisions = doc.get("decisions") or []
    followups = doc.get("followups") or []
    if not isinstance(decisions, list) or not isinstance(followups, list):
        return ["decisions and followups must be lists"]
    problems = []
    if len(decisions) > MAX_DECISIONS:
        problems.append(f"{len(decisions)} decisions; at most {MAX_DECISIONS}, the rest is noise")
    if len(followups) > MAX_FOLLOWUPS:
        problems.append(f"{len(followups)} follow-ups; at most {MAX_FOLLOWUPS}")
    seen: set[str] = set()
    for i, d in enumerate(decisions, 1):
        where = f"decision {i}"
        if not isinstance(d, dict) or not str(d.get("title") or "").strip():
            problems.append(f"{where} has no title")
            continue
        title = " ".join(str(d["title"]).split())
        if len(title) > TITLE_MAX:
            problems.append(f"{where} title is over {TITLE_MAX} characters")
        if title.lower() in seen:
            problems.append(f"{where} repeats the title {title!r}")
        seen.add(title.lower())
        summary = " ".join(str(d.get("summary") or "").split())
        if not summary:
            problems.append(f"{where} ({title!r}) has no summary")
        elif len(summary) > SUMMARY_MAX:
            problems.append(f"{where} summary is over {SUMMARY_MAX} characters")
        opts = d.get("options")
        if not isinstance(opts, list) or len(opts) < 2:
            problems.append(f"{where} ({title!r}) needs at least two options")
            continue
        for j, o in enumerate(opts, 1):
            if not isinstance(o, dict) or not str(o.get("label") or "").strip():
                problems.append(f"{where} option {j} has no label")
            elif not _points(o.get("pros")) or not _points(o.get("cons")):
                problems.append(f"{where} option {o['label']!r} needs at least one pro and one con")
    for i, f in enumerate(followups, 1):
        if not isinstance(f, dict) or not str(f.get("title") or "").strip():
            problems.append(f"follow-up {i} has no title")
    if ctx is not None:
        if (doc.get("ritual"), doc.get("period")) != (ctx.get("ritual"), ctx.get("period")):
            problems.append("proposals.json must carry the same ritual and period as context.json "
                            "(a leftover from an earlier run is not this run's)")
        bad = [s["name"] for s in ctx.get("sources", []) if s.get("status") != "ok"]
        if bad and not doc.get("source_notes"):
            problems.append(f"sources not ok ({', '.join(bad)}) must be named in source_notes")
    return problems


# ---------------------------------------------------------------------- filing

def item_key(ritual: str, period: str, kind: str, title: str) -> str:
    digest = hashlib.sha256(" ".join(title.lower().split()).encode()).hexdigest()[:12]
    return f"ritual:{ritual}:{period}:{kind}:{digest}"


def plan_items(doc: dict, ritual: str, period: str) -> list[dict]:
    items = []
    for d in doc.get("decisions") or []:
        title = " ".join(d["title"].split())
        summary = " ".join(d["summary"].split())
        items.append({"kind": "decision", "title": title, "summary": summary,
                      "options": [{"label": " ".join(str(o["label"]).split()),
                                   "pros": _points(o.get("pros")), "cons": _points(o.get("cons"))}
                                  for o in d["options"]],
                      "body": str(d.get("body") or summary),
                      "key": item_key(ritual, period, "decision", title)})
    for f in doc.get("followups") or []:
        title = " ".join(f["title"].split())
        items.append({"kind": "task", "title": title, "body": str(f.get("body") or title),
                      "key": item_key(ritual, period, "task", title)})
    return items


def file_items(config, items: list[dict], *, who: Optional[str]) -> list[dict]:
    """File each item as a work item for the person, idempotently, through this node's own work path.

    The same path as `agentic-co work new`: a local bead assigned `human:<name>`, synced to this
    node's hub when one is configured. A repeated key returns the first item and writes nothing.
    """
    from .hub_sync import human_name
    from .lifecycle import open_lifecycle

    beads = open_lifecycle(config.tasks_path)
    name = who or config.hub.human or os.environ.get("USER") or "me"
    out = []
    for it in items:
        meta: dict = {"work_kind": it["kind"], "ritual_key": it["key"]}
        if it["kind"] == "decision":
            meta["work_summary"] = it["summary"]
            meta["work_options"] = it["options"]
        task = beads.create(title=it["title"], description=it["body"], assigned_to=f"human:{name}",
                            source="ritual", metadata=meta, natural_key=it["key"])
        out.append({"key": it["key"], "title": it["title"], "kind": it["kind"], "bead": task.id,
                    "assignee": human_name(task) or name})
    return out


def sync_hub(config) -> Optional[str]:
    """Push new items to this node's hub. None when synced, or when no hub is configured."""
    from .hub_client import HubRefusal, HubUnreachable, client_from_config
    from .hub_sync import sync
    from .lifecycle import open_lifecycle

    if not config.hub.url or not config.hub.sync:
        return None
    try:
        client = client_from_config(config)
        if client:
            sync(client, open_lifecycle(config.tasks_path), config.hub.human)
    except (HubRefusal, HubUnreachable) as e:
        return str(e)[:200]
    return None


def attach_hub_ids(config, filed: list[dict]) -> None:
    from .hub_sync import info_of
    from .lifecycle import open_lifecycle

    beads = open_lifecycle(config.tasks_path)
    for row in filed:
        t = beads.get(row["bead"])
        info = info_of(t) if t else {}
        row["hub_item"] = info.get("item_id")
        if info.get("error"):
            row["error"] = info["error"]


# ------------------------------------------------------------------------- CLI

def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        raise click.ClickException(f"{path} does not exist")
    except json.JSONDecodeError as e:
        raise click.ClickException(f"{path} is not JSON: {e}")


def _config(ctx):
    from .config import Config
    return Config.load(ctx.obj["config_path"])


def _resolve(config, ritual: str, period: Optional[str]) -> str:
    try:
        return period or default_period(ritual, _tz(settings(config).get("timezone")))
    except RitualError as e:
        raise click.ClickException(str(e))


_DIR = click.option("--dir", "run_dir", default=".", type=click.Path(file_okay=False), show_default=True,
                    help="The run directory holding context.json, proposals.json, filed.json.")


@click.group("ritual")
def ritual_group():
    """Company rituals: standup, standdown and weekly retro for this node's company.

    The ASOPs in `asops/company-rituals/` call these; every verb reads and writes only this node.
    """


@ritual_group.command("gather")
@click.argument("ritual", type=click.Choice(RITUALS))
@click.option("--period", default=None, help="YYYY-MM-DD, or YYYY-Www for weekly-retro. Default: now.")
@_DIR
@click.pass_context
def ritual_gather(ctx, ritual, period, run_dir):
    """Read every configured source, read-only, into DIR/context.json."""
    config = _config(ctx)
    period = _resolve(config, ritual, period)
    try:
        doc = gather(config, ritual, period)
    except RitualError as e:
        raise click.ClickException(str(e))
    out = Path(run_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "context.json").write_text(json.dumps(doc, indent=2))
    for s in doc["sources"]:
        click.echo(f"{s['status']:<10} {s['name']}: {s['detail']}")


@ritual_group.command("check")
@click.argument("what", type=click.Choice(["context", "proposals", "filed"]))
@_DIR
def ritual_check(what, run_dir):
    """The gate for a step: exit 0 only if DIR's file for WHAT is sound."""
    d = Path(run_dir)
    if what == "context":
        problems = check_context(_load(d / "context.json"))
    elif what == "proposals":
        ctx = _load(d / "context.json") if (d / "context.json").exists() else None
        problems = check_proposals(_load(d / "proposals.json"), ctx)
    else:
        filed = _load(d / "filed.json")
        rows = filed.get("items") or []
        problems = [f"{r.get('title')!r} has no local item" for r in rows if not r.get("bead")]
        if not rows and filed.get("expected"):
            problems.append("proposals named items but none were filed")
        waiting = [r for r in rows if filed.get("hub") and not r.get("hub_item")]
        if waiting:
            # The node's next cycle retries the push with the node's credential; not a failed step.
            click.echo(f"note: {len(waiting)} item(s) filed locally, pending hub sync", err=True)
    if problems:
        for p in problems:
            click.echo(f"FAIL {p}", err=True)
        raise SystemExit(1)
    click.echo(f"ok {what}")


@ritual_group.command("file")
@_DIR
@click.option("--dry-run", is_flag=True, help="Validate and print what would be filed; write nothing.")
@click.option("--assign", "who", default=None, help="Who the items are for. Default: hub.human.")
@click.option("--title-prefix", default="", help="Prefixed to every title (a test run uses '[test] ').")
@click.pass_context
def ritual_file(ctx, run_dir, dry_run, who, title_prefix):
    """File DIR/proposals.json as work items for the person, on this node's hub only."""
    config = _config(ctx)
    d = Path(run_dir)
    context = _load(d / "context.json")
    doc = _load(d / "proposals.json")
    problems = check_proposals(doc, context)
    if problems:
        for p in problems:
            click.echo(f"FAIL {p}", err=True)
        raise SystemExit(1)
    items = plan_items(doc, context["ritual"], context["period"])
    for it in items:
        it["title"] = (title_prefix + it["title"])[:TITLE_MAX]
    if dry_run:
        for it in items:
            extra = f"  options={[o['label'] for o in it['options']]}" if it["kind"] == "decision" else ""
            click.echo(f"would file [{it['kind']}] {it['title']}  key={it['key']}{extra}")
        click.echo(f"{len(items)} item(s); nothing written (dry run)")
        return
    filed = file_items(config, items, who=who)
    err = sync_hub(config)
    attach_hub_ids(config, filed)
    out = {"ritual": context["ritual"], "period": context["period"], "hub": bool(config.hub.url),
           "expected": len(items), "sync_error": err, "items": filed}
    (d / "filed.json").write_text(json.dumps(out, indent=2))
    for r in filed:
        click.echo(f"{r['kind']:<8} {r['bead']}  hub={r.get('hub_item') or '-'}  {r['title']}")
    if err:
        click.echo(f"(hub not synced: {err}; the next cycle retries)", err=True)


@ritual_group.command("run")
@click.argument("ritual", type=click.Choice(RITUALS))
@click.option("--period", default=None)
@click.pass_context
def ritual_run(ctx, ritual, period):
    """File this period's ritual run (the ASOP `company-<ritual>`), once. A repeat is a no-op.

    The steps are then worked by the node's normal cycle. Meant for the scheduler.
    """
    from asop.errors import Refusal

    from .asop_store import AsopStore
    from .lifecycle import open_lifecycle

    config = _config(ctx)
    period = _resolve(config, ritual, period)
    asop_id = f"company-{ritual}"
    beads = open_lifecycle(config.tasks_path)
    title = f"{asop_id} {period}"
    if any(t.title == title and t.parent_id is None for t in beads.list()):
        click.echo(f"already filed: {title}")
        return
    input_name = "week" if ritual == "weekly-retro" else "date"
    try:
        # Every role is an agent on this node: the one `extension_settings.ritual.agent` names.
        agent = str(settings(config).get("agent") or "analyst")
        bindings = {role: agent for role in ("collector", "composer", "publisher")}
        parent = AsopStore(config.asops_path).run(asop_id, inputs={input_name: period}, bindings=bindings,
                                                  beads=beads, version=None, title=title)
    except Refusal as e:
        raise click.ClickException(f"{e.code}: {e.message}\n  {e.remediation}")
    click.echo(f"filed run {parent.id}: {title}")
