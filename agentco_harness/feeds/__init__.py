"""Feeds: read-only, account-bound `claude -p` runs against one connection.

A feed is a directory (bound to one Claude account by direnv) plus a tool
allowlist. See docs/feeds.md.
"""

from .preflight import PreflightFailure, PreflightOk, preflight
from .profile import FeedProfile, ProfileError, load_profile
from .runner import FeedFailure, FeedResult, build_command, run_feed

__all__ = [
    "FeedProfile", "ProfileError", "load_profile",
    "PreflightFailure", "PreflightOk", "preflight",
    "FeedFailure", "FeedResult", "build_command", "run_feed",
]
