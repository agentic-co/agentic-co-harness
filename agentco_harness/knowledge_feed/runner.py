"""One knowledge-feed run: URL sources + clipper, each new item becomes one new note."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import fetch as F
from .clipper import Ledger, list_clippings, read_clipping
from .config import KnowledgeFeedConfig, UrlSource
from .related import RelatedIndex
from .sanitize import injection_hits, one_line
from .vault import VaultIndex, note_name, render_note, write_new


@dataclass
class RunResult:
    created: int = 0
    skipped_seen: int = 0
    errors: int = 0
    proposals: int = 0
    capped: bool = False
    dry_run: bool = False
    notes: list[str] = field(default_factory=list)  # vault-relative paths created
    source_errors: list[str] = field(default_factory=list)  # short codes, never content

    @property
    def ok(self) -> bool:
        return self.errors == 0

    def payload(self) -> str:
        return json.dumps({
            "status": "complete" if self.ok else "partial", "created": self.created,
            "skipped_seen": self.skipped_seen, "errors": self.errors, "proposals": self.proposals,
            "capped": self.capped, "dry_run": self.dry_run, "source_errors": self.source_errors,
        })


def _excerpt(text: str, n: int) -> str:
    text = text.strip()
    if len(text) <= n:
        return text
    cut = text[:n].rsplit(" ", 1)[0]
    return cut + " …"


def _actionable(cfg: KnowledgeFeedConfig, title: str, body: str) -> list[str]:
    low = f"{title}\n{body[:3000]}".lower()
    return [k for k in cfg.actionable_keywords if k in low]


def run_knowledge_feed(
    cfg: KnowledgeFeedConfig,
    *,
    now: datetime | None = None,
    fetcher: F.Fetcher = F.http_get,
    dry_run: bool = False,
) -> RunResult:
    now = now or datetime.now(timezone.utc)
    res = RunResult(dry_run=dry_run)
    feeds_root = cfg.vault / cfg.feeds_dir
    index = VaultIndex.scan(feeds_root)
    related = RelatedIndex.build(cfg.vault, cfg.related_roots, cfg.topics)
    props_path = cfg.state_dir / "proposals.jsonl"

    def file_item(*, type_: str, subdir: str, source: str, title: str, url: str, item_id: str,
                  published: str, author: str, body: str, topic: str, tags: list[str],
                  original: str = "") -> None:
        if res.created >= cfg.max_new_per_run:
            res.capped = True
            return
        if index.seen(url, item_id):
            res.skipped_seen += 1
            return
        hits = injection_hits(f"{title}\n{body}")
        links = related.link(title, body)
        act = _actionable(cfg, title, body)
        meta: dict = {
            "type": type_, "source": source, "source_url": url, "item_id": item_id,
            "published": published or now.strftime("%Y-%m-%d"), "status": "unprocessed",
            "company": cfg.company, "topic": topic or "uncategorised",
            "tags": ["feed", type_, *tags],
        }
        if author:
            meta["author"] = author
        if links:
            meta["related"] = [f"[[{x}]]" for x in links]
        if act:
            meta["actionable_hints"] = act
        if hits:
            meta["injection_attempt"] = True
        lines = [f"# {title}", "", f"[source]({url})" + (f" · [[{original}]]" if original else ""), "",
                 "## Excerpt", _excerpt(body, cfg.excerpt_chars) or "(no text captured)"]
        if links:
            lines += ["", "## Related work", *[f"- [[{x}]]" for x in links]]
        name = note_name(meta["published"], title, now)
        rel = f"{cfg.feeds_dir}/{subdir}/{name}.md"
        if dry_run:
            res.notes.append(rel)
            res.created += 1
            index.add(url, item_id)
            return
        path = write_new(feeds_root / subdir, name, render_note(meta, "\n".join(lines)))
        if path is None:  # same name already taken by a different item: skip, never overwrite
            res.skipped_seen += 1
            return
        index.add(url, item_id)
        res.created += 1
        res.notes.append(rel)
        if act:
            cfg.state_dir.mkdir(parents=True, exist_ok=True)
            with open(props_path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"note": rel, "title": one_line(title), "url": url, "hints": act}) + "\n")
            res.proposals += 1

    def do_source(s: UrlSource) -> None:
        sname = s.name or s.url
        if s.kind == "rss":
            entries = F.parse_feed(fetcher(s.url), s.url)[: s.max_items]
            sub = "rss"
        elif s.kind == "page":
            entries = [F.parse_page(fetcher(s.url), s.url)]
            sub = "articles"
        else:
            page = fetcher(s.url)
            entries = []
            for link in F.index_links(page, s.url, s.link_pattern, s.max_items):
                if index.seen(link):
                    res.skipped_seen += 1
                    continue
                try:
                    e = F.parse_page(fetcher(link), link)
                    if e.og_type and e.og_type != "article":
                        continue  # category / landing page, not a post
                    entries.append(e)
                except F.FetchError:
                    res.errors += 1
                    res.source_errors.append(f"{sname}:page")
            sub = "articles"
        for e in entries:
            file_item(type_="rss" if s.kind == "rss" else "article", subdir=sub, source=s.url,
                      title=e.title, url=e.url, item_id=e.item_id, published=e.published,
                      author=e.author, body=e.body, topic=s.topic, tags=s.tags)

    for s in cfg.sources:
        try:
            do_source(s)
        except F.FetchError as e:
            res.errors += 1
            res.source_errors.append(f"{s.name or s.url}:{e}")

    if cfg.clippings_dir:
        ledger = Ledger(cfg.state_dir / "clippings-ledger.jsonl")
        for p in list_clippings(cfg.vault, cfg.clippings_dir):
            try:
                c = read_clipping(cfg.vault, p)
            except OSError:
                res.errors += 1
                continue
            if c.digest in ledger.done:
                continue
            before = res.created
            file_item(type_="clipping", subdir="clippings", source="web-clipper", title=c.title,
                      url=c.source_url or f"clipping:{c.rel}", item_id=f"clipping:{c.rel}",
                      published=c.published, author=c.author, body=c.body, topic="", tags=[],
                      original=c.rel)
            if res.created > before and not dry_run:
                ledger.record(c, res.notes[-1])
            elif res.created == before and not res.capped and not dry_run:
                ledger.record(c, "already-filed")  # source_url already has a note: settled, stop re-checking
    return res
