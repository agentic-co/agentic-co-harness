"""Which ``mcp__<server>__`` prefix a node's MCP server uses.

The same server is ``mcp__github__`` when registered by hand,
``mcp__plugin_github_github__`` when a Claude Code plugin registers it, and
something else again through a connector. Adapters follow the node's FeedProfile
instead of a constant, and name only tools its allowlist contains.
"""

from __future__ import annotations

import re
from typing import Iterable, Sequence

PREFIX_RE = re.compile(r"^mcp__[A-Za-z0-9_]+__\Z")


class ToolPrefixError(ValueError):
    """The profile's allowlist and the adapter's tool names do not fit together."""


def resolve_tool_prefix(
    leaves: Sequence[str],
    *,
    default: str,
    allowed_tools: Iterable[str] | None = None,
    tool_prefix: str = "",
) -> str:
    """An explicit ``tool_prefix``, else the one the allowlist uses for ``leaves``,
    else (no allowlist given) ``default``."""
    if tool_prefix:
        if not isinstance(tool_prefix, str) or not PREFIX_RE.match(tool_prefix):
            raise ToolPrefixError("tool_prefix must look like mcp__<server>__")
        return tool_prefix
    if allowed_tools is None:
        return default
    found = {
        tool[: -len(leaf)]
        for tool in allowed_tools
        for leaf in leaves
        if tool.endswith("__" + leaf)
    }
    if len(found) != 1:
        raise ToolPrefixError(
            "the feed profile's allowed_tools "
            + ("name none of the adapter's tools" if not found else "use several prefixes")
            + "; set adapter_options.tool_prefix"
        )
    prefix = found.pop()
    if not PREFIX_RE.match(prefix):
        raise ToolPrefixError("the feed profile's tool prefix must look like mcp__<server>__")
    return prefix


def require_allowed(names: Iterable[str], allowed_tools: Iterable[str] | None) -> None:
    """Every name the prompt will tell the run to call must be in the allowlist."""
    if allowed_tools is None:
        return
    allowed = set(allowed_tools)
    missing = sorted(n for n in names if n not in allowed)
    if missing:
        raise ToolPrefixError(f"feed profile allowed_tools is missing: {', '.join(missing)}")
