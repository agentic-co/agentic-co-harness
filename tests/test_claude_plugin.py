"""The Claude Code plugin under plugin/: manifests parse, the hook fails open,
the skills wrap real commands, and nothing in it names a host or a person."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "plugin"
HOOK = PLUGIN / "hooks" / "session-start.sh"


def load(p: Path):
    return json.loads(p.read_text())


def test_manifests_are_valid_json_and_agree():
    manifest = load(PLUGIN / ".claude-plugin" / "plugin.json")
    market = load(ROOT / ".claude-plugin" / "marketplace.json")
    assert manifest["name"] == "agentic-co" and re.fullmatch(r"\d+\.\d+\.\d+", manifest["version"])
    (entry,) = market["plugins"]
    assert entry["name"] == manifest["name"]
    assert (ROOT / entry["source"] / ".claude-plugin" / "plugin.json").is_file()


def test_mcp_config_is_env_driven_with_no_host():
    srv = load(PLUGIN / ".mcp.json")["mcpServers"]["agentco"]
    assert (srv["command"], srv["args"]) == ("agentco", ["serve-mcp"])
    for key, value in srv["env"].items():
        assert re.fullmatch(r"\$\{" + key + r":-\}", value), (key, value)


def test_hook_registration_points_at_the_script():
    hooks = load(PLUGIN / "hooks" / "hooks.json")["hooks"]["SessionStart"]
    cmd = hooks[0]["hooks"][0]["command"]
    assert "${CLAUDE_PLUGIN_ROOT}/hooks/session-start.sh" in cmd and HOOK.is_file()


def test_skills_have_frontmatter_and_gates_is_user_only():
    names = set()
    for d in (PLUGIN / "skills").iterdir():
        text = (d / "SKILL.md").read_text()
        fm = text.split("---")[1]
        name = re.search(r"^name: (.+)$", fm, re.M).group(1)
        assert name == d.name and "description:" in fm
        names.add(name)
        assert ("disable-model-invocation: true" in fm) == (name == "gates")
    assert names == {"file-bead", "gates", "doctor", "memory"}


def test_skills_wrap_commands_that_exist():
    from click.testing import CliRunner

    from agentco_harness.cli import main

    for argv in (["tasks", "create"], ["partition", "answer"], ["doctor"], ["hub", "status"],
                 ["memory", "search"], ["memory", "remember"]):
        r = CliRunner().invoke(main, [*argv, "--help"])
        assert r.exit_code == 0, argv
    create = CliRunner().invoke(main, ["tasks", "create", "--help"]).output
    assert "--parent" in create


# --------------------------------------------------------------- the hook


def run_hook(tmp_path, path_dirs, env_extra=None):
    env = {"PATH": os.pathsep.join(str(d) for d in path_dirs), "HOME": str(tmp_path)}
    env.update(env_extra or {})
    return subprocess.run(["/bin/sh", str(HOOK)], env=env, capture_output=True, text=True, timeout=30,
                          cwd=tmp_path)


def fake_bin(d: Path, name: str, body: str) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(f"#!{sys.executable}\n{body}")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return p


def test_hook_is_silent_with_an_empty_path_and_nothing_configured(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    r = run_hook(tmp_path, [empty])
    assert (r.returncode, r.stdout) == (0, "")


def test_hook_is_silent_when_configured_but_binaries_are_missing(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    r = run_hook(tmp_path, [empty], {"AGENTCO_ACTOR": "someone", "AGENTIC_CO_CONFIG": "x.yaml"})
    assert (r.returncode, r.stdout) == (0, "")


def test_hook_passes_through_the_hub_session_hook(tmp_path):
    # `agentco` is a script whose shebang is a Python; the hook runs `<python> -m agentco.hook`,
    # so shadow that module with one that prints a known line.
    bin_dir = tmp_path / "bin"
    fake_bin(bin_dir, "agentco", "")
    shadow = tmp_path / "shadow" / "agentco"
    shadow.mkdir(parents=True)
    (shadow / "__init__.py").write_text("")
    (shadow / "hook.py").write_text('print(\'{"hookSpecificOutput": {"hookEventName": "SessionStart"}}\')\n')
    r = run_hook(tmp_path, [bin_dir, "/usr/bin", "/bin"], {"AGENTCO_ACTOR": "someone", "PYTHONPATH": str(tmp_path / "shadow")})
    assert r.returncode == 0
    assert json.loads(r.stdout)["hookSpecificOutput"]["hookEventName"] == "SessionStart"


def test_hook_wraps_agentic_co_me_as_additional_context(tmp_path):
    bin_dir = tmp_path / "bin"
    fake_bin(bin_dir, "agentic-co", "print('You have 1 item(s)')\n")
    r = run_hook(tmp_path, [bin_dir, "/usr/bin", "/bin"], {"AGENTIC_CO_CONFIG": "c.yaml"})
    assert r.returncode == 0
    ctx = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "You have 1 item(s)" in ctx


def test_hook_stays_quiet_when_nothing_depends_on_you(tmp_path):
    bin_dir = tmp_path / "bin"
    fake_bin(bin_dir, "agentic-co", "print('Nothing depends on you right now.')\n")
    r = run_hook(tmp_path, [bin_dir, "/usr/bin", "/bin"], {"AGENTIC_CO_CONFIG": "c.yaml"})
    assert (r.returncode, r.stdout) == (0, "")


def test_hook_exits_zero_when_the_binaries_crash(tmp_path):
    bin_dir = tmp_path / "bin"
    fake_bin(bin_dir, "agentco", "")
    fake_bin(bin_dir, "agentic-co", "import sys; sys.exit(3)\n")
    shadow = tmp_path / "shadow" / "agentco"
    shadow.mkdir(parents=True)
    (shadow / "__init__.py").write_text("")
    (shadow / "hook.py").write_text("import sys; sys.exit(3)\n")
    r = run_hook(tmp_path, [bin_dir, "/usr/bin", "/bin"], {
        "AGENTCO_ACTOR": "a", "AGENTIC_CO_CONFIG": "c.yaml", "PYTHONPATH": str(tmp_path / "shadow")})
    assert (r.returncode, r.stdout) == (0, "")


# --------------------------------------------------------------- no leaks


def plugin_files():
    return [p for p in [*PLUGIN.rglob("*"), ROOT / ".claude-plugin" / "marketplace.json"] if p.is_file()]


def test_plugin_has_no_host_path_or_credential_shapes():
    bad = [r"/Users/\w", r"/home/\w", r"https?://(?!claude\.ai|github\.com)", r"\b[\w.+-]+@[\w-]+\.\w+",
           r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", r"sk-[A-Za-z0-9]{10,}"]
    for p in plugin_files():
        text = p.read_text()
        for pat in bad:
            assert not re.search(pat, text), (p, pat)


