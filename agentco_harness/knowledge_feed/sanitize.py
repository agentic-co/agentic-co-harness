"""Untrusted-text hygiene for fetched web content.

Feed bodies are attacker-controlled. They are reduced to plain text, stripped of
invisible characters, and scanned for prompt-injection shapes. Hits are only
flagged (``injection_hits``); the text is kept as data, never as instructions.
"""

from __future__ import annotations

import html
import re
import unicodedata
from html.parser import HTMLParser

_INVISIBLE = dict.fromkeys(
    [0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF, 0x202A, 0x202B, 0x202C, 0x202D, 0x202E, 0x2066, 0x2067, 0x2068, 0x2069]
)
_INJECTION = [
    re.compile(p, re.I)
    for p in (
        r"ignore (all |any )?(previous|prior|above) (instructions|prompts?)",
        r"disregard (the |all )?(previous|prior|above|system)",
        r"you are now\b",
        r"system prompt",
        r"new instructions?\s*:",
        r"</?(system|assistant|tool)>",
    )
]
_SKIP_TAGS = {"script", "style", "noscript", "template", "svg", "iframe", "head", "nav", "footer", "form"}
_BLOCK_TAGS = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section", "article", "blockquote", "pre"}


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def clean_text(raw: str) -> str:
    """HTML or text in, plain normalised text out."""
    raw = re.sub(r"<!--.*?-->", " ", raw or "", flags=re.S)
    p = _Text()
    try:
        p.feed(raw)
        p.close()
        text = "".join(p.parts)
    except Exception:  # noqa: BLE001 - malformed markup: fall back to tag stripping
        text = re.sub(r"<[^>]+>", " ", raw)
    text = html.unescape(text).translate(_INVISIBLE)
    text = unicodedata.normalize("NFC", text)
    text = re.sub(r"[ \t\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return "\n".join(line.strip() for line in text.splitlines()).strip()


def injection_hits(text: str) -> list[str]:
    return [p.pattern for p in _INJECTION if p.search(text or "")]


def one_line(text: str, limit: int = 200) -> str:
    s = re.sub(r"\s+", " ", text or "").strip()
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"
