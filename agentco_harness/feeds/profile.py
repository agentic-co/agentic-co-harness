"""FeedProfile: a validated, read-only description of one feed.

Validation is the safety core. A profile that could write to the remote
system, run a shell, or match tools by wildcard never loads.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import yaml

TEMPLATES_DIR = Path(__file__).parent / "templates"

# A token of a tool name that STARTS with one of these marks it write-capable.
WRITE_VERBS = (
    "send", "post", "create", "update", "delete", "remove", "react", "upload",
    "schedule", "draft", "comment", "transition", "assign", "edit", "write", "add",
)
FORBIDDEN_BUILTINS = {"bash", "write", "edit", "multiedit", "notebookedit"}
FORBIDDEN_FLAG = "dangerously-skip-permissions"
DATA_CLASSES = ("PUBLIC", "INTERNAL", "CONFIDENTIAL")
_TOOL_RE = re.compile(r"^mcp__[A-Za-z0-9_.-]+__[A-Za-z0-9_.-]+$")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


class ProfileError(ValueError):
    """The profile is unsafe or malformed."""


def _tokens(tool: str) -> list[str]:
    leaf = tool.split("__")[-1]
    leaf = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", leaf)
    return [t for t in re.split(r"[^A-Za-z0-9]+", leaf.lower()) if t]


def write_verb_of(tool: str) -> str | None:
    """The write verb a tool name carries, or None."""
    for tok in _tokens(tool):
        for verb in WRITE_VERBS:
            if tok.startswith(verb):
                return verb
    return None


def _scan_flag(obj: Any) -> bool:
    if isinstance(obj, str):
        return FORBIDDEN_FLAG in obj.lower()
    if isinstance(obj, Mapping):
        return any(_scan_flag(k) or _scan_flag(v) for k, v in obj.items())
    if isinstance(obj, (list, tuple)):
        return any(_scan_flag(v) for v in obj)
    return False


@dataclass(frozen=True)
class FeedProfile:
    name: str
    kind: str
    workdir: str
    mcp_server: str
    allowed_tools: tuple[str, ...]
    denied_tools: tuple[str, ...]
    output_schema: dict
    max_turns: int = 12
    data_class: str = "CONFIDENTIAL"
    refresh_hint: str = ""
    write_allowed_ack: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "FeedProfile":
        if not isinstance(raw, Mapping):
            raise ProfileError("profile must be a mapping")
        if _scan_flag(raw):
            raise ProfileError(f"{FORBIDDEN_FLAG} is forbidden anywhere in a profile")
        for req in ("name", "kind", "workdir", "mcp_server", "allowed_tools",
                    "output_schema"):
            if not raw.get(req):
                raise ProfileError(f"missing required field: {req}")
        name = str(raw["name"])
        if not _NAME_RE.match(name):
            raise ProfileError(f"bad name {name!r}")
        allowed = _str_list(raw["allowed_tools"], "allowed_tools")
        denied = _str_list(raw.get("denied_tools") or [], "denied_tools")
        ack = raw.get("write_allowed_ack") or {}
        if not isinstance(ack, Mapping):
            raise ProfileError("write_allowed_ack must be a mapping tool -> reason")
        data_class = str(raw.get("data_class", "CONFIDENTIAL")).upper()
        if data_class not in DATA_CLASSES:
            raise ProfileError(f"data_class must be one of {DATA_CLASSES}")
        try:
            max_turns = int(raw.get("max_turns", 12))
        except (TypeError, ValueError):
            raise ProfileError("max_turns must be an integer") from None
        if not 1 <= max_turns <= 100:
            raise ProfileError("max_turns must be 1..100")
        schema = raw["output_schema"]
        if not isinstance(schema, Mapping):
            raise ProfileError("output_schema must be a mapping")

        for tool in allowed:
            if "*" in tool:
                raise ProfileError(f"wildcard not allowed in allowed_tools: {tool!r}")
            if tool.split("(")[0].strip().lower() in FORBIDDEN_BUILTINS:
                raise ProfileError(f"{tool!r} is never allowed in a feed")
            if not _TOOL_RE.match(tool):
                raise ProfileError(
                    f"{tool!r} must be an explicit full MCP tool name (mcp__<server>__<tool>)")
            verb = write_verb_of(tool)
            if verb and not str(ack.get(tool, "")).strip():
                raise ProfileError(
                    f"{tool!r} looks write-capable ({verb!r}); needs a reasoned "
                    f"write_allowed_ack entry")
        for tool in ack:
            if tool not in allowed:
                raise ProfileError(f"write_allowed_ack names {tool!r}, not in allowed_tools")
        if not denied:
            raise ProfileError("denied_tools must be non-empty: list the write tools explicitly")
        for tool in denied:
            if "*" in tool:
                raise ProfileError(f"wildcard not allowed in denied_tools: {tool!r}")
        both = set(allowed) & set(denied)
        if both:
            raise ProfileError(f"tools both allowed and denied: {sorted(both)}")
        return cls(
            name=name, kind=str(raw["kind"]).lower(), workdir=str(raw["workdir"]),
            mcp_server=str(raw["mcp_server"]), allowed_tools=tuple(allowed),
            denied_tools=tuple(denied), output_schema=dict(schema),
            max_turns=max_turns, data_class=data_class,
            refresh_hint=str(raw.get("refresh_hint", "")), write_allowed_ack=dict(ack),
        )


def _str_list(v: Any, label: str) -> list[str]:
    if not isinstance(v, (list, tuple)) or not all(isinstance(x, str) and x.strip() for x in v):
        raise ProfileError(f"{label} must be a list of non-empty strings")
    return [x.strip() for x in v]


def load_profile(path: str | Path) -> FeedProfile:
    p = Path(path)
    try:
        raw = yaml.safe_load(p.read_text())
    except (OSError, yaml.YAMLError) as e:
        raise ProfileError(f"cannot read {p}: {e}") from e
    return FeedProfile.from_dict(raw)


def schema_json(profile: FeedProfile) -> str:
    return json.dumps(profile.output_schema, sort_keys=True)


def account_launcher(workdir: str) -> list[str]:
    """argv prefix that binds a feed run to its account.

    A workdir under an ``.envrc`` (its own or a parent's, as direnv resolves it) runs through
    ``direnv exec``, which is what selects that account's Claude config. A workdir with no
    ``.envrc`` anywhere above it has nothing to load: the run uses the machine's own Claude
    login, and direnv need not be installed. A node that holds a single account is that case.
    """
    here = Path(workdir).expanduser()
    for d in (here, *here.parents):
        if (d / ".envrc").is_file():
            return ["direnv", "exec", str(workdir)]
    return []
