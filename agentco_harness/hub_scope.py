"""Scope claims for a hub-pulled item (docs/v1-scope.md A6).

The hub's work item has no scope field and gets none for this: the runtime
derives the scope from what it already knows, the repository the work is in and
the directory it runs in.

    repo      the working directory's git `origin`, reduced to the host-less
              path (`owner/name`), so two clones of one repository on two
              machines name it the same way
    prefixes  the working directory relative to the repository root

An item whose scope cannot be derived declares no scope and is run unclaimed:
no git repository, no `origin`, or a directory too shallow for the hub's
granularity rule (it refuses a claim on the repository root or on one segment).
That is "nothing to claim", not an error.

A claim is advisory on the hub. What a conflict means for a RUN is this
runtime's decision: another holder live in the same directories is a coded
refusal (`scope_conflict`), the claim is released as `released_due_to_conflict`
and the executor never starts. A hub that is down or that refuses the claim for
any other reason does not stop work (a plane is advisory, §9): the run goes
ahead unclaimed and says so.
"""

from __future__ import annotations

import posixpath
import re
import subprocess
import urllib.parse
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

from .hub_client import HUB_KEY, HubClient, HubRefusal, HubUnreachable

CODE_CONFLICT = "scope_conflict"
#: The hub's `scope.MIN_SEGMENTS`: a prefix names at least two path segments
#: below the repository root, or the claim is refused `scope_too_broad`.
MIN_SEGMENTS = 2
INTENT = "implement"

_GIT_TIMEOUT_S = 10
_SCP_LIKE = re.compile(r"^[^/@\s]+@[^/:\s]+:(?P<path>.+)$")


@dataclass(frozen=True)
class DerivedScope:
    repo: str
    prefixes: tuple[str, ...]


def repo_name_from_remote(url: str) -> Optional[str]:
    """`https://host/owner/name.git`, `ssh://git@host/owner/name`,
    `git@host:owner/name.git` and a local path all reduce to a host-less path.
    None for anything that does not leave a name."""
    raw = (url or "").strip()
    if not raw:
        return None
    m = _SCP_LIKE.match(raw)
    if m:
        path = m.group("path")
    elif "://" in raw:
        path = urllib.parse.urlparse(raw).path
    else:
        path = raw
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    path = posixpath.normpath(path) if path else ""
    return path if path and path not in (".", "..") and not path.startswith("../") else None


def _git(workdir: Path, *args: str) -> Optional[str]:
    try:
        out = subprocess.run(["git", "-C", str(workdir), *args], capture_output=True, text=True,
                             timeout=_GIT_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def derive_scope(workdir: Optional[str]) -> Optional[DerivedScope]:
    """The scope a run in `workdir` would claim, or None when it declares none."""
    if not workdir:
        return None
    try:
        here = Path(str(workdir)).expanduser().resolve()
    except OSError:
        return None
    if not here.is_dir():
        return None
    top = _git(here, "rev-parse", "--show-toplevel")
    remote = _git(here, "config", "--get", "remote.origin.url")
    repo = repo_name_from_remote(remote or "")
    if not top or not repo:
        return None
    try:
        rel = here.relative_to(Path(top).resolve())
    except ValueError:
        return None
    prefix = rel.as_posix()
    if prefix in ("", ".") or len(prefix.split("/")) < MIN_SEGMENTS:
        return None
    return DerivedScope(repo=repo, prefixes=(prefix,))


@contextmanager
def scope_claim(client: HubClient, task, *, on_conflict) -> Iterator[bool]:
    """Claim the item's derived scope for the length of the block.

    Yields True when the run may go ahead (claimed, or nothing to claim, or the
    hub could not say) and False on a conflict, after calling
    `on_conflict(code, message, remediation)`. The claim is released on the way
    out either way. Only hub-pulled beads are claimed."""
    hub = (task.metadata or {}).get(HUB_KEY)
    scope = derive_scope((task.metadata or {}).get("workdir")) if hub and client.owns(hub) else None
    if scope is None:
        yield True
        return
    try:
        claim = client.claim_scope(scope.repo, list(scope.prefixes), INTENT)
    except (HubRefusal, HubUnreachable) as e:
        print(f"[hub] scope claim for {task.id} skipped ({scope.repo}:{','.join(scope.prefixes)}): {e}")
        yield True
        return
    lease = claim.get("leaseUid")
    conflicts = claim.get("conflicts") or []
    outcome = "released"
    try:
        if conflicts:
            outcome = "released_due_to_conflict"
            holders = sorted({str(c.get("withHolder") or c.get("holder") or "another holder")
                              for c in conflicts if isinstance(c, dict)}) or ["another holder"]
            on_conflict(
                CODE_CONFLICT,
                f"{scope.repo}:{','.join(scope.prefixes)} is already claimed by {', '.join(holders)}",
                "Wait for that work to finish, or narrow the item; then clear the refusal.",
            )
            yield False
        else:
            yield True
    finally:
        if lease:
            try:
                client.release_scope(str(lease), outcome)
            except (HubRefusal, HubUnreachable) as e:
                print(f"[hub] scope release for {task.id} failed (the claim expires on its own): {e}")
