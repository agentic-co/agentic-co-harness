"""Open-loop ledger for needs_reply items.

An item stays open until the user's own reply is observed in its thread or it
is dismissed. Persisted atomically as ``open.json``. Only metadata and the
caller's paraphrase are stored, never message text.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from agentco_harness.inbox.brief import BriefEntry, parse_ts
from agentco_harness.inbox.model import InboxItem


# Sources whose loop is an issue/PR: a later own comment on the same issue closes it.
ISSUE_SOURCES = ("jira", "github", "ado")
# Sources whose loop is a conversation that spans containers (an email thread lives in
# Inbox and Sent Items): a later own item with the same thread id closes it.
CONVERSATION_SOURCES = ("outlook",)


def _anchor_url(url: str) -> str:
    """An issue/PR permalink without query or fragment (comment ids live there)."""
    return url.split("#")[0].split("?")[0]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class OpenLoop:
    key: str
    container: str
    thread_ts: str
    author: str
    permalink: str
    summary: str
    first_seen: datetime
    age: timedelta
    author_name: str = ""
    urgent: bool = False
    item_ts: str = ""
    source: str = ""
    container_kind: str = ""

    @property
    def who(self) -> str:
        return self.author_name or self.author or "unknown"


class OpenLoopLedger:
    def __init__(
        self,
        directory: Path | str,
        clock: Callable[[], datetime] = _utcnow,
        retention: timedelta = timedelta(days=30),
    ) -> None:
        self.path = Path(directory) / "open.json"
        self._clock = clock
        self.retention = retention

    # -- persistence ------------------------------------------------------
    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
        return dict(data.get("items", {}))

    def _save(self, items: dict[str, dict[str, Any]]) -> None:
        now = self._clock()
        keep: dict[str, dict[str, Any]] = {}
        for k, v in items.items():
            closed = v.get("closed_at")
            if closed and now - datetime.fromisoformat(closed) > self.retention:
                continue
            keep[k] = v
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".open.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"items": keep}, fh, indent=2, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    # -- API --------------------------------------------------------------
    def entries(self) -> dict[str, dict[str, Any]]:
        """Every loop still recorded, by key, with its status (open, closed, dismissed, expired)."""
        return self._load()

    def add(self, entry: BriefEntry, thread_ts: str = "") -> bool:
        """Open a loop for a needs_reply entry. Idempotent; keeps first_seen."""
        if entry.label != "needs_reply":
            return False
        items = self._load()
        existing = items.get(entry.item_key)
        if existing is not None and existing.get("status") == "open":
            return False
        if existing is not None:  # already closed/dismissed: stay closed
            return False
        items[entry.item_key] = {
            "status": "open",
            "first_seen": self._clock().isoformat(),
            "container": entry.container,
            "thread_ts": thread_ts or entry.thread_ts or entry.ts,
            "item_ts": entry.ts,
            "source": entry.source,
            "container_kind": entry.container_kind,
            "author_name": entry.author_name,
            "urgent": entry.urgent,
            "author": entry.author,
            "permalink": entry.permalink,
            "summary": entry.summary,
        }
        if entry.code:
            items[entry.item_key]["code"] = entry.code
        self._save(items)
        return True

    def annotate(self, keys: Iterable[str], fields: dict[str, Any]) -> None:
        """Add ``fields`` to the entries of ``keys`` that exist; status is untouched."""
        items = self._load()
        found = [k for k in keys if k in items]
        for k in found:
            items[k].update(fields)
        if found:
            self._save(items)

    def observe_own_reply(self, container: str, thread_ts: str) -> list[str]:
        items = self._load()
        closed = []
        for k, v in items.items():
            if (
                v.get("status") == "open"
                and v["container"] == container
                and v["thread_ts"] == thread_ts
            ):
                v["status"] = "closed"
                v["closed_at"] = self._clock().isoformat()
                closed.append(k)
        self._save(items)
        return closed

    def observe_own_items(self, own: Iterable[InboxItem]) -> list[str]:
        """Close loops the user has answered, judged from their OWN items.

        * a reply in the loop's thread (same container, same thread anchor);
        * any later message in the same DM or group DM (people reply inline there);
        * for an issue tracker (jira, github, ado), a later own item on the same issue
          (same permalink path, query string and fragment ignored);
        * for email (outlook), a later own item in the same conversation, in any folder.
        A later message in a channel outside the thread does not close a loop.
        """
        own = list(own)
        if not own:
            return []
        items = self._load()
        closed: list[str] = []
        for k, v in items.items():
            if v.get("status") != "open":
                continue
            loop_ts = parse_ts(v.get("item_ts") or v.get("thread_ts") or "")
            anchor = v.get("thread_ts")
            src = (v.get("source") or "").split(":")[0]
            issue = _anchor_url(v.get("permalink") or "") if src in ISSUE_SOURCES else ""
            conv = anchor if src in CONVERSATION_SOURCES else ""
            for o in own:
                o_ts = parse_ts(o.ts)
                later = loop_ts is not None and o_ts is not None and o_ts > loop_ts
                same_container = o.container_id == v.get("container")
                if (
                    (same_container and anchor and (o.thread_ts or o.ts) == anchor and later)
                    or (same_container and o.container_kind in ("dm", "group") and later
                        and not o.thread_ts)
                    or (issue and _anchor_url(o.permalink) == issue and later)
                    or (conv and o.thread_ts == conv and later)
                ):
                    v["status"] = "closed"
                    v["closed_at"] = self._clock().isoformat()
                    closed.append(k)
                    break
        if closed:
            self._save(items)
        return closed

    def expire_older_than(self, max_age: timedelta) -> list[str]:
        """Dismiss open loops first seen longer ago than ``max_age``.

        A loop the run cannot follow (outside the allowlist) would otherwise stay
        open forever."""
        now = self._clock()
        items = self._load()
        gone = []
        for k, v in items.items():
            if v.get("status") == "open" and now - datetime.fromisoformat(v["first_seen"]) > max_age:
                v["status"] = "expired"
                v["closed_at"] = now.isoformat()
                gone.append(k)
        if gone:
            self._save(items)
        return gone

    def dismiss(self, key: str) -> bool:
        items = self._load()
        v = items.get(key)
        if v is None or v.get("status") != "open":
            return False
        v["status"] = "dismissed"
        v["closed_at"] = self._clock().isoformat()
        self._save(items)
        return True

    def open_items(self, now: datetime | None = None) -> list[OpenLoop]:
        now = now or self._clock()
        out = []
        for k, v in self._load().items():
            if v.get("status") != "open":
                continue
            seen = datetime.fromisoformat(v["first_seen"])
            out.append(
                OpenLoop(k, v["container"], v["thread_ts"], v["author"], v["permalink"],
                         v["summary"], seen, now - seen,
                         author_name=v.get("author_name", ""), urgent=bool(v.get("urgent")),
                         item_ts=v.get("item_ts", ""), source=v.get("source", ""),
                         container_kind=v.get("container_kind", ""))
            )
        return sorted(out, key=lambda o: o.first_seen)
