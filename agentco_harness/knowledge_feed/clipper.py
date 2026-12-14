"""Web-clipper drop folder reader. Originals are never touched.

A clipping is "done" when its content hash is in the ledger, so the folder can
stay a plain archive. (The older pipeline moved originals to .trash; this one
deliberately does not.)
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from .sanitize import clean_text
from .vault import _FM, read_frontmatter


@dataclass
class Clipping:
    path: Path
    rel: str  # vault-relative, no extension: usable as a wikilink target
    digest: str
    title: str
    source_url: str
    author: str
    published: str
    body: str


def _scalar(v) -> str:
    if isinstance(v, list):
        v = v[0] if v else ""
    return str(v or "").strip().strip('"')


def _date(v) -> str:
    m = re.match(r"\d{4}-\d{2}-\d{2}", _scalar(v))
    return m.group(0) if m else ""


def read_clipping(vault: Path, path: Path) -> Clipping:
    raw = path.read_text(encoding="utf-8", errors="replace")
    fm = read_frontmatter(path)
    m = _FM.match(raw)
    body = raw[m.end():] if m else raw
    return Clipping(
        path=path,
        rel=str(path.relative_to(vault).with_suffix("")),
        digest=hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16],
        title=_scalar(fm.get("title")) or path.stem,
        source_url=_scalar(fm.get("source") or fm.get("source_url") or fm.get("url")),
        author=_scalar(fm.get("author")),
        published=_date(fm.get("published")) or _date(fm.get("created")),
        body=clean_text(body),
    )


def list_clippings(vault: Path, folder: str) -> list[Path]:
    base = vault / folder
    return sorted(p for p in base.glob("*.md") if p.is_file()) if base.is_dir() else []


class Ledger:
    """Digest ledger for clippings (state dir, not the vault)."""

    def __init__(self, path: Path):
        self.path = path
        self.done: set[str] = set()
        if path.exists():
            for line in path.read_text().splitlines():
                try:
                    self.done.add(json.loads(line)["digest"])
                except (ValueError, KeyError):
                    continue

    def record(self, c: Clipping, note: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"digest": c.digest, "clipping": c.rel, "note": note}) + "\n")
        self.done.add(c.digest)
