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
from typing import Any, Callable

from agentco_harness.inbox.brief import BriefEntry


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
            "thread_ts": thread_ts or entry.ts,
            "author": entry.author,
            "permalink": entry.permalink,
            "summary": entry.summary,
        }
        self._save(items)
        return True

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
                         v["summary"], seen, now - seen)
            )
        return sorted(out, key=lambda o: o.first_seen)
