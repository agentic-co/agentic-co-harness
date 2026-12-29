"""Shared memory, runtime side: write through the outbox, read from the hub.

The hub's shared memory is experimental and off by default (its `AGENTCO_MEMORY`
switch); a plane without it answers `memory_disabled`. This module adds nothing
the hub does not already decide.

REVISE One outbox line, verb `memory_revise`: `item_id`, `expected_version` and
       the changed fields. Same gates as `memory_create`. The hub refuses a
       stale version; nothing here overwrites.

WRITE  One outbox line, verb `memory_create`, the body of the hub's
       `POST /memory` verbatim. `Outbox.push` owns the gates: the `knowledge`
       verb class (off until the owner enables it) and the clean room, both
       before anything touches disk. The drainer's signature is the author, so
       a payload that names one is refused. `provenance` is REQUIRED, exactly
       `{kind, ref}`, a pointer to the bead or run the item came from, never
       content. The hub applies label, clearance and layer rules; this module
       does not guess at them.

READ   `GET /memory/search`, `/memory/{id}` and `/memory/{id}/history` through the signed client. The hub walls first and
       matches second, so a result is only what this credential may read.
       A harness cleared for more than one owner must keep one partition per
       owner (hub ADR 0006 s2); that is the caller's to enforce, and this
       module hands items back without merging them.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

from agentco_harness.hub_client import HubClient
from agentco_harness.outbox import (
    MEMORY_CREATE_KEYS,
    MEMORY_REVISE_KEYS,
    Outbox,
    OutboxRefused,
    PushResult,
)
from agentco_harness.proposals import MAX_KIND, MAX_REF, ProposalInvalid, _provenance, _text

CODE_MEMORY_INVALID = "memory_invalid"

# The hub's own field limits, in characters. The outbox's 64 KiB line limit is
# the outer bound and is in bytes, so a long non-ASCII body can hit it first.
MAX_TITLE = 200
MAX_BODY = 20_000
MAX_TAGS = 20
MAX_TAG = 64


class MemoryInvalid(OutboxRefused, ValueError):
    """A memory item that is malformed. Refused before the outbox sees it."""

    def __init__(self, message: str):
        OutboxRefused.__init__(self, CODE_MEMORY_INVALID, message)


def remember(
    outbox: Outbox,
    *,
    label: Mapping[str, str],
    layer: str,
    title: str,
    body: str,
    provenance: Mapping[str, str],
    kind: Optional[str] = None,
    tags: Optional[Sequence[str]] = None,
    applies_to: Optional[Any] = None,
    space: Optional[str] = None,
    agent_label: Optional[str] = None,
    attempt_id: Optional[str] = None,
) -> PushResult:
    """Push one `memory_create` line. Raises `MemoryInvalid` for a malformed
    item, `OutboxRefused` if the knowledge class is off, and the clean room's
    refusals; in every refusal nothing is written."""
    if not isinstance(label, Mapping) or not label:
        raise MemoryInvalid("label must be the owner label object, e.g. {owner, level}")
    try:
        payload: dict[str, Any] = {
            "label": dict(label),
            "layer": _text(layer, "layer", MAX_REF),
            "title": _text(title, "title", MAX_TITLE),
            "body": _text(body, "body", MAX_BODY),
            "provenance": _provenance(provenance),
        }
        if tags is not None:
            tags = _tags(tags)
    except ProposalInvalid as e:
        raise MemoryInvalid(e.args[0].split(": ", 1)[-1]) from None
    optional = {"kind": kind, "tags": tags,
                "applies_to": applies_to, "space": space}
    payload.update({k: v for k, v in optional.items() if v is not None})
    assert set(payload) <= set(MEMORY_CREATE_KEYS)
    return outbox.push("memory_create", payload, agent_label=agent_label, attempt_id=attempt_id)


def revise(
    outbox: Outbox,
    *,
    item_id: str,
    expected_version: int,
    title: Optional[str] = None,
    body: Optional[str] = None,
    kind: Optional[str] = None,
    tags: Optional[Sequence[str]] = None,
    applies_to: Optional[Any] = None,
    provenance: Optional[Mapping[str, str]] = None,
    agent_label: Optional[str] = None,
    attempt_id: Optional[str] = None,
) -> PushResult:
    """Push one `memory_revise` line. A field left as None is not changed.
    Refusals are those of `remember`, and in every one nothing is written."""
    item_id = _item_id(item_id)
    if not isinstance(expected_version, int) or isinstance(expected_version, bool) or expected_version < 1:
        raise MemoryInvalid("expected_version must be a positive integer, the version the item was read at")
    payload: dict[str, Any] = {"item_id": item_id, "expected_version": expected_version}
    try:
        if title is not None:
            payload["title"] = _text(title, "title", MAX_TITLE)
        if body is not None:
            payload["body"] = _text(body, "body", MAX_BODY)
        if kind is not None:
            payload["kind"] = _text(kind, "kind", MAX_KIND)
        if tags is not None:
            payload["tags"] = _tags(tags)
        if applies_to is not None:
            payload["applies_to"] = applies_to
        if provenance is not None:
            payload["provenance"] = _provenance(provenance)
    except ProposalInvalid as e:
        raise MemoryInvalid(e.args[0].split(": ", 1)[-1]) from None
    if len(payload) == 2:
        raise MemoryInvalid("nothing to revise; give at least one field")
    assert set(payload) <= set(MEMORY_REVISE_KEYS)
    return outbox.push("memory_revise", payload, agent_label=agent_label, attempt_id=attempt_id)


def _tags(tags: Any) -> list[str]:
    if isinstance(tags, str) or len(tags) > MAX_TAGS:
        raise MemoryInvalid(f"tags must be a list of at most {MAX_TAGS} strings")
    return [_text(t, "a tag", MAX_TAG) for t in tags]


def _item_id(item_id: Any) -> str:
    """An id that is safe to put in a path."""
    if (not isinstance(item_id, str) or not item_id.strip() or item_id.strip() in (".", "..")
            or any(c in item_id.strip() for c in "/?# ")):
        raise MemoryInvalid("item_id must be a memory item id, e.g. mem-0123abcd")
    return item_id.strip()


def get(client: HubClient, item_id: str) -> dict:
    """One item as the hub returns it. Raises `HubRefusal` or `HubUnreachable`;
    never a local copy."""
    return dict(client.memory_get(_item_id(item_id)).get("item") or {})


def history(client: HubClient, item_id: str) -> list[dict]:
    """The item's audit rows as the hub returns them. Raises as `get` does."""
    return list(client.memory_history(_item_id(item_id)).get("history") or [])


def search(client: HubClient, q: str, *, cold: bool = False) -> list[dict]:
    """The items matching `q` that this credential is cleared for, as the hub
    returns them. Raises `HubRefusal` (`memory_disabled` when the hub has memory
    off) or `HubUnreachable`; it never falls back to a local copy."""
    if not isinstance(q, str) or not q.strip():
        raise MemoryInvalid("q must be a non-empty search string")
    return list(client.memory_search(q.strip(), cold=cold).get("items") or [])
