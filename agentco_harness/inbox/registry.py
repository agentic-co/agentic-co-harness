"""Inbox adapter registry.

Deliberately separate from ``register_source_factory``: that seam creates one
bead per message and writes the message text verbatim to ``tasks.jsonl``. The
inbox package exists to avoid exactly that, since message text is untrusted
and confidential. Do not reuse or merge the two.
"""

from __future__ import annotations

from typing import Callable

_ADAPTERS: dict[str, Callable[..., object]] = {}


def register_inbox_adapter(name: str, factory: Callable[..., object]) -> None:
    if name in _ADAPTERS:
        raise ValueError(f"inbox adapter already registered: {name!r}")
    _ADAPTERS[name] = factory


def get_inbox_adapter(name: str) -> Callable[..., object]:
    try:
        return _ADAPTERS[name]
    except KeyError:
        raise KeyError(f"no inbox adapter registered: {name!r}") from None
