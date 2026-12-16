"""Vault access: dedupe by source_url / item_id, and create-only note writes.

The vault is only ever READ and GROWN. There is no code path here that opens an
existing file for writing, renames, moves or deletes: ``write_new`` uses
exclusive creation (``O_EXCL``) and returns None if the name is taken.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import yaml

_FM = re.compile(r"\A---\n(.*?)\n---\n?", re.S)


def read_frontmatter(path: Path) -> dict:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            head = f.read(8192)
    except OSError:
        return {}
    m = _FM.match(head)
    if not m:
        return {}
    try:
        data = yaml.safe_load(m.group(1))
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def norm_url(u: str) -> str:
    u = (u or "").strip().lower().split("#", 1)[0]
    u = re.sub(r"[?&](utm_[a-z]+|fbclid|gclid|ref)=[^&]*", "", u)
    return u.rstrip("/?&")


@dataclass
class VaultIndex:
    """Which source URLs / item ids already have a note, across the feeds tree."""

    urls: set[str] = field(default_factory=set)
    item_ids: set[str] = field(default_factory=set)

    @classmethod
    def scan(cls, root: Path) -> "VaultIndex":
        idx = cls()
        if not root.is_dir():
            return idx
        for p in root.rglob("*.md"):
            fm = read_frontmatter(p)
            for k in ("source_url", "url"):
                if isinstance(fm.get(k), str):
                    idx.urls.add(norm_url(fm[k]))
            # the older pipeline stores the feed address in `source` and the entry id in `item_id`
            if isinstance(fm.get("item_id"), str):
                idx.item_ids.add(fm["item_id"])
                if fm["item_id"].startswith("http"):
                    idx.urls.add(norm_url(fm["item_id"]))
        return idx

    def seen(self, url: str, item_id: str = "") -> bool:
        return norm_url(url) in self.urls or (bool(item_id) and item_id in self.item_ids)

    def add(self, url: str, item_id: str = "") -> None:
        self.urls.add(norm_url(url))
        if item_id:
            self.item_ids.add(item_id)


def slugify(s: str, limit: int = 70) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return (s[:limit].rstrip("-")) or "untitled"


def render_note(meta: dict, body: str) -> str:
    fm = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, default_flow_style=False).strip()
    return f"---\n{fm}\n---\n\n{body.rstrip()}\n"


def write_new(directory: Path, base_name: str, content: str) -> Path | None:
    """Create ``directory/base_name.md`` (suffix -2, -3 on collision with a
    DIFFERENT file is NOT done: a taken name means skip, never overwrite)."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{base_name}.md"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return None
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)
    return path


def note_name(published: str, title: str, now: datetime) -> str:
    return f"{published or now.strftime('%Y-%m-%d')}-{slugify(title)}"
