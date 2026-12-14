"""Knowledge feed: URL sources and web-clipper drops filed as vault notes.

Deterministic by design: no model call, no network beyond the configured URLs,
no write other than creating NEW note files. See ``docs/knowledge-feed.md``.
"""

from .config import KnowledgeFeedConfig, load_config
from .runner import RunResult, run_knowledge_feed

__all__ = ["KnowledgeFeedConfig", "RunResult", "load_config", "run_knowledge_feed"]
