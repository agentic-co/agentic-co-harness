"""Hourly inbox brief writer.

Appends one section per run to ``brief-YYYY-MM-DD.md``. Every run writes a
heartbeat line, including empty runs, so a quiet inbox is distinguishable from
a dead job. Feed failures render as a loud notice rather than an empty hour.

Retention: raw message text is never a field here. Entries carry only a short
caller-supplied paraphrase. Callers may pass ``source_texts`` purely as a
*check* argument; a summary sharing a verbatim run of ``VERBATIM_LIMIT`` or more
words with it is refused, and the source text is never written anywhere.
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal, Mapping

Label = Literal["needs_reply", "fyi", "knowledge", "noise", "unclassified"]

VERBATIM_LIMIT = 8
MAX_SUMMARY_CHARS = 280
_QUOTE_CHARS = '"“”„«»`'
_WORD = re.compile(r"[\w']+", re.UNICODE)


class VerbatimLeakError(ValueError):
    """A summary reproduces a long verbatim span of its source text."""


@dataclass(frozen=True)
class BriefEntry:
    item_key: str
    label: Label
    reason: str
    floor: bool
    source: str
    container: str
    container_kind: str
    author: str
    ts: str
    permalink: str
    retention: str
    summary: str
    author_name: str = ""
    thread_ts: str = ""
    addressed: bool = False  # a DM or an explicit mention of the user
    urgent: bool = False
    code: dict | None = None  # code-host facts (inbox.codehost)

    @property
    def who(self) -> str:
        return _clean(self.author_name or self.author, 80) or "unknown"


def _words(text: str) -> list[str]:
    return [w.lower() for w in _WORD.findall(text)]


def shares_verbatim_span(summary: str, source_text: str, n: int = VERBATIM_LIMIT) -> bool:
    """True if ``summary`` has ``n`` consecutive words also consecutive in source."""
    s, t = _words(summary), _words(source_text)
    if len(s) < n or len(t) < n:
        return False
    grams = {tuple(t[i : i + n]) for i in range(len(t) - n + 1)}
    return any(tuple(s[i : i + n]) in grams for i in range(len(s) - n + 1))


def _clean(text: str, limit: int = MAX_SUMMARY_CHARS) -> str:
    out = " ".join(text.translate({ord(c): None for c in _QUOTE_CHARS}).split())
    return out if len(out) <= limit else out[: limit - 1].rstrip() + "…"


def parse_ts(ts: str) -> datetime | None:
    """Parse an epoch-style (``1700000000.0001``) or ISO-8601 timestamp."""
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        pass
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def format_age(ts: str, now: datetime) -> str:
    dt = parse_ts(ts)
    if dt is None:
        return "age unknown"
    secs = max(0, int((now - dt).total_seconds()))
    if secs < 3600:
        return f"{secs // 60}m"
    if secs < 86400:
        return f"{secs // 3600}h"
    return f"{secs // 86400}d"


def atomic_append(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(existing + text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def is_missed(e: BriefEntry) -> bool:
    """Addressed to the user (DM or mention) but not labelled as needing a reply.

    Keyword-only and tracked-thread floor hits that the labeller called fyi or
    noise are not "missed": they were never addressed to the user."""
    return e.floor and e.addressed and e.label not in ("needs_reply", "unclassified")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class BriefWriter:
    def __init__(self, directory: Path | str, clock: Callable[[], datetime] = _utcnow) -> None:
        self.dir = Path(directory)
        self._clock = clock

    def path_for(self, now: datetime | None = None) -> Path:
        return self.dir / f"brief-{(now or self._clock()).strftime('%Y-%m-%d')}.md"

    # -- public -----------------------------------------------------------
    def write_run(
        self,
        entries: list[BriefEntry],
        containers_checked: int,
        source_texts: Mapping[str, str] | None = None,
    ) -> Path:
        """Append one run section. Raises VerbatimLeakError before writing anything."""
        now = self._clock()
        sources = source_texts or {}
        lines_for: dict[str, str] = {}
        for e in entries:
            summary = _clean(e.summary)
            src = sources.get(e.item_key)
            if src is not None and shares_verbatim_span(summary, src):
                raise VerbatimLeakError(
                    f"summary for {e.item_key} repeats >= {VERBATIM_LIMIT} consecutive "
                    "words of the source text; paraphrase it"
                )
            lines_for[e.item_key] = summary

        def pick(pred: Callable[[BriefEntry], bool]) -> list[BriefEntry]:
            return [e for e in entries if pred(e)]

        needs = pick(lambda e: e.label == "needs_reply")
        missed = pick(is_missed)
        know = pick(lambda e: e.label == "knowledge" and not is_missed(e))
        unc = pick(lambda e: e.label == "unclassified")

        out = [f"## Run {now.strftime('%H:%M')} UTC\n\n"]

        def section(title: str, items: list[BriefEntry]) -> None:
            if not items:
                return
            out.append(f"### {title}\n")
            for e in items:
                link = f" {e.permalink}" if e.permalink else ""
                where = f" ({e.container_kind})" if e.source.split(":")[0] in ("slack", "teams") else ""
                out.append(
                    f"- {e.who}{where}, {format_age(e.ts, now)} old: "
                    f"{lines_for[e.item_key]}{link}\n"
                )
            out.append("\n")

        section("Needs your reply", needs)
        section("Missed", missed)
        section("Knowledge notes", know)
        section("Unclassified — check manually", unc)
        out.append(
            f"Heartbeat: {now.strftime('%H:%M')} UTC, "
            f"{containers_checked} containers checked, {len(entries)} items\n\n"
        )
        path = self.path_for(now)
        atomic_append(path, "".join(out))
        return path

    def write_failure(self, reason: str, containers_checked: int = 0) -> Path:
        """Append a loud failure notice. An empty hour must never look like quiet."""
        now = self._clock()
        text = (
            f"## Run {now.strftime('%H:%M')} UTC\n\n"
            f"### !!! FEED FAILED: {_clean(reason, 300)} !!!\n"
            "This hour was NOT checked. Do not read the absence of items as a quiet inbox.\n\n"
            f"Heartbeat: {now.strftime('%H:%M')} UTC, "
            f"{containers_checked} containers checked, 0 items, FAILED\n\n"
        )
        path = self.path_for(now)
        atomic_append(path, text)
        return path
