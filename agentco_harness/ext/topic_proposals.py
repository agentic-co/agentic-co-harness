"""Topics the node could keep a record for and does not yet (`docs/topics.md`).

Day-log entries no listed topic matches are grouped by ticket prefix, then by
container. A group that recurs is written to `topics/proposals.json`: a match
rule, counts, a few words and links. Nothing is sent and `topics.yaml` is not
touched until the owner accepts one. Accepting queues the record
(`memory_create`); the topic is listed once the drain receipt names the record.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

import yaml

from .. import memory, topics
from ..clean_room import CleanRoomRefused, CleanRoomUnavailable
from ..filelock import lock_exclusive, unlock
from ..inbox.daily import _atomic_write, _read_json
from ..outbox import Outbox, OutboxRefused

SETTINGS_KEY = "topic_proposals"
FILE = "proposals.json"
EXAMPLE_LINKS = 3
TOP_TERMS = 5
_TICKET = re.compile(r"(?<![A-Za-z0-9])([A-Z][A-Z0-9]{1,9})-\d+(?![A-Za-z0-9])")


@dataclass(frozen=True)
class Settings:
    min_entries: int = 3
    min_days: int = 2
    owner: str = ""  # the record's label; `accept` needs it
    level: str = "internal"
    layer: str = "shared"


def settings(config: Any) -> Settings:
    raw = (getattr(config, "extension_settings", None) or {}).get(SETTINGS_KEY) or {}
    if not isinstance(raw, Mapping):
        raise topics.TopicError(f"extension_settings.{SETTINGS_KEY} must be a mapping")
    unknown = sorted(set(raw) - set(Settings.__dataclass_fields__))
    if unknown:
        raise topics.TopicError(f"unknown {SETTINGS_KEY} key(s): {', '.join(unknown)}")
    for key in ("min_entries", "min_days"):
        value = raw.get(key, getattr(Settings, key))
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise topics.TopicError(f"{SETTINGS_KEY}.{key} must be a positive integer")
    return Settings(**{k: v if k.startswith("min_") else str(v) for k, v in raw.items()})


def _listed(config: Any) -> list[topics.Topic]:
    path = topics.node_dir(config) / topics.TOPICS_FILE
    return topics.load_topics(path) if path.exists() else []


class _Store:
    """`topics/proposals.json`, held under its lock."""

    def __init__(self, config: Any) -> None:
        self.dir = topics.node_dir(config) / topics.STATE_DIR
        self.path = self.dir / FILE

    def __enter__(self) -> dict:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.handle = open(self.dir / "proposals.lock", "a+")
        lock_exclusive(self.handle)
        data = _read_json(self.path, {})
        self.data = data if isinstance(data, dict) else {}
        self.data.setdefault("proposals", [])
        self.data.setdefault("dismissed", [])
        self.data.setdefault("accepting", {})
        return self.data

    def __exit__(self, kind, *exc) -> None:
        try:
            if kind is None:
                _atomic_write(self.path, json.dumps(self.data, indent=1, sort_keys=True, ensure_ascii=False))
        finally:
            unlock(self.handle)
            self.handle.close()


def _unmatched(config: Any, now: datetime, lookback_days: int, listed: list[topics.Topic]) -> list[dict]:
    from .topic_memory import connected

    out: dict[str, dict] = {}
    for source in connected(config):
        inbox = source.inbox
        if inbox is None:
            continue
        for entry in topics.day_entries(inbox.state_path, now, lookback_days):
            if (str(entry.get("source", "")).split(":")[0] == inbox.source and entry.get("label") != "noise"
                    and not any(t.matches_entry(entry) for t in listed)):
                out[entry["item_key"]] = entry
    return sorted(out.values(), key=lambda e: str(e.get("ts", "")))


def _slug(kind: str, value: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    if kind == "container":
        base = f"c-{base}"
    if len(base) > 48:
        base = f"c-{hashlib.sha256(value.encode()).hexdigest()[:12]}"
    slug, n = base, 2
    while slug in taken:
        slug, n = f"{base}-{n}", n + 1
    return slug


def _proposal(kind: str, value: str, entries: list[dict], now: datetime, st: Settings,
              taken: set[str]) -> Optional[dict]:
    days = sorted({topics.utc_day(str(e.get("ts", "")), now) for e in entries})
    if len(entries) < st.min_entries or len(days) < st.min_days:
        return None
    words = Counter(w for e in entries for w in topics.question_words(str(e.get("summary") or ""))
                    if len(w) >= 4 and not w[0].isdigit())
    terms = [w for w, n in words.most_common() if n >= 2 and w.upper().split("-")[0] != value][:TOP_TERMS]
    links = [str(e.get("permalink")) for e in reversed(entries)
             if str(e.get("permalink") or "").startswith(("http://", "https://"))]
    slug = _slug(kind, value, taken)
    taken.add(slug)
    if kind == "prefix":
        title, match = f"{value} tickets", {"ticket_prefixes": [value]}
    else:
        title = " ".join(terms[:2]).capitalize() or f"Conversation {value}"[:80]
        match = {"containers": [value]}
    return {"slug": slug, "key": f"{kind}:{value}", "title": title[:200], "match": match, "terms": terms,
            "entries": len(entries), "first": days[0], "last": days[-1],
            "links": list(dict.fromkeys(links))[:EXAMPLE_LINKS]}


def refresh(config: Any, now: Optional[datetime] = None) -> list[dict]:
    """Recompute the proposals from the day logs and keep them."""
    from . import topic_memory

    now = now or datetime.now(timezone.utc)
    st = settings(config)
    listed = _listed(config)
    entries = _unmatched(config, now, topic_memory.settings(config).lookback_days, listed)
    with _Store(config) as data:
        held = set(data["dismissed"]) | {row["key"] for row in data["accepting"].values()}
        taken = {t.slug for t in listed} | set(data["accepting"])
        prefixes: dict[str, list[dict]] = {}
        for entry in entries:
            text = f"{entry.get('summary', '')} {entry.get('permalink') or ''}"
            for prefix in set(_TICKET.findall(text)):
                prefixes.setdefault(prefix, []).append(entry)
        out, covered = [], set()
        for prefix, group in sorted(prefixes.items()):
            found = _proposal("prefix", prefix, group, now, st, taken)
            if found:  # its entries are spoken for, dismissed or not
                covered |= {e["item_key"] for e in group}
                if found["key"] not in held:
                    out.append(found)
        containers: dict[str, list[dict]] = {}
        for entry in entries:
            where = str(entry.get("container") or "")
            # "chats" and a direct message are a person or everyone, not a topic.
            if where and where != "chats" and entry.get("container_kind") != "dm" and entry["item_key"] not in covered:
                containers.setdefault(where, []).append(entry)
        for where, group in sorted(containers.items()):
            found = _proposal("container", where, group, now, st, taken)
            if found and found["key"] not in held:
                out.append(found)
        data["proposals"] = out
    return out


def refresh_quietly(config: Any, now: datetime) -> None:
    """For the scheduled task: proposals must not fail the records' update."""
    try:
        settle(config)
        refresh(config, now)
    except Exception as e:  # noqa: BLE001 - the type only, never text
        print(f"[topics] proposals not refreshed: {type(e).__name__}")


def _take(data: dict, slug: str) -> dict:
    found = next((p for p in data["proposals"] if p["slug"] == slug), None)
    if found is None:
        raise topics.TopicError(f"no proposal {slug!r} (see `agentic-co topic proposals`)")
    data["proposals"].remove(found)
    return found


def dismiss(config: Any, slug: str) -> None:
    with _Store(config) as data:
        data["dismissed"].append(_take(data, slug)["key"])


def _seed(proposal: Mapping[str, Any]) -> str:
    threads = "".join(f"- {proposal['last']} | link | {link}\n" for link in proposal["links"])
    return ("## Owner notes\n\n## State\n\n## Open actions\n\n## Open questions\n\n## People\n\n"
            f"## Meetings\n\n## Threads\n{threads}\n## Tickets\n")


def accept(config: Any, slug: str, *, now: Optional[datetime] = None) -> str:
    """Queue the record for a proposal. Returns "queued"; `settle` lists the topic."""
    st = settings(config)
    if not st.owner:
        raise topics.TopicError(f"set extension_settings.{SETTINGS_KEY}.owner, the new record's label owner")
    outbox = Outbox(config.outbox, store_dir=topics.node_dir(config))
    with _Store(config) as data:
        proposal = _take(data, slug)
        try:
            pushed = memory.remember(
                outbox, label={"owner": st.owner, "level": st.level}, layer=st.layer,
                title=proposal["title"], body=_seed(proposal),
                provenance={"kind": "run", "ref": f"topic-proposal:{slug}"},
                agent_label="topic-proposal",
                attempt_id=f"{slug}:{(now or datetime.now(timezone.utc)).isoformat()}")
        except (OutboxRefused, CleanRoomRefused, CleanRoomUnavailable) as e:
            raise topics.TopicError(f"the record was not queued: {type(e).__name__}") from None
        data["accepting"][slug] = {**proposal, "line_id": pushed.line["line_id"]}
    return "queued"


def _append(path: Path, row: dict) -> None:
    """Add one topic, keeping the file's own text when a plain append parses."""
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    rows = (yaml.safe_load(old) or {}).get("topics") or [] if old else []
    wanted = {"topics": [*rows, row]}
    indent = re.search(r"^([ \t]*)- ", old, re.M)
    block = yaml.safe_dump([row], sort_keys=False, allow_unicode=True)
    text = old + ("" if old.endswith("\n") else "\n") + "".join(
        f"{indent.group(1) if indent else ''}{line}\n" for line in block.splitlines())
    try:
        fits = yaml.safe_load(text) == wanted
    except yaml.YAMLError:
        fits = False
    _atomic_write(path, text if fits else yaml.safe_dump(wanted, sort_keys=False, allow_unicode=True))
    topics.load_topics(path)


def settle(config: Any) -> list[str]:
    """What became of the queued records; a published one is added to `topics.yaml`."""
    outbox = Outbox(config.outbox, store_dir=topics.node_dir(config)).path
    said: list[str] = []
    with _Store(config) as data:
        for slug, row in list(data["accepting"].items()):
            # Outbox before receipts, as `topics.reconcile` does.
            queued = any(r.get("line_id") == row["line_id"] for r in topics._jsonl(Path(outbox)))
            receipts = [r for r in topics._jsonl(Path(outbox).parent / "receipts.jsonl")
                        if r.get("line_id") == row["line_id"]]
            final = next((r for r in reversed(receipts) if r.get("state") in ("published", "refused")), None)
            if final is None and queued:
                continue
            del data["accepting"][slug]
            if final is None:
                said.append(f"{slug}: the record was lost before the hub answered; accept it again")
            elif final["state"] == "refused":
                said.append(f"{slug}: the hub refused the record ({final.get('code') or 'refused'})")
            else:
                item_id = str((final.get("result") or {}).get("item_id") or "")
                try:
                    _append(topics.node_dir(config) / topics.TOPICS_FILE, {
                        "slug": slug, "title": row["title"], "item_id": item_id, "match": row["match"]})
                    said.append(f"{slug}: added to topics.yaml")
                except (topics.TopicError, yaml.YAMLError, OSError):
                    said.append(f"{slug}: published as {item_id or 'an unnamed item'}; add it to topics.yaml by hand")
    return said


def wait(config: Any, slug: str, seconds: int) -> list[str]:
    deadline = time.monotonic() + seconds
    while True:
        said = settle(config)
        if any(line.startswith(f"{slug}:") for line in said) or time.monotonic() >= deadline:
            return said
        time.sleep(1.0)
