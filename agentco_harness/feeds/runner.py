"""Run one feed: `direnv exec <workdir> claude -p` with an explicit tool list.

Untrusted text only ever travels on stdin or as a single argv element; there
is no shell anywhere. --strict-mcp-config is never emitted (without an
--mcp-config it silently drops every MCP server, plugin ones included).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..executor import gate_settings, hooks_blocked
from .preflight import PreflightFailure, default_run, preflight
from .profile import FeedProfile, account_launcher, schema_json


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


#: Tools the CLI itself calls in a run: loading a deferred tool's definition, and
#: returning the answer `--json-schema` asks for.
CLI_TOOLS = ("StructuredOutput", "ToolSearch")


def build_command(profile: FeedProfile) -> list[str]:
    """argv for the run. The prompt is NOT in it; it goes on stdin.

    `--allowedTools` only adds to what the machine's settings already allow, so a
    PreToolUse gate blocks every call that is not on the profile's list."""
    return [
        *account_launcher(profile.workdir),
        "claude", "-p",
        "--no-session-persistence",  # what is read must not be kept in a transcript
        "--allowedTools", ",".join(profile.allowed_tools),
        "--disallowedTools", ",".join(profile.denied_tools),
        "--settings", gate_settings([*profile.allowed_tools, *CLI_TOOLS], saved_results=True),
        "--output-format", "json",
        "--json-schema", schema_json(profile),
        "--max-turns", str(profile.max_turns),
    ]


_PY_TYPES = {"object": dict, "array": list, "string": str, "boolean": bool,
             "null": type(None)}


def _type_ok(t: str, value: Any) -> bool:
    """One JSON-schema type name against a value. Unknown names pass (not our job)."""
    if t in _PY_TYPES:
        if t in ("object", "array", "string") and isinstance(value, bool):
            return False
        return isinstance(value, _PY_TYPES[t])
    if t == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if t == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return True


def _check(schema: dict, value: Any, path: str = "$") -> str | None:
    """Minimal JSON-schema subset: type, required, properties, items, enum."""
    t = schema.get("type")
    if isinstance(t, list):  # JSON-schema union, e.g. ["string", "null"]
        if t and not any(_type_ok(x, value) for x in t if isinstance(x, str)):
            return f"{path}: expected one of {'/'.join(map(str, t))}"
    elif isinstance(t, str) and not _type_ok(t, value):
        return f"{path}: expected {t}"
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
    if m:
        return json.loads(m.group(1))
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Last resort: the first JSON object embedded in prose or a fenced block.
        dec, i = json.JSONDecoder(), 0
        while (i := text.find("{", i)) != -1:
            try:
                return dec.raw_decode(text[i:])[0]
            except json.JSONDecodeError:
                i += 1
        raise


def _progress(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def run_feed(profile: FeedProfile, prompt: str, run_cmd: Callable = default_run,
             do_preflight: bool = True, timeout: int = 600,
             what: str = "") -> FeedResult | FeedFailure | PreflightFailure:
    """One run, announced on stderr when it starts and ends (a read can take minutes). The
    lines carry the profile name, ``what``, the duration and a fixed outcome, nothing read."""
    label = f"[feed] {profile.name}: {what or profile.kind + ' read'}"
    _progress(f"{label}\u2026")
    start, outcome = time.monotonic(), "failed: interrupted"
    try:
        res = _run_feed(profile, prompt, run_cmd, do_preflight, timeout)
        outcome = "ok" if res.ok else "failed: " + (
            "preflight" if isinstance(res, PreflightFailure) else res.reason)
        return res
    finally:
        _progress(f"{label} {outcome} in {time.monotonic() - start:.0f}s")


def _run_feed(profile: FeedProfile, prompt: str, run_cmd: Callable, do_preflight: bool,
              timeout: int) -> FeedResult | FeedFailure | PreflightFailure:
    if hooks_blocked():
        return FeedFailure("managed settings turn hooks off",
                           "the run cannot be limited to its tool list")
    if do_preflight:
        pf = preflight(profile, run_cmd)
        if isinstance(pf, PreflightFailure):
            return pf
    try:
        # cwd = workdir: `direnv exec` does not chdir, and claude scopes some MCP servers
        # (local scope, e.g. Atlassian) to the project path it is launched from.
        cp = run_cmd(build_command(profile), input=prompt, timeout=timeout, cwd=profile.workdir)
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
    try:
        err = _check(profile.output_schema, data)
    except Exception as e:  # a validator bug must fail loudly, never raise or pass
        return FeedFailure("output_schema check crashed", f"{type(e).__name__}: {e}")
    if err:
        return FeedFailure("result violates output_schema", err)
    return FeedResult(data=data, raw=envelope)
