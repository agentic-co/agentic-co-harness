"""Inbox data model.

Message text is untrusted and may be confidential. ``InboxItem.text`` is held
in memory only: it is not a dataclass field, so ``repr``, ``asdict``, ``==``,
``hash`` and ``to_record()`` can never include it. Callers that need the text
must read ``item.text`` explicitly and decide where it goes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

ContainerKind = Literal["dm", "group", "channel", "thread"]
Retention = Literal["strict", "standard"]


@dataclass(frozen=True)
class Container:
    """A place messages live (a DM, channel, group, or thread)."""

    id: str
    kind: ContainerKind
    name: str = ""


@dataclass(frozen=True, init=False)
class InboxItem:
    """One message. ``author`` is the stable account id (own-item and loop
    matching use it); ``author_name`` is a display name for humans, if known.
    ``thread_ts`` is the thread the item belongs to (empty for a top-level item).
    ``addressed_reason`` is a short code for why ``addressed_to_me`` is true when it
    is not a plain mention (e.g. ``review_comment``); never message text.
    ``item_id`` is the message's own identity where the source has one (a hash, so it is
    safe in keys and pings); without it, ``(container_id, ts)`` identifies the item."""

    source: str
    container_id: str
    container_kind: ContainerKind
    author: str
    ts: str
    permalink: str
    addressed_to_me: bool
    retention: Retention
    author_name: str
    thread_ts: str
    addressed_reason: str
    item_id: str

    def __init__(
        self,
        *,
        source: str,
        container_id: str,
        container_kind: ContainerKind,
        author: str,
        ts: str,
        permalink: str = "",
        addressed_to_me: bool = False,
        retention: Retention = "strict",
        text: str = "",
        author_name: str = "",
        thread_ts: str = "",
        addressed_reason: str = "",
        code: dict[str, Any] | None = None,
        item_id: str = "",
    ) -> None:
        for name, value in (
            ("source", source),
            ("container_id", container_id),
            ("container_kind", container_kind),
            ("author", author),
            ("ts", ts),
            ("permalink", permalink),
            ("addressed_to_me", addressed_to_me),
            ("retention", retention),
            ("author_name", author_name),
            ("thread_ts", thread_ts),
            ("addressed_reason", addressed_reason),
            ("item_id", item_id),
        ):
            object.__setattr__(self, name, value)
        # Deliberately outside dataclass fields; see module docstring.
        object.__setattr__(self, "_text", text)
        object.__setattr__(self, "_code", code)

    @property
    def text(self) -> str:
        return self._text  # type: ignore[attr-defined]

    @property
    def code(self) -> dict[str, Any] | None:
        """Code-host facts (``inbox.codehost``), or None. Holds a title, so it is kept out of
        ``repr`` and ``to_record()`` like the text."""
        return self._code  # type: ignore[attr-defined]

    def to_record(self) -> dict[str, Any]:
        """Serializable metadata only. Never contains message text."""
        return {
            "source": self.source,
            "container_id": self.container_id,
            "container_kind": self.container_kind,
            "author": self.author,
            "ts": self.ts,
            "permalink": self.permalink,
            "addressed_to_me": self.addressed_to_me,
            "retention": self.retention,
            "author_name": self.author_name,
            "thread_ts": self.thread_ts,
            "addressed_reason": self.addressed_reason,
            "item_id": self.item_id,
        }


@runtime_checkable
class InboxAdapter(Protocol):
    def identity(self) -> str:
        """Who 'me' is on this source (used to compute addressed_to_me)."""
        ...

    def containers(self, allowlist: list[str]) -> list[Container]:
        """Containers to read, restricted to the allowlist."""
        ...

    def fetch(
        self, container: Container, cursor: str | None
    ) -> tuple[list[InboxItem], str | None]:
        """Items newer than ``cursor`` and the next cursor. Read-only."""
        ...
