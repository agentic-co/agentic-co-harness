"""Preflight: is the feed's MCP server connected under this account?

Returns a PreflightFailure, never raises or stays silent. The caller turns it
into a loud notice: an empty hour must never look like a quiet inbox.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import Callable

from .profile import FeedProfile, account_launcher

RunCmd = Callable[..., "subprocess.CompletedProcess"]


@dataclass(frozen=True)
class PreflightOk:
    server: str
    ok: bool = True


@dataclass(frozen=True)
class PreflightFailure:
    reason: str
    detail: str = ""
    ok: bool = False

    def notice(self) -> str:
        return f"FEED PREFLIGHT FAILED: {self.reason}" + (f" -- {self.detail}" if self.detail else "")


def default_run(argv, *, input=None, timeout=60, cwd=None):
    return subprocess.run(argv, input=input, capture_output=True, text=True,
                          timeout=timeout, cwd=cwd, shell=False)


def preflight_command(profile: FeedProfile) -> list[str]:
    return [*account_launcher(profile.workdir), "claude", "mcp", "list"]


def _fail(profile: FeedProfile, reason: str, detail: str = "") -> PreflightFailure:
    hint = f" Refresh: {profile.refresh_hint}" if profile.refresh_hint else ""
    return PreflightFailure(reason=f"{profile.name}: {reason}", detail=(detail + hint).strip())


def preflight(profile: FeedProfile, run_cmd: RunCmd = default_run) -> PreflightOk | PreflightFailure:
    try:
        cp = run_cmd(preflight_command(profile), timeout=60, cwd=profile.workdir)
    except subprocess.TimeoutExpired:
        return _fail(profile, "claude mcp list timed out")
    except OSError as e:
        return _fail(profile, "could not run direnv/claude", str(e))
    out = (cp.stdout or "") + "\n" + (cp.stderr or "")
    if cp.returncode != 0:
        return _fail(profile, "claude mcp list failed", out.strip()[-300:])
    line = next((ln for ln in out.splitlines() if profile.mcp_server in ln), None)
    if line is None:
        return _fail(profile, f"MCP server {profile.mcp_server!r} not listed")
    low = line.lower()
    if "connected" in low and "not connected" not in low and "disconnected" not in low:
        return PreflightOk(server=profile.mcp_server)
    if "auth" in low:
        return _fail(profile, "MCP needs auth", line.strip())
    if "sso" in low or "expired" in low:
        return _fail(profile, "SSO expired", line.strip())
    return _fail(profile, "MCP not connected", line.strip())
