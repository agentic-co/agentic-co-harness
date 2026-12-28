"""What a code-host item is about (GitHub, Azure DevOps), beyond "somebody wrote something".

The adapters attach these facts to an ``InboxItem`` (``item.code``); they travel with the brief
entry and the open loop to the owed work item. Every value is decided by code from the raw rows,
never by the model. The only free text is the pull request's title, truncated.
"""

from __future__ import annotations

import hashlib
from typing import Any

CODE_HOSTS = ("github", "ado")

REASONS = {
    "review_request": "your review was requested",
    "assigned": "it is assigned to you",
    "mention": "you were mentioned",
    "review_comment": "review comment on your pull request",
    "checks_failing": "checks are failing on your pull request",
}
TITLE_CAP = 120


def item_id(dedupe_key: str) -> str:
    """One message, whichever filter returned it."""
    return hashlib.sha256(dedupe_key.encode()).hexdigest()[:24]


def thread_counts(threads: list[tuple[bool, list[str]]]) -> dict[str, Any] | None:
    """``(resolved, comment links)`` per review thread -> counts and the links that are closed."""
    if not threads:
        return None
    done = [links for resolved, links in threads if resolved]
    return {"open": len(threads) - len(done), "resolved": len(done),
            "closed": [u for links in done for u in links][:200]}


def facts(*, repo: str, number: int, kind: str, reason: str = "", who: str = "",
          title: Any = "", **extra: Any) -> dict[str, Any]:
    """``kind`` is ``pr``, ``issue`` or ``workitem``; ``reason`` a key of :data:`REASONS`."""
    title = " ".join(str(title or "").split())[:TITLE_CAP]
    out = {"repo": repo, "number": number, "kind": kind, "reason": reason, "who": who[:80], "title": title}
    out.update({k: v for k, v in extra.items() if v not in (None, "")})
    return out
