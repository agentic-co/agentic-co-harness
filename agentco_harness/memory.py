"""Shared memory, runtime side: write through the outbox, read from the hub.

The hub's shared memory is experimental and off by default (its `AGENTCO_MEMORY`
switch); a plane without it answers `memory_disabled`. This module adds nothing
the hub does not already decide.

WRITE  One outbox line, verb `memory_create`, the body of the hub's
       `POST /memory` verbatim. `Outbox.push` owns the gates: the `knowledge`
       verb class (off until the owner enables it) and the clean room, both
       before anything touches disk. The drainer's signature is the author, so
       a payload that names one is refused. `provenance` is REQUIRED, exactly
       `{kind, ref}`, a pointer to the bead or run the item came from, never
       content. The hub applies label, clearance and layer rules; this module
       does not guess at them.

READ   `GET /memory/search` through the signed client. The hub walls first and
       matches second, so a result is only what this credential may read.
       A harness cleared for more than one owner must keep one partition per
       owner (hub ADR 0006 s2); that is the caller's to enforce, and this
       module hands items back without merging them.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

from agentco_harness.hub_client import HubClient
from agentco_harness.outbox import MEMORY_CREATE_KEYS, Outbox, OutboxRefused, PushResult
from agentco_harness.proposals import MAX_REF, ProposalInvalid, _provenance, _text

CODE_MEMORY_INVALID = "memory_invalid"

#: A body is prose, not a document: generous against the title, small against
#: the outbox's own line limit (which is the real bound).
MAX_BODY = 8 * 1024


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
            "title": _text(title, "title", MAX_REF),
            "body": _text(body, "body", MAX_BODY),
            "provenance": _provenance(provenance),
        }
    except ProposalInvalid as e:
        raise MemoryInvalid(e.args[0].split(": ", 1)[-1]) from None
    optional = {"kind": kind, "tags": list(tags) if tags is not None else None,
                "applies_to": applies_to, "space": space}
    payload.update({k: v for k, v in optional.items() if v is not None})
    assert set(payload) <= set(MEMORY_CREATE_KEYS)
    return outbox.push("memory_create", payload, agent_label=agent_label, attempt_id=attempt_id)


def search(client: HubClient, q: str, *, cold: bool = False) -> list[dict]:
    """The items matching `q` that this credential is cleared for, as the hub
    returns them. Raises `HubRefusal` (`memory_disabled` when the hub has memory
    off) or `HubUnreachable`; it never falls back to a local copy."""
    if not isinstance(q, str) or not q.strip():
        raise MemoryInvalid("q must be a non-empty search string")
    return list(client.memory_search(q.strip(), cold=cold).get("items") or [])
