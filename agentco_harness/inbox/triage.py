"""Inbox triage: classify items with a recall-biased two-stage pipeline.

Message text is untrusted input. The classifier is a pure function plus an
injected ``labeller`` that receives text only (no tools, no capabilities) and
whose output is schema-validated. Nothing in the text can cause an action: the
only effect of a label is the label itself.

Stage 1 (``floor_reason``) is a deterministic recall floor. Floor items are
always surfaced and the labeller can never demote them to ``noise``.
Stage 2 (``triage``) asks the labeller for a label per item. Anything invalid,
missing, or failed is ``unclassified`` (or ``needs_reply`` for DMs/mentions) --
never silently ``noise``. Missing a request addressed to the principal is the
costly failure; extra surfaced items are cheap.

Results carry metadata and a short reason only, never message text.
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

from ..egress import check_egress
from .codehost import CODE_HOSTS
from .model import InboxItem

LABELS = ("needs_reply", "fyi", "knowledge", "noise", "unclassified")
_VALID = frozenset(LABELS)
LABELLER_FAILED = "labeller failed — check manually"
DEFAULT_BATCH_SIZE = 20

Labeller = Callable[[list[dict[str, str]]], Sequence[dict[str, Any]]]


@dataclass(frozen=True)
class TriageConfig:
    me: str
    keywords: tuple[str, ...] = ()
    tracked_threads: frozenset[str] = frozenset()
    batch_size: int = DEFAULT_BATCH_SIZE


@dataclass(frozen=True)
class TriageResult:
    item_key: str
    label: str
    reason: str
    floor: bool
    permalink: str = field(default="", compare=False)
    #: needs_reply because the source says so (a review request), not the labeller: owed, not urgent.
    forced: bool = field(default=False, compare=False)


def item_key(item: InboxItem) -> str:
    """Stable key from metadata only (never from text)."""
    if item.item_id:
        return "\x1f".join((item.source, "id", item.item_id))
    return "\x1f".join((item.source, item.container_id, item.ts))


def _keyword_hit(text: str, keywords: Iterable[str]) -> str | None:
    for kw in keywords:
        if kw and re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", text, re.IGNORECASE):
            return kw
    return None


def floor_reason(item: InboxItem, config: TriageConfig) -> str | None:
    """Why this item must always be surfaced, or None. Deterministic."""
    if item.container_kind == "dm" and item.author != config.me:
        return "dm"
    if item.addressed_to_me:
        return item.addressed_reason or "mention"
    if item.container_kind == "thread" and item.container_id in config.tracked_threads:
        return "tracked_thread"
    if _keyword_hit(item.text, config.keywords) is not None:
        return "keyword"
    return None


def _validate(raw: Any, wanted: set[str]) -> dict[str, tuple[str, str]] | None:
    """Return key -> (label, reason) for valid rows; None if wholly unusable."""
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        return None
    out: dict[str, tuple[str, str]] = {}
    for row in raw:
        if not isinstance(row, dict):
            continue
        key, label = row.get("key"), row.get("label")
        if not isinstance(key, str) or key not in wanted or key in out:
            continue
        if not isinstance(label, str) or label not in _VALID:
            continue
        reason = row.get("reason")
        out[key] = (label, reason if isinstance(reason, str) else "")
    # Zero usable rows for a non-empty batch is a failed labeller, not a verdict.
    return out or None


_FLOOR_WORDS = {
    "dm": "Direct message to you",
    "mention": "Mentions you",
    "review_comment": "Review comment on your PR",
    "tracked_thread": "New reply in a thread you owe",
    "keyword": "Matches one of your keywords",
}


def floor_text(floor: str) -> str:
    """Human wording for a floor reason (never internal codes in the brief)."""
    return _FLOOR_WORDS.get(floor, "Addressed to you")


def _fallback(item: InboxItem, floor: str | None) -> tuple[str, str]:
    if floor in ("dm", "mention", "review_comment"):
        return "needs_reply", f"{floor_text(floor)}; no summary, open the link"
    return "unclassified", "labeller output invalid"


def _classify_batch(
    batch: list[InboxItem], keys: list[str], floors: list[str | None], labeller: Labeller
) -> list[TriageResult]:
    payload = [
        {"key": k, "text": it.text, "container_kind": it.container_kind}
        for k, it in zip(keys, batch)
    ]
    try:
        valid = _validate(labeller(payload), set(keys))
    except Exception:
        valid = None
    results: list[TriageResult] = []
    for k, it, fl in zip(keys, batch, floors):
        if valid is None:
            label, reason = "unclassified", LABELLER_FAILED
        elif k in valid:
            label, reason = valid[k]
            if fl and label == "noise":
                # The floor wins over the label, but the paraphrase is still the summary.
                label, reason = "needs_reply", reason or floor_text(fl)
        elif fl:
            label, reason = _fallback(it, fl)
        else:
            label, reason = _fallback(it, None)
        # A review request, assignment or mention on a code host is a fact, not a judgement.
        forced = it.source in CODE_HOSTS and it.addressed_to_me and label != "needs_reply"
        if forced:
            label = "needs_reply"
            if valid is None or k not in valid:
                reason = f"{floor_text(fl or 'mention')}; no summary, open the link"
        results.append(TriageResult(k, label, reason, fl is not None, it.permalink, forced))
    return results


def triage(
    items: Sequence[InboxItem],
    config: TriageConfig,
    labeller: Labeller,
    *,
    agent: str,
    routes: dict | None = None,
    routes_path: str | None = None,
    store_dir: str | None = None,
    supervised: bool = False,
) -> list[TriageResult]:
    """Classify ``items``. Raises the egress refusal if ``agent`` may not see
    CONFIDENTIAL data; there is no fallback to another route."""
    check_egress(
        agent,
        {"data_class": "CONFIDENTIAL"},
        routes=routes,
        routes_path=routes_path,
        store_dir=store_dir,
        supervised=supervised,
    )
    size = max(1, config.batch_size)
    keys = [item_key(i) for i in items]
    floors = [floor_reason(i, config) for i in items]
    results: list[TriageResult] = []
    for s in range(0, len(items), size):
        results += _classify_batch(
            list(items[s : s + size]), keys[s : s + size], floors[s : s + size], labeller
        )
    return results


def sample_noise(
    results: Sequence[TriageResult], n: int = 10, rng: random.Random | None = None
) -> list[dict[str, str]]:
    """Random noise verdicts as permalink + verdict only, for retro spot-checks."""
    noise = [r for r in results if r.label == "noise"]
    rng = rng or random.Random()
    picked = rng.sample(noise, min(n, len(noise)))
    return [{"permalink": r.permalink, "verdict": r.label} for r in picked]
