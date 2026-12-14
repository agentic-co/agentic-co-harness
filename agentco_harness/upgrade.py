"""`agentic-co upgrade` — install a tagged GitHub Release over the running install.

The release assets are the wheel, the sdist, `install.sh` and `SHA256SUMS`
(built by `.github/workflows/release.yml`). An upgrade downloads the wheel and
`SHA256SUMS` for the target tag, refuses to proceed unless the digest matches,
installs the wheel into the environment this command is running from, optionally
runs restart commands the operator named, then runs `doctor` with the NEW code.

What it never touches: the node's `config.yaml`, `tasks.jsonl`, credentials,
env files or any state. It replaces the package only.

Planning (`build_plan`) is separate from execution (`execute`) so `--dry-run`
and the tests can look at exactly what would run without running it.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path

DEFAULT_REPO_URL = "https://github.com/agentic-co/agentic-co-harness"
DIST_NAME = "agentco-harness"
# A tag ends up in a URL and a filename. Allow only what a release tag is.
_TAG_RE = re.compile(r"^v[0-9][0-9A-Za-z.+-]*$")


class UpgradeError(Exception):
    """Something the operator must fix; the message says what."""


def installed_version() -> str:
    try:
        return metadata.version(DIST_NAME)
    except metadata.PackageNotFoundError:
        from . import __version__

        return __version__


def normalise_tag(version: str) -> str:
    tag = version if version.startswith("v") else f"v{version}"
    if not _TAG_RE.match(tag):
        raise UpgradeError(f"'{version}' is not a release version (expected e.g. v1.2.3)")
    return tag


def wheel_name(tag: str) -> str:
    return f"agentco_harness-{tag[1:]}-py3-none-any.whl"


def parse_sha256sums(text: str) -> dict[str, str]:
    """`<hex>  <name>` lines (sha256sum format) -> {name: hex}."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            out[parts[1].lstrip("*").strip()] = parts[0].lower()
    return out


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _fetch(url: str) -> bytes:
    if not url.startswith(("https://", "http://", "file://")):
        raise UpgradeError(f"refusing unsupported URL scheme: {url}")
    try:
        with urllib.request.urlopen(url, timeout=60) as r:  # noqa: S310 — scheme checked above
            return r.read()
    except Exception as e:  # noqa: BLE001
        raise UpgradeError(f"could not fetch {url}: {e}") from e


def resolve_latest_tag(repo_url: str) -> str:
    """Follow `<repo>/releases/latest`; the redirect target ends in `/tag/<tag>`."""
    try:
        with urllib.request.urlopen(f"{repo_url}/releases/latest", timeout=30) as r:  # noqa: S310
            final = r.geturl()
    except Exception as e:  # noqa: BLE001
        raise UpgradeError(f"could not resolve the latest release: {e}") from e
    tag = final.rstrip("/").rsplit("/", 1)[-1]
    if not _TAG_RE.match(tag):
        raise UpgradeError(f"no published release found at {repo_url}/releases/latest")
    return tag


@dataclass
class Plan:
    current: str
    tag: str
    repo_url: str
    python: str
    install_argv_template: list[str]  # "{wheel}" is replaced with the downloaded file
    restart: list[list[str]] = field(default_factory=list)
    doctor_argv: list[str] = field(default_factory=list)

    @property
    def target(self) -> str:
        return self.tag[1:]

    @property
    def base(self) -> str:
        return f"{self.repo_url}/releases/download/{self.tag}"

    def describe(self) -> list[str]:
        lines = [
            f"installed:  {self.current}",
            f"target:     {self.target} ({self.tag})",
            f"environment: {Path(self.python).parent.parent}",
            f"1. download {self.base}/{wheel_name(self.tag)} and SHA256SUMS; verify the digest",
            "2. " + " ".join(shlex.quote(a) for a in self.install_argv_template),
        ]
        n = 3
        for cmd in self.restart:
            lines.append(f"{n}. restart: " + " ".join(shlex.quote(a) for a in cmd))
            n += 1
        lines.append(f"{n}. " + " ".join(shlex.quote(a) for a in self.doctor_argv))
        return lines


def build_plan(
    *,
    version: str | None,
    repo_url: str | None = None,
    restart: tuple[str, ...] = (),
    python: str | None = None,
    prefix: str | None = None,
    base_prefix: str | None = None,
    which=shutil.which,
    latest=resolve_latest_tag,
) -> Plan:
    repo_url = repo_url or os.environ.get("AGENTIC_CO_REPO_URL") or DEFAULT_REPO_URL
    python = python or sys.executable
    prefix = prefix if prefix is not None else sys.prefix
    base_prefix = base_prefix if base_prefix is not None else sys.base_prefix
    if prefix == base_prefix:
        raise UpgradeError(
            "this install is not in a virtual environment, so upgrade will not modify it. "
            "Install with install.sh (see docs/runbooks/install-and-upgrade.md), or upgrade "
            "with the tool that installed it."
        )
    tag = normalise_tag(version) if version else latest(repo_url)
    if which("uv"):
        install = ["uv", "pip", "install", "--python", python, "{wheel}"]
    else:
        install = [python, "-m", "pip", "install", "{wheel}"]
    doctor = [str(Path(python).parent / "agentic-co"), "doctor"]
    return Plan(
        current=installed_version(),
        tag=tag,
        repo_url=repo_url,
        python=python,
        install_argv_template=install,
        restart=[shlex.split(r) for r in restart],
        doctor_argv=doctor,
    )


def download_verified(plan: Plan, dest: Path) -> Path:
    """Fetch the wheel and SHA256SUMS; return the wheel path only if its digest matches."""
    name = wheel_name(plan.tag)
    sums = parse_sha256sums(_fetch(f"{plan.base}/SHA256SUMS").decode("utf-8", "replace"))
    expected = sums.get(name)
    if not expected:
        raise UpgradeError(f"SHA256SUMS for {plan.tag} does not list {name}")
    wheel = dest / name
    wheel.write_bytes(_fetch(f"{plan.base}/{name}"))
    actual = sha256_file(wheel)
    if actual != expected:
        raise UpgradeError(f"SHA256 mismatch for {name}: expected {expected}, got {actual}")
    return wheel


def execute(plan: Plan, *, run=subprocess.run, fetch_dir: Path | None = None) -> int:
    """Run the plan. Returns the exit code of `doctor` (or the first failure)."""
    with tempfile.TemporaryDirectory(prefix="agentic-co-upgrade-") as tmp:
        wheel = download_verified(plan, fetch_dir or Path(tmp))
        argv = [wheel.as_posix() if a == "{wheel}" else a for a in plan.install_argv_template]
        r = run(argv)
        if r.returncode != 0:
            raise UpgradeError(f"install failed (exit {r.returncode}); the previous version is unchanged "
                               "unless the installer says otherwise")
    for cmd in plan.restart:
        r = run(cmd)
        if r.returncode != 0:
            raise UpgradeError(f"restart command failed (exit {r.returncode}): {' '.join(cmd)}")
    return run(plan.doctor_argv).returncode
