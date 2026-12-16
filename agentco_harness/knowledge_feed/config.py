"""Node-private config for the knowledge feed (YAML, never in the repo)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml


class KnowledgeFeedConfigError(ValueError):
    pass


@dataclass
class UrlSource:
    kind: str  # rss | page | index
    url: str
    name: str = ""
    topic: str = ""
    tags: list[str] = field(default_factory=list)
    max_items: int = 15
    link_pattern: str | None = None  # index only: regex on the link path


@dataclass
class KnowledgeFeedConfig:
    vault: Path
    feeds_dir: str = "3 - Resources/Feeds"
    state_dir: Path = Path(".knowledge-feed")
    sources: list[UrlSource] = field(default_factory=list)
    clippings_dir: str | None = None  # vault-relative; None = clipper source off
    related_roots: list[str] = field(default_factory=lambda: ["1 - Projects", "2 - Areas"])
    topics: dict[str, list[str]] = field(default_factory=dict)
    company: str = "personal"
    # Keywords that mark an item as possibly actionable; matches become proposals
    # (a local JSONL file), never work items on a hub.
    actionable_keywords: list[str] = field(default_factory=list)
    excerpt_chars: int = 1200
    max_new_per_run: int = 40


def load_config(path: str | Path) -> KnowledgeFeedConfig:
    p = Path(path).expanduser()
    try:
        raw = yaml.safe_load(p.read_text()) or {}
    except (OSError, yaml.YAMLError) as e:
        raise KnowledgeFeedConfigError(f"cannot read config: {type(e).__name__}") from None
    if not isinstance(raw, dict) or not raw.get("vault"):
        raise KnowledgeFeedConfigError("config needs `vault`")
    vault = Path(str(raw["vault"])).expanduser()
    srcs: list[UrlSource] = []
    for i, s in enumerate(raw.get("sources") or []):
        if not isinstance(s, dict) or s.get("kind") not in ("rss", "page", "index") or not s.get("url"):
            raise KnowledgeFeedConfigError(f"sources[{i}]: needs kind (rss|page|index) and url")
        srcs.append(UrlSource(
            kind=s["kind"], url=str(s["url"]), name=str(s.get("name", "")), topic=str(s.get("topic", "")),
            tags=[str(t) for t in s.get("tags", [])], max_items=int(s.get("max_items", 15)),
            link_pattern=s.get("link_pattern"),
        ))
    state = Path(str(raw.get("state_dir") or ".knowledge-feed")).expanduser()
    return KnowledgeFeedConfig(
        vault=vault,
        feeds_dir=str(raw.get("feeds_dir", "3 - Resources/Feeds")),
        state_dir=state,
        sources=srcs,
        clippings_dir=raw.get("clippings_dir"),
        related_roots=[str(x) for x in raw.get("related_roots", ["1 - Projects", "2 - Areas"])],
        topics={str(k): [str(w) for w in v] for k, v in (raw.get("topics") or {}).items()},
        company=str(raw.get("company", "personal")),
        actionable_keywords=[str(k).lower() for k in raw.get("actionable_keywords", [])],
        excerpt_chars=int(raw.get("excerpt_chars", 1200)),
        max_new_per_run=int(raw.get("max_new_per_run", 40)),
    )
