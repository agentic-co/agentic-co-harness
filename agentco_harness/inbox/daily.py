"""The daily brief: one file per day, rebuilt on every run.

The hourly ``brief-YYYY-MM-DD.md`` is an append-only log (one section per run).
Nobody wants to read 24 of those. The daily brief is what the user reads:
``daily-YYYY-MM-DD.md`` in ``daily_dir``, rewritten atomically after every run
from durable state, so it always shows the whole day, not the last hour.

Several sources (one per inbox config) can share one ``daily_dir``: each run
writes its own section file and the daily file is composed from every section
present for the day.

Per source, in reading order:

1. **Urgent**: today's urgent items that are still open.
2. **Waiting on you**: every open loop from the ledger, oldest first, with age.
   This is the list that survives across hours and days.
3. **Your issues** (issue trackers with an assigned-issues query): blocked first,
   then in progress, then to do, with due dates and today's status changes.
4. **Missed today**, **Knowledge today**, **Unclassified today**.

Retention is the same as the hourly brief: summaries are the labeller's
paraphrase, never message text. Issue titles from the assigned snapshot are the
one exception and are truncated.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, fields
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from .brief import BriefEntry, _clean, format_age, is_missed, parse_ts
from .ledger import OpenLoop

SOURCE_TITLES = {"slack": "Slack", "teams": "Teams", "outlook": "Outlook", "jira": "Jira",
                 "github": "GitHub", "ado": "Azure DevOps"}
SOURCE_ORDER = ("slack", "teams", "outlook", "jira", "github", "ado")
CHAT_SOURCES = ("slack", "teams")
_ENTRY_FIELDS = {f.name for f in fields(BriefEntry)}


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def day_key(now: datetime) -> str:
    return now.astimezone().strftime("%Y-%m-%d")


class DayLog:
    """Today's brief entries for one source (metadata + paraphrase only)."""

    def __init__(self, state_dir: Path | str, now: datetime) -> None:
        self.path = Path(state_dir) / f"day-{day_key(now)}.json"

    def load(self) -> dict[str, Any]:
        data = _read_json(self.path, {})
        return data if isinstance(data, dict) else {}

    def record(self, entries: Iterable[BriefEntry], now: datetime, *, failed: bool = False) -> dict[str, Any]:
        data = self.load()
        kept: dict[str, dict] = data.get("entries", {})
        for e in entries:
            kept.setdefault(e.item_key, asdict(e))
        data["entries"] = kept
        data["runs"] = int(data.get("runs", 0)) + 1
        data["failed_runs"] = int(data.get("failed_runs", 0)) + (1 if failed else 0)
        data["last_run"] = now.isoformat()
        _atomic_write(self.path, json.dumps(data, indent=1, sort_keys=True))
        return data

    def close_out(self, item_id: str, record: dict[str, Any]) -> None:
        """Remember an item closed today and what happened at its source."""
        data = self.load()
        data.setdefault("closed_out", {})[item_id] = record
        _atomic_write(self.path, json.dumps(data, indent=1, sort_keys=True))

    @staticmethod
    def entries(data: dict[str, Any]) -> list[BriefEntry]:
        out = []
        for v in (data.get("entries") or {}).values():
            if isinstance(v, dict):
                out.append(BriefEntry(**{k: v[k] for k in v if k in _ENTRY_FIELDS}))
        return sorted(out, key=lambda e: float(parse_ts(e.ts).timestamp()) if parse_ts(e.ts) else 0.0)


class AssignedTracker:
    """Snapshot of assigned issues, remembering when each status last changed."""

    def __init__(self, state_dir: Path | str) -> None:
        self.path = Path(state_dir) / "assigned.json"

    def update(self, issues: Sequence[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
        prev = _read_json(self.path, {})
        prev = prev if isinstance(prev, dict) else {}
        stamp = now.isoformat()
        out: dict[str, dict[str, Any]] = {}
        for i in issues:
            old = prev.get(i["key"]) or {}
            row = dict(i)
            if not old:
                row.update(first_seen=stamp, status_since="", prev_status="")
            elif old.get("status") != i["status"]:
                row.update(first_seen=old.get("first_seen", stamp), status_since=stamp,
                           prev_status=old.get("status", ""))
            else:
                row.update(first_seen=old.get("first_seen", stamp),
                           status_since=old.get("status_since", ""),
                           prev_status=old.get("prev_status", ""))
            out[i["key"]] = row
        today = day_key(now)
        for k, old in prev.items():  # left the list: done or reassigned
            if k in out or not isinstance(old, dict):
                continue
            gone = old.get("gone_at") or stamp
            if day_key(datetime.fromisoformat(gone)) == today:
                out[k] = {**old, "gone_at": gone}
        _atomic_write(self.path, json.dumps(out, indent=1, sort_keys=True))
        return list(out.values())

    def load(self) -> list[dict[str, Any]] | None:
        data = _read_json(self.path, None)
        return list(data.values()) if isinstance(data, dict) else None


# -- rendering -------------------------------------------------------------------------


def _line(who: str, kind: str, ts: str, summary: str, link: str, now: datetime) -> str:
    link = f" {link}" if link else ""
    where = f" ({kind})" if kind else ""
    return f"- **{_clean(who, 80)}**{where}, {format_age(ts, now)} old: {_clean(summary)}{link}\n"


def _issue_line(i: dict[str, Any], base_url: str, now: datetime) -> str:
    bits = [i.get("status", "")]
    since = i.get("status_since") or ""
    if since and day_key(datetime.fromisoformat(since)) == day_key(now) and i.get("prev_status"):
        bits[0] = f"{i['prev_status']} → {i['status']} today"
    if i.get("due"):
        bits.append(f"due {i['due']}")
    if i.get("priority"):
        bits.append(i["priority"])
    if i.get("sprint"):
        bits.append(_clean(i["sprint"], 60))
    link = f" {base_url.rstrip('/')}/browse/{i['key']}" if base_url else ""
    return f"- **{i['key']}** {_clean(i.get('summary', ''), 120)} ({', '.join(b for b in bits if b)}){link}\n"


def _issue_group(i: dict[str, Any]) -> int:
    if i.get("gone_at"):
        return 3
    if i.get("blocked"):
        return 0
    cat = (i.get("status_category") or "").lower()
    return 1 if "progress" in cat else 2


def render_section(
    source: str,
    day: dict[str, Any],
    loops: Sequence[OpenLoop],
    now: datetime,
    *,
    assigned: Sequence[dict[str, Any]] | None = None,
    base_url: str = "",
) -> str:
    title = SOURCE_TITLES.get(source, source.title())
    entries = DayLog.entries(day)
    out = [f"## {title}\n\n"]

    def kind(k: str) -> str:  # container kinds only mean something on chat sources
        return k if source in CHAT_SOURCES else ""

    urgent = [l for l in loops if l.urgent]
    waiting = [l for l in loops if not l.urgent]
    if urgent:
        out.append(f"### Urgent ({len(urgent)})\n")
        out += [_line(l.who, kind(l.container_kind), l.item_ts or l.thread_ts, l.summary, l.permalink, now)
                for l in urgent]
        out.append("\n")
    out.append(f"### Waiting on you ({len(waiting)})\n")
    if waiting:
        out += [_line(l.who, kind(l.container_kind), l.item_ts or l.thread_ts, l.summary, l.permalink, now)
                for l in waiting]
    else:
        out.append("- Nothing open.\n")
    out.append("\n")

    if assigned is not None:
        live = [i for i in assigned if not i.get("gone_at")]
        out.append(f"### Your issues ({len(live)})\n")
        names = {0: "Blocked", 1: "In progress", 2: "To do", 3: "Left your list today"}
        if not assigned:
            out.append("- None assigned.\n")
        for g in range(4):
            group = sorted((i for i in assigned if _issue_group(i) == g),
                           key=lambda i: (i.get("due") or "9999", i["key"]))
            if group:
                out.append(f"**{names[g]}**\n")
                out += [_issue_line(i, base_url, now) for i in group]
        out.append("\n")

    def listed(name: str, rows: list[BriefEntry]) -> None:
        if rows:
            out.append(f"### {name} ({len(rows)})\n")
            out.extend(_line(e.who, kind(e.container_kind), e.ts, e.summary, e.permalink, now) for e in rows)
            out.append("\n")

    closed = list((day.get("closed_out") or {}).values())
    if closed:
        out.append(f"### Closed today ({len(closed)})\n")
        for c in closed:
            flag = f" **{c['flag']}**" if c.get("flag") else ""
            link = f" {c['link']}" if c.get("link") else ""
            out.append(f"- {_clean(c.get('title', ''), 120)}: {_clean(c.get('summary', ''))}{flag}{link}\n")
        out.append("\n")

    listed("Missed today", [e for e in entries if is_missed(e)])
    listed("Knowledge today", [e for e in entries if e.label == "knowledge" and not is_missed(e)])
    listed("Unclassified today, check manually", [e for e in entries if e.label == "unclassified"])
    quiet = sum(1 for e in entries if e.label in ("fyi", "noise") and not is_missed(e))
    fails = int(day.get("failed_runs", 0))
    last = day.get("last_run")
    last_s = datetime.fromisoformat(last).astimezone().strftime("%H:%M") if last else "never"
    out.append(
        f"_{int(day.get('runs', 0))} runs today, last {last_s}"
        + (f", **{fails} FAILED**" if fails else "")
        + f"; {len(entries)} items seen, {quiet} fyi/noise not listed._\n\n"
    )
    return "".join(out)


def write_daily(
    daily_dir: Path | str, source: str, section: str, now: datetime,
    clock_label: Callable[[datetime], str] = lambda n: n.astimezone().strftime("%H:%M"),
) -> Path:
    """Store this source's section and recompose today's daily brief."""
    d = Path(daily_dir).expanduser()
    day = day_key(now)
    _atomic_write(d / ".sections" / day / f"{source}.md", section)
    secs = sorted((d / ".sections" / day).glob("*.md"),
                  key=lambda p: (SOURCE_ORDER.index(p.stem) if p.stem in SOURCE_ORDER else 99, p.stem))
    body = "".join(p.read_text(encoding="utf-8") for p in secs)
    path = d / f"daily-{day}.md"
    _atomic_write(path, f"# Brief {day}\n\n_Updated {clock_label(now)}._\n\n{body}")
    return path
