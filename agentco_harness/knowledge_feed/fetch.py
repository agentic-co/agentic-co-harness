"""Bounded, read-only HTTP fetch and feed/page parsing (stdlib only)."""

from __future__ import annotations

import ipaddress
import re
import socket
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Callable
from urllib.parse import urljoin, urlparse
from xml.etree import ElementTree as ET

from .sanitize import clean_text

MAX_BYTES = 2_000_000
TIMEOUT_S = 20
USER_AGENT = "agentic-co-knowledge-feed/1 (read-only)"

Fetcher = Callable[[str], str]


class FetchError(Exception):
    pass


def check_url(url: str) -> None:
    """http(s) only; refuse hosts that resolve to private/loopback/link-local space."""
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise FetchError("only http(s) URLs are fetched")
    try:
        infos = socket.getaddrinfo(u.hostname, None)
    except OSError as e:
        raise FetchError(f"cannot resolve host: {e}") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise FetchError("host resolves to a non-public address")


def http_get(url: str) -> str:
    check_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:  # noqa: S310 - scheme checked above
            check_url(r.geturl())
            body = r.read(MAX_BYTES + 1)
            charset = r.headers.get_content_charset() or "utf-8"
    except FetchError:
        raise
    except Exception as e:  # noqa: BLE001
        raise FetchError(f"{type(e).__name__}") from None
    if len(body) > MAX_BYTES:
        raise FetchError("response too large")
    return body.decode(charset, errors="replace")


@dataclass
class Entry:
    item_id: str
    url: str
    title: str
    published: str  # YYYY-MM-DD or ""
    author: str
    body: str  # plain text
    og_type: str = ""


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _date(s: str | None) -> str:
    if not s:
        return ""
    s = s.strip()
    try:
        dt = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            m = re.match(r"\d{4}-\d{2}-\d{2}", s)
            return m.group(0) if m else ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d")


def parse_feed(xml_text: str, base_url: str = "") -> list[Entry]:
    """RSS 2.0 and Atom. DOCTYPE/entity declarations are refused outright."""
    if re.search(r"<!(DOCTYPE|ENTITY)", xml_text, re.I):
        raise FetchError("feed carries a DTD; refused")
    try:
        root = ET.fromstring(xml_text.strip().encode("utf-8"))
    except ET.ParseError:
        raise FetchError("feed is not valid XML") from None
    out: list[Entry] = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        f: dict[str, str] = {}
        link = ""
        for c in el:
            name = _local(c.tag)
            if name == "link":
                href = c.get("href")
                if href and (c.get("rel") in (None, "alternate")):
                    link = link or href
                elif c.text and not link:
                    link = c.text.strip()
            elif name in ("title", "guid", "id", "pubDate", "published", "updated", "creator", "author",
                          "description", "summary", "content", "encoded"):
                text = "".join(c.itertext()).strip()
                if name == "author" and not text:
                    text = " ".join(t.strip() for t in c.itertext()).strip()
                f.setdefault(name, text)
        url = urljoin(base_url, link) if link else ""
        item_id = f.get("guid") or f.get("id") or url
        if not (item_id and url and f.get("title")):
            continue
        body = f.get("encoded") or f.get("content") or f.get("description") or f.get("summary") or ""
        out.append(Entry(
            item_id=item_id, url=url, title=clean_text(f["title"]),
            published=_date(f.get("pubDate") or f.get("published") or f.get("updated")),
            author=clean_text(f.get("creator") or f.get("author") or ""),
            body=clean_text(body),
        ))
    return out


class _Meta(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.canonical = ""
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key and a.get("content"):
                self.meta.setdefault(key, a["content"])
        elif tag == "link" and a.get("rel") == "canonical" and a.get("href"):
            self.canonical = a["href"]
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data


def parse_page(html_text: str, url: str) -> Entry:
    m = _Meta()
    m.feed(html_text)
    title = clean_text(m.meta.get("og:title") or m.title or "")
    if not title:
        raise FetchError("page has no title")
    canonical = urljoin(url, m.canonical) if m.canonical else url
    return Entry(
        item_id=canonical,
        url=canonical,
        title=title,
        published=_date(m.meta.get("article:published_time") or m.meta.get("date") or m.meta.get("og:updated_time")),
        author=clean_text(m.meta.get("author") or m.meta.get("article:author") or ""),
        body=clean_text(html_text),
        og_type=(m.meta.get("og:type") or "").lower(),
    )


class _Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.hrefs.append(href)


def index_links(html_text: str, base_url: str, pattern: str | None, limit: int) -> list[str]:
    """Same-host links on an index page, optionally filtered by regex, in page order."""
    p = _Links()
    p.feed(html_text)
    host = urlparse(base_url).netloc
    rx = re.compile(pattern) if pattern else None
    seen: dict[str, None] = {}
    for h in p.hrefs:
        u = urljoin(base_url, h).split("#", 1)[0]
        pu = urlparse(u)
        if pu.scheme not in ("http", "https") or pu.netloc != host or u.rstrip("/") == base_url.rstrip("/"):
            continue
        if rx and not rx.search(pu.path):
            continue
        seen.setdefault(u, None)
        if len(seen) >= limit:
            break
    return list(seen)
