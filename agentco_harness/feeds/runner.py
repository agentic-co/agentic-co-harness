"""Run one feed: `direnv exec <workdir> claude -p` with an explicit tool list.

Untrusted text only ever travels on stdin or as a single argv element; there
is no shell anywhere. --strict-mcp-config is never emitted (without an
--mcp-config it silently drops every MCP server, plugin ones included).
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from typing import Any, Callable

from .preflight import PreflightFailure, default_run, preflight
from .profile import FeedProfile, schema_json


@dataclass(frozen=True)
class FeedResult:
    data: Any
    ok: bool = True
    raw: dict = field(default_factory=dict)


@dataclass(frozen=True)
class FeedFailure:
    reason: str
    detail: str = ""
    ok: bool = False

    def notice(self) -> str:
        return f"FEED RUN FAILED: {self.reason}" + (f" -- {self.detail}" if self.detail else "")


def build_command(profile: FeedProfile) -> list[str]:
    """argv for the run. The prompt is NOT in it; it goes on stdin."""
    return [
        "direnv", "exec", profile.workdir,
        "claude", "-p",
        "--allowedTools", ",".join(profile.allowed_tools),
        "--disallowedTools", ",".join(profile.denied_tools),
        "--output-format", "json",
        "--json-schema", schema_json(profile),
        "--max-turns", str(profile.max_turns),
    ]


def _check(schema: dict, value: Any, path: str = "$") -> str | None:
    """Minimal JSON-schema subset: type, required, properties, items, enum."""
    t = schema.get("type")
    types = {"object": dict, "array": list, "string": str, "boolean": bool,
             "null": type(None)}
    if t in types:
        ok = isinstance(value, types[t])
        if t in ("object", "array", "string") and isinstance(value, bool):
            ok = False
        if not ok:
            return f"{path}: expected {t}"
    elif t == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            return f"{path}: expected integer"
    elif t == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return f"{path}: expected number"
    if "enum" in schema and value not in schema["enum"]:
        return f"{path}: not in enum"
    if isinstance(value, dict):
        for k in schema.get("required", []):
            if k not in value:
                return f"{path}: missing {k}"
        for k, sub in schema.get("properties", {}).items():
            if k in value:
                err = _check(sub, value[k], f"{path}.{k}")
                if err:
                    return err
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, item in enumerate(value):
            err = _check(schema["items"], item, f"{path}[{i}]")
            if err:
                return err
    return None


def _extract(envelope: dict) -> Any:
    if envelope.get("structured_output") is not None:
        return envelope["structured_output"]
    res = envelope.get("result")
    if isinstance(res, (dict, list)):
        return res
    if not isinstance(res, str) or not res.strip():
        raise ValueError("no result in output")
    text = res.strip()
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.S)
    return json.loads(m.group(1) if m else text)


def run_feed(profile: FeedProfile, prompt: str, run_cmd: Callable = default_run,
             do_preflight: bool = True, timeout: int = 600) -> FeedResult | FeedFailure | PreflightFailure:
    if do_preflight:
        pf = preflight(profile, run_cmd)
        if isinstance(pf, PreflightFailure):
            return pf
    try:
        cp = run_cmd(build_command(profile), input=prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        return FeedFailure("claude run timed out")
    except OSError as e:
        return FeedFailure("could not launch claude", str(e))
    if cp.returncode != 0:
        return FeedFailure(f"claude exited {cp.returncode}", (cp.stderr or "")[-300:])
    try:
        envelope = json.loads(cp.stdout)
    except (json.JSONDecodeError, TypeError):
        return FeedFailure("output is not JSON", (cp.stdout or "")[:200])
    if not isinstance(envelope, dict):
        return FeedFailure("output envelope is not an object")
    if envelope.get("is_error"):
        return FeedFailure("claude reported an error", str(envelope.get("result", ""))[:300])
    try:
        data = _extract(envelope)
    except (ValueError, json.JSONDecodeError) as e:
        return FeedFailure("result is not valid JSON", str(e))
    err = _check(profile.output_schema, data)
    if err:
        return FeedFailure("result violates output_schema", err)
    return FeedResult(data=data, raw=envelope)
