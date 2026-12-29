"""Topics: what a node keeps a running record about, and what feeds each one.

A topic (a vendor, a project, a workstream) is listed in `topics.yaml` beside
the node's bead store, pointing at one shared memory item on the node's hub.
This module loads that file, matches the node's own inbox day logs and its
meetings folder to topics, and keeps each topic's state under `topics/`: which
inputs are already in the record (`<slug>.seen.json`) and the one revision in
flight (`<slug>.inflight.json`). An input is seen only once the drain receipt
for the revision that carried it says `published`. No file here holds message
text. `ext/topic_memory.py` does the update itself.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

import yaml

from .inbox.brief import _clean, parse_ts
from .inbox.daily import DayLog, _atomic_write, _read_json

TOPICS_FILE = "topics.yaml"
STATE_DIR = "topics"
MEETING_FILES = ("meeting.json", "summary.json")
TITLE_KEYS = ("title", "name", "subject", "topic")
DATE_KEYS = ("start_time", "started_at", "start", "date", "created_at")
MAX_MEETING_BYTES = 2 * 1024 * 1024
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_ITEM_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_MATCH_KEYS = ("containers", "ticket_keys", "ticket_prefixes", "terms")


class TopicError(ValueError):
    """`topics.yaml` or the topic settings are unusable. Nothing runs."""


@dataclass(frozen=True)
class Topic:
    slug: str
    title: str
    item_id: str
    containers: tuple[str, ...] = ()
    ticket_keys: tuple[str, ...] = ()
    ticket_prefixes: tuple[str, ...] = ()
    terms: tuple[str, ...] = ()

    def tickets_in(self, text: str) -> list[str]:
        """This topic's ticket keys named in `text`, upper-cased, in order."""
        found: list[tuple[int, str]] = []
        patterns = [re.escape(k) for k in self.ticket_keys]
        patterns += [rf"{re.escape(p.rstrip('-'))}-\d+" for p in self.ticket_prefixes]
        for pattern in patterns:
            for m in re.finditer(rf"(?<![A-Za-z0-9]){pattern}(?![A-Za-z0-9])", text, re.IGNORECASE):
                found.append((m.start(), m.group(0).upper()))
        return list(dict.fromkeys(key for _, key in sorted(found)))

    def has_term(self, text: str) -> bool:
        return any(re.search(rf"(?<!\w){re.escape(t)}(?!\w)", text, re.IGNORECASE) for t in self.terms)

    def matches_entry(self, entry: Mapping[str, Any]) -> bool:
        """A day-log entry: its container, a ticket key, or a term in the summary."""
        summary = str(entry.get("summary") or "")
        return (str(entry.get("container") or "") in self.containers
                or bool(self.tickets_in(f"{summary} {entry.get('permalink') or ''}"))
                or self.has_term(summary))


def node_dir(config: Any) -> Path:
    return Path(config.tasks_path).expanduser().resolve().parent


def load_topics(path: str | Path) -> list[Topic]:
    p = Path(path)
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise TopicError(f"no topic list: {p} does not exist (see docs/topics.md)") from None
    except (OSError, yaml.YAMLError) as e:
        raise TopicError(f"cannot read {p}: {type(e).__name__}") from e
    if not isinstance(raw, Mapping) or set(raw) != {"topics"} or not isinstance(raw["topics"], list):
        raise TopicError(f"{p} must be a mapping with one key, `topics:`, holding a list")
    out: list[Topic] = []
    for n, row in enumerate(raw["topics"], 1):
        where = f"{p} topic {n}"
        if not isinstance(row, Mapping) or set(row) != {"slug", "title", "item_id", "match"}:
            raise TopicError(f"{where}: exactly slug, title, item_id and match are required")
        slug, title, item_id = row["slug"], row["title"], row["item_id"]
        if not isinstance(slug, str) or not _SLUG.match(slug):
            raise TopicError(f"{where}: slug must be lower-case letters, digits and hyphens")
        if not isinstance(title, str) or not title.strip():
            raise TopicError(f"{where}: title must be a non-empty string")
        if not isinstance(item_id, str) or not _ITEM_ID.match(item_id):
            raise TopicError(f"{where}: item_id must be the hub's memory item id")
        match = row["match"]
        if not isinstance(match, Mapping) or set(match) - set(_MATCH_KEYS):
            raise TopicError(f"{where}: match takes only {list(_MATCH_KEYS)}")
        fields: dict[str, tuple[str, ...]] = {}
        for key in _MATCH_KEYS:
            values = match.get(key) or []
            if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
                raise TopicError(f"{where}: match.{key} must be a list of non-empty strings")
            fields[key] = tuple(v.strip() for v in values)
        if not any(fields.values()):
            raise TopicError(f"{where}: match is empty, so nothing would ever reach this topic")
        if any(t.slug == slug or t.item_id == item_id for t in out):
            raise TopicError(f"{where}: slug and item_id must each be used once")
        out.append(Topic(slug=slug, title=title.strip(), item_id=item_id, **fields))
    return out


# -- inputs -------------------------------------------------------------------------


def has_day_log(state_dir: Path, now: datetime, lookback_days: int) -> bool:
    """Whether the inbox has run at all inside the lookback window."""
    oldest = DayLog(state_dir, now - timedelta(days=lookback_days)).path.name
    return any(p.name >= oldest for p in Path(state_dir).glob("day-*.json"))


def day_entries(state_dir: Path, now: datetime, lookback_days: int) -> list[dict]:
    """Entries of the inbox's `day-*.json` files from the last `lookback_days`."""
    oldest = DayLog(state_dir, now - timedelta(days=lookback_days)).path.name
    out: list[dict] = []
    for path in sorted(Path(state_dir).glob("day-*.json")):
        if path.name < oldest:
            continue
        data = _read_json(path, {})
        entries = data.get("entries") if isinstance(data, dict) else None
        for entry in (entries or {}).values():
            if isinstance(entry, dict) and entry.get("item_key"):
                out.append(entry)
    return out


@dataclass(frozen=True)
class Meeting:
    id: str  # "meeting:<folder name>"
    title: str
    date: str
    #: The summary's section text. Held in memory only.
    text: str


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def _inside(root: Path, path: Path) -> Optional[Path]:
    """`path` resolved, or None when it leads out of `root` (a symlink, say)."""
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    return real if real.is_relative_to(root) else None


def _load_json(root: Path, path: Path) -> Any:
    real = _inside(root, path)
    if real is None or not real.is_file() or real.stat().st_size > MAX_MEETING_BYTES:
        return None
    try:
        return json.loads(real.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def read_meetings(meetings_dir: str | Path) -> list[Meeting]:
    """The meetings in this node's own folder that have a summary. A folder
    without a readable one is left out, so it is looked at again next run.
    Nothing outside the folder is opened."""
    try:
        root = Path(meetings_dir).expanduser().resolve(strict=True)
        folders = sorted(root.iterdir())
    except OSError:
        raise TopicError("meetings_dir is not a readable folder") from None
    out: list[Meeting] = []
    for folder in folders:
        real = _inside(root, folder)
        if real is None or not real.is_dir():
            continue
        meta, summary = (_load_json(root, real / name) for name in MEETING_FILES)
        if not isinstance(meta, Mapping) or summary is None:
            continue
        text = "\n".join(s.strip() for s in _strings(summary) if s.strip())
        if not text:
            continue
        title = next((meta[k] for k in TITLE_KEYS if isinstance(meta.get(k), str) and meta[k].strip()), "")
        stamp = next((parse_ts(str(meta[k])) for k in DATE_KEYS if meta.get(k) and parse_ts(str(meta[k]))), None)
        stamp = stamp or datetime.fromtimestamp(real.stat().st_mtime, tz=timezone.utc)
        name = re.sub(r"[^A-Za-z0-9._-]", "-", folder.name)[:120]
        out.append(Meeting(
            id=f"meeting:{name}", title=_clean(title or folder.name, 120).replace("|", "/"),
            date=stamp.strftime("%Y-%m-%d"), text=text,
        ))
    return out


# -- finding a topic for a question ------------------------------------------------

_STOP = frozenset("""about after again against also been before being between could does doing done
from have having here into just latest more most news only other over said should since some status
such than that their them then there these they this those through today under update updates very
was were what when where which while will with would your there's what's""".split())


def question_words(question: str) -> list[str]:
    """The words of a question that could name what it is about."""
    words = re.findall(r"[\w-]+", question.lower())
    return list(dict.fromkeys(w for w in words if len(w) >= 3 and w not in _STOP
                              and w not in ("the", "and", "are", "any", "did", "for", "how", "who",
                                            "why", "our", "you", "can", "has", "its", "not", "now")))


def match_question(listed: list[Topic], question: str) -> Optional[Topic]:
    """The topic whose title, terms or ticket keys the question names, or None."""
    def score(t: Topic) -> int:
        named = [t.title, t.slug.replace("-", " "), *t.terms]
        hits = sum(1 for n in set(map(str.lower, named))
                   if re.search(rf"(?<!\w){re.escape(n)}(?!\w)", question, re.IGNORECASE))
        return hits + len(t.tickets_in(question))

    best = max(listed, key=score, default=None)
    return best if best is not None and score(best) else None


# -- state --------------------------------------------------------------------------


class TopicState:
    """One topic's files under `<node>/topics/`."""

    def __init__(self, root: Path, slug: str) -> None:
        self.dir = Path(root) / STATE_DIR
        self.seen_path = self.dir / f"{slug}.seen.json"
        self.inflight_path = self.dir / f"{slug}.inflight.json"
        self.lock_path = self.dir / f"{slug}.lock"
        self.refusal_path = self.dir / f"{slug}.refusal.json"

    def refusal(self) -> Optional[dict]:
        """The revision last refused or lost, until one is published: {state, code,
        count (the same one in a row), at}."""
        data = _read_json(self.refusal_path, None)
        return data if isinstance(data, dict) else None

    def note_refusal(self, what: str, code: str, at: str) -> None:
        before = self.refusal() or {}
        same = (before.get("state"), before.get("code")) == (what, code)
        _atomic_write(self.refusal_path, json.dumps(
            {"state": what, "code": code, "count": before.get("count", 0) + 1 if same else 1, "at": at},
            sort_keys=True))

    def clear_refusal(self) -> None:
        self.refusal_path.unlink(missing_ok=True)

    def seen(self) -> set[str]:
        data = _read_json(self.seen_path, [])
        return set(data) if isinstance(data, list) else set()

    def mark_seen(self, keys: Iterable[str]) -> None:
        _atomic_write(self.seen_path, json.dumps(sorted(self.seen() | set(keys)), indent=1))

    def inflight(self) -> Optional[dict]:
        data = _read_json(self.inflight_path, None)
        return data if isinstance(data, dict) else None

    def hold(self, record: Mapping[str, Any]) -> None:
        _atomic_write(self.inflight_path, json.dumps(dict(record), indent=1, sort_keys=True))

    def release(self) -> None:
        self.inflight_path.unlink(missing_ok=True)


def _jsonl(path: Path) -> list[dict]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return []
    out = []
    for chunk in raw.split(b"\n"):
        try:
            row = json.loads(chunk)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def reconcile(state: TopicState, outbox_path: Path) -> tuple[str, str]:
    """Settle the revision in flight against the drainer's receipts, which sit
    beside the outbox. Returns (state, reason):

    `none` nothing was in flight; `published` its inputs are now seen;
    `pending` not answered yet (queued, or retryable: the drainer keeps the
    line), so no second revision is pushed; `refused` or `lost` the revision is
    dropped and its inputs stay unseen for the next run.
    """
    held = state.inflight()
    if held is None:
        return "none", ""
    line_id = held.get("line_id")
    # Outbox BEFORE receipts: the drainer writes a receipt before it removes the
    # line, so a line gone here has its receipt below unless it was truly lost.
    queued = any(r.get("line_id") == line_id for r in _jsonl(Path(outbox_path)))
    mine = [r for r in _jsonl(Path(outbox_path).parent / "receipts.jsonl") if r.get("line_id") == line_id]
    final = next((r for r in reversed(mine) if r.get("state") in ("published", "refused")), None)
    if final and final["state"] == "published":
        state.mark_seen(held.get("inputs") or [])
        state.release()
        state.clear_refusal()
        return "published", ""
    if final:
        state.release()
        code = str(final.get("code") or "refused")
        state.note_refusal("refused", code, str(held.get("pushed_at") or ""))
        return "refused", code
    if queued:
        reason = "retryable" if mine else "queued"
        state.hold({**held, "reason": reason})
        return "pending", reason
    # No line and no answer: quarantined, or the receipt has rolled off.
    state.release()
    state.note_refusal("lost", "no_receipt", str(held.get("pushed_at") or ""))
    return "lost", "no_receipt"


def utc_day(ts: str, fallback: datetime) -> str:
    stamp = parse_ts(ts) or fallback
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%d")
