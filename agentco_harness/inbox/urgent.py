"""Urgent pings: a content-free signal that something needs a look.

The payload carries counts, ids, a permalink and an enum-like reason, never
message text, authors or summaries. The recipient follows the permalink. This
keeps the channel safe to swap (Telegram is being retired; the replacement is
undecided): the handler only talks to a ``UrgentNotifier``, and the sink is
chosen by config (``urgent: {sink: <name>, ...}``), so a new channel is a
registered factory, not a handler change.

``build_urgent_payload`` is the single place a payload is built, and it
allowlists its keys and value shapes, so a caller cannot smuggle text through it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

# Reason / kind vocabularies are closed on purpose: free text cannot ride along.
KINDS = ("urgent_item", "urgent_summary", "feed_failed", "silent_hours")
REASON_RE = re.compile(r"^[a-z0-9_:.-]{1,40}$")
_PERMALINK_RE = re.compile(r"^https?://\S{1,500}$")
_ID_RE = re.compile(r"^[A-Za-z0-9_.:\x1f-]{1,200}$")


@runtime_checkable
class UrgentNotifier(Protocol):
    def send(self, payload: dict[str, Any]) -> None: ...


def build_urgent_payload(
    kind: str,
    *,
    count: int = 1,
    container_id: str = "",
    permalink: str = "",
    item_key: str = "",
    reason: str = "",
) -> dict[str, Any]:
    """Content-free payload. Raises ValueError on anything shaped like prose."""
    if kind not in KINDS:
        raise ValueError(f"unknown urgent kind {kind!r}")
    payload: dict[str, Any] = {"kind": kind, "count": int(count)}
    if container_id:
        if not _ID_RE.match(container_id):
            raise ValueError("container_id is not an id")
        payload["container_id"] = container_id
    if permalink:
        if not _PERMALINK_RE.match(permalink):
            raise ValueError("permalink is not a URL")
        payload["permalink"] = permalink
    if item_key:
        if not _ID_RE.match(item_key):
            raise ValueError("item_key is not an id")
        payload["item_key"] = item_key.replace("\x1f", "|")
    if reason:
        if not REASON_RE.match(reason):
            raise ValueError("reason must be a short code, not text")
        payload["reason"] = reason
    return payload


class FileSink:
    """Default sink: append JSON lines to a local file. Nothing leaves the machine."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser()

    def send(self, payload: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, sort_keys=True) + "\n")


class NullSink:
    def send(self, payload: dict[str, Any]) -> None:
        return None


_SINKS: dict[str, Callable[[Mapping[str, Any]], UrgentNotifier]] = {}


def register_urgent_sink(name: str, factory: Callable[[Mapping[str, Any]], UrgentNotifier]) -> None:
    """Add a channel (e.g. a chat webhook). ``factory(sink_config) -> notifier``."""
    _SINKS[name] = factory


register_urgent_sink("file", lambda cfg: FileSink(cfg["path"]))
register_urgent_sink("none", lambda cfg: NullSink())


def build_notifier(spec: Mapping[str, Any] | None, *, default_path: str | Path) -> UrgentNotifier:
    """Notifier from config. No spec -> the local file sink at ``default_path``."""
    spec = dict(spec or {})
    name = str(spec.get("sink", "file"))
    if name not in _SINKS:
        raise ValueError(f"unknown urgent sink {name!r}; registered: {sorted(_SINKS)}")
    spec.setdefault("path", str(default_path))
    return _SINKS[name](spec)
