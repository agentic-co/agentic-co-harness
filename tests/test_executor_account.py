"""The claude executor under a node's account workdir."""

from __future__ import annotations

import subprocess

import pytest
import yaml

from agentco_harness import executor
from agentco_harness.beads import Beads
from agentco_harness.config import Config
from agentco_harness.doctor import collect
from agentco_harness.orchestrator import Orchestrator
from agentco_harness.usage import attributed


def _node(tmp_path, *, account=True, env_file=True, extra=None):
    acct = tmp_path / "acct"
    acct.mkdir()
    if env_file:
        (acct / ".envrc").write_text("")
    cfg = {"tasks_path": str(tmp_path / "tasks.jsonl"), **(extra or {})}
    if account:
        cfg["executor"] = {"account_workdir": "acct"}  # relative to the node
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg))
    return path, acct


@pytest.fixture
def seen(monkeypatch):
    runs: list = []

    def fake(cmd, prompt, timeout, claude_bin, **kw):
        runs.append({**kw, "cmd": cmd})
        return executor.ExecResult(success=True, output='{"result": "ok"}', exit_code=0,
                                   duration_seconds=1.0, error=None)

    monkeypatch.setattr(executor, "_run_proc", fake)
    monkeypatch.setattr(executor, "_unattended_api_key", lambda: "unattended-key")
    return runs


def _work(path, **metadata):
    config = Config.load(str(path))
    beads = Beads(config.tasks_path)
    bead = beads.create(title="t", description="d", assigned_agent="claude", metadata=metadata or None)
    Orchestrator(config)._execute_cycle_task(bead)


@pytest.mark.parametrize("account,env_file", [(True, True), (True, False), (False, True)])
def test_the_launcher_only_where_the_node_names_an_account(tmp_path, seen, account, env_file):
    (tmp_path / "node").mkdir()
    path, acct = _node(tmp_path / "node", account=account, env_file=env_file)
    work = tmp_path / "repo"
    work.mkdir()
    _work(path, workdir=str(work))
    [run] = seen
    assert run["cwd"] == str(work)
    if account and env_file:
        assert run["cmd"][:5] == ["direnv", "exec", str(acct), "claude", "--print"]
        assert "ANTHROPIC_API_KEY" not in run["env"]
    else:
        assert run["cmd"][0].endswith("claude") and run["cmd"][1] == "--print"
        assert run["env"] is None


def test_an_identitys_key_ignores_the_launcher(tmp_path, seen, monkeypatch):
    path, _ = _node(tmp_path)
    monkeypatch.setattr(executor, "_identity_in_force", lambda: True)
    _work(path)
    assert seen[0]["cmd"][0] != "direnv" and seen[0]["env"] is None


def test_a_store_backed_run_uses_it_and_watches_the_accounts_transcripts(tmp_path, seen, monkeypatch):
    path, acct = _node(tmp_path)
    monkeypatch.setattr(executor.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, 0, "/accounts/one\n", ""))
    with attributed(bead_id="b", lane="cycle", tasks_path=str(tmp_path / "tasks.jsonl")):
        executor.run_store_backed_task("ac-1", config_path=path, idle_timeout_s=60,
                                       launcher=["direnv", "exec", str(acct)])
    assert seen[0]["cmd"][:4] == ["direnv", "exec", str(acct), "claude"]
    assert seen[0]["env"]["CLAUDE_CONFIG_DIR"] == "/accounts/one"


def test_a_bad_value_is_refused(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"tasks_path": "t.jsonl", "executor": {"account_workdir": 3}}))
    with pytest.raises(ValueError, match="account_workdir"):
        Config.load(str(path))


def _findings(path):
    return [(f.status, f.message) for f in collect(str(path)).findings if f.check == "executor.account"]


def test_doctor_points_out_feeds_with_an_account_and_no_executor_launcher(tmp_path):
    inbox = tmp_path / "inbox.yaml"
    path, acct = _node(tmp_path, account=False, extra={"extension_settings": {"x": {"inboxes": [str(inbox)]}}})
    (tmp_path / "profile.yaml").write_text(yaml.safe_dump({
        "name": "reader", "kind": "slack", "workdir": str(acct), "mcp_server": "s",
        "allowed_tools": ["mcp__s__read"], "denied_tools": ["Bash"], "output_schema": {"type": "object"}}))
    inbox.write_text(yaml.safe_dump({
        "source": "slack", "user_id": "UOWNER", "allowlist": ["C0ALPHA"],
        "feed_profile": str(tmp_path / "profile.yaml"), "output_dir": str(tmp_path / "o")}))
    [(status, message)] = _findings(path)
    assert status == "info" and "executor.account_workdir" in message
    cfg = yaml.safe_load(path.read_text())
    path.write_text(yaml.safe_dump({**cfg, "executor": {"account_workdir": str(acct)}}))
    assert all(s != "info" for s, _ in _findings(path))


def test_doctor_warns_when_the_account_workdir_loads_nothing(tmp_path):
    path, _ = _node(tmp_path, env_file=False)
    [(status, message)] = _findings(path)
    assert status == "degraded" and ".envrc" in message
