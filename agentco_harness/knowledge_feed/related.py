"""Related-work mapping: link a new note to existing project notes and topics.

Pure token overlap over note titles (plus optional configured topics). It only
proposes wikilinks; it never edits the notes it links to.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

_STOP = set(
    "the a an and or of to in on for with from by at as is are was be this that it its your you we our "
    "how why what when new about into using use vs not no more most can will".split()
)


def tokens(s: str) -> set[str]:
    return {t for t in re.findall(r"[a-zA-Z][a-zA-Z0-9+#.-]{2,}", s.lower()) if t not in _STOP}


@dataclass
class RelatedIndex:
    notes: list[tuple[str, set[str]]]  # (wikilink target, title tokens)
    topics: dict[str, list[str]]  # topic link -> keywords

    @classmethod
    def build(cls, vault: Path, roots: list[str], topics: dict[str, list[str]] | None = None) -> "RelatedIndex":
        notes: list[tuple[str, set[str]]] = []
        for r in roots:
            base = vault / r
            if not base.is_dir():
                continue
            for p in base.rglob("*.md"):
                if p.name.startswith("_") and "MOC" not in p.name:
                    continue
                t = tokens(p.stem)
                if len(t) >= 1:
                    notes.append((p.stem, t))
        return cls(notes, {k: [w.lower() for w in v] for k, v in (topics or {}).items()})

    def link(self, title: str, body: str, limit: int = 5) -> list[str]:
        head = tokens(title) | tokens(body[:1500])
        low = f"{title}\n{body[:3000]}".lower()
        scored: list[tuple[float, str]] = []
        for target, toks in self.notes:
            hit = toks & head
            # require most of a short title, or 2+ shared words for a long one
            if hit and (len(hit) >= 2 or (len(toks) == 1 and len(hit) == 1)):
                scored.append((len(hit) / len(toks) + 0.1 * len(hit), target))
        for target, words in self.topics.items():
            n = sum(1 for w in words if w in low)
            if n:
                scored.append((1.0 + 0.2 * n, target))
        scored.sort(key=lambda x: (-x[0], x[1]))
        seen: list[str] = []
        for _, t in scored:
            if t not in seen:
                seen.append(t)
            if len(seen) >= limit:
                break
        return seen
