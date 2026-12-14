"""Upgrade planning, verification and the --version flag. No network, no real installs."""

from __future__ import annotations

import hashlib
import subprocess
import tomllib
from pathlib import Path

import pytest
from click.testing import CliRunner

import agentco_harness
from agentco_harness import upgrade as up
from agentco_harness.cli import main

ROOT = Path(__file__).resolve().parent.parent
VENV = dict(prefix="/v", base_prefix="/usr", python="/v/bin/python")


def _plan(**kw):
    args = dict(version="v9.9.9", which=lambda n: None, **VENV)
    args.update(kw)
    return up.build_plan(**args)


def test_version_flag_prints_installed_version():
    r = CliRunner().invoke(main, ["--version"])
    assert r.exit_code == 0
    assert r.output.strip() == f"agentic-co {up.installed_version()}"


def test_package_version_matches_pyproject():
    py = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert agentco_harness.__version__ == py


def test_normalise_tag():
    assert up.normalise_tag("1.2.3") == "v1.2.3"
    assert up.normalise_tag("v1.2.3rc1") == "v1.2.3rc1"
    for bad in ("v1/../x", "latest", "v1 2", "v;rm"):
        with pytest.raises(up.UpgradeError):
            up.normalise_tag(bad)


def test_plan_uses_uv_when_present_else_pip():
    assert _plan(which=lambda n: "/bin/uv").install_argv_template[:3] == ["uv", "pip", "install"]
    p = _plan()
    assert p.install_argv_template == ["/v/bin/python", "-m", "pip", "install", "{wheel}"]
    assert p.doctor_argv == ["/v/bin/agentic-co", "doctor"]


def test_plan_resolves_latest_when_no_version():
    p = _plan(version=None, latest=lambda url: "v3.0.0")
    assert p.tag == "v3.0.0" and p.target == "3.0.0"


def test_plan_refuses_outside_a_venv():
    with pytest.raises(up.UpgradeError, match="virtual environment"):
        _plan(prefix="/usr", base_prefix="/usr")


def test_restart_commands_are_only_those_named():
    assert _plan().restart == []
    assert _plan(restart=("systemctl --user restart x",)).restart == [
        ["systemctl", "--user", "restart", "x"]
    ]


def test_parse_sha256sums():
    h = "a" * 64
    assert up.parse_sha256sums(f"{h}  a.whl\n{h} *b.tar.gz\njunk\n") == {"a.whl": h, "b.tar.gz": h}


def _serve(monkeypatch, wheel_bytes: bytes, listed_hash: str, name: str):
    files = {"SHA256SUMS": f"{listed_hash}  {name}\n".encode(), name: wheel_bytes}
    monkeypatch.setattr(up, "_fetch", lambda url: files[url.rsplit("/", 1)[-1]])


def test_execute_verifies_then_installs_then_doctor(monkeypatch):
    p = _plan()
    name = up.wheel_name(p.tag)
    blob = b"wheel"
    _serve(monkeypatch, blob, hashlib.sha256(blob).hexdigest(), name)
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    p.restart = [["restart-me"]]
    assert up.execute(p, run=run) == 0
    assert calls[0][:4] == ["/v/bin/python", "-m", "pip", "install"] and calls[0][4].endswith(name)
    assert calls[1] == ["restart-me"]
    assert calls[2] == ["/v/bin/agentic-co", "doctor"]


def test_execute_aborts_on_digest_mismatch_without_installing(monkeypatch):
    p = _plan()
    _serve(monkeypatch, b"tampered", "0" * 64, up.wheel_name(p.tag))
    calls = []
    with pytest.raises(up.UpgradeError, match="mismatch"):
        up.execute(p, run=lambda a, **k: calls.append(a))
    assert calls == []


def test_execute_aborts_when_wheel_not_listed(monkeypatch):
    p = _plan()
    _serve(monkeypatch, b"x", "1" * 64, "other.whl")
    with pytest.raises(up.UpgradeError, match="does not list"):
        up.execute(p, run=lambda a, **k: None)


def test_install_failure_skips_restart_and_doctor(monkeypatch):
    p = _plan()
    _serve(monkeypatch, b"w", hashlib.sha256(b"w").hexdigest(), up.wheel_name(p.tag))
    p.restart = [["restart-me"]]
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1)

    with pytest.raises(up.UpgradeError, match="install failed"):
        up.execute(p, run=run)
    assert len(calls) == 1


def test_cli_dry_run_changes_nothing(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("dry run must not fetch or run anything")

    monkeypatch.setattr(up, "_fetch", boom)
    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(up.sys, "prefix", "/v")
    monkeypatch.setattr(up.sys, "base_prefix", "/usr")
    r = CliRunner().invoke(
        main, ["upgrade", "--version", "9.9.9", "--dry-run", "--restart", "echo hi"]
    )
    assert r.exit_code == 0, r.output
    assert "target:     9.9.9 (v9.9.9)" in r.output
    assert "restart: echo hi" in r.output
    assert "dry run: nothing changed" in r.output
