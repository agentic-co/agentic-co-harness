"""Vendor-neutral inbox triage primitives (model, watermarks, adapter registry)."""

from .model import Container, InboxAdapter, InboxItem
from .registry import get_inbox_adapter, register_inbox_adapter
from .watermark import WatermarkStore

__all__ = [
    "Container",
    "InboxAdapter",
    "InboxItem",
    "WatermarkStore",
    "get_inbox_adapter",
    "register_inbox_adapter",
]
