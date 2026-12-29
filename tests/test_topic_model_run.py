"""The topic model run: whose account environment it is launched under, and what a
failure is called."""

from __future__ import annotations

import json

import pytest
import yaml

from agentco_harness import executor
from agentco_harness.beads import Beads
from agentco_harness.egress import EgressDenied
from agentco_harness.ext import topic_memory

from .topic_fixtures import NOW, Node

OK = json.dumps({"type": "result", "subtype": "success", "result": "{}"})


def _capture(monkeypatch):
    seen = {}

    def fake(cmd, prompt, timeout, claude_bin, **kw):
        seen.update(kw, cmd=cmd)
        return executor.ExecResult(success=True, output=OK, exit_code=0, duration_seconds=1.0, error=None)

    monkeypatch.setattr(executor, "_run_proc", fake)
    monkeypatch.setattr(executor, "_unattended_api_key", lambda: "unattended-key")
    return seen


def _run(node, config):
    bead = Beads(config.tasks_path).create(title="t", description="d")
    return topic_memory.default_model(config, bead.id, topic_memory.settings(config))("p")


def _account(tmp_path, *, env_file: bool):
    workdir = tmp_path / "account"
    workdir.mkdir()
    if env_file:
        (workdir / ".envrc").write_text("")
    return workdir


@pytest.mark.parametrize("env_file", [True, False])
def test_the_model_runs_under_the_first_inboxs_feed_account(tmp_path, monkeypatch, env_file):
    node = Node(tmp_path)
    workdir = _account(tmp_path, env_file=env_file)
    profile = tmp_path / "profile.yaml"
    profile.write_text(yaml.safe_dump({
        "name": "reader", "kind": "slack", "workdir": str(workdir), "mcp_server": "server",
        "allowed_tools": ["mcp__server__read"], "denied_tools": ["Bash"], "brief": "b",
        "output_schema": {"type": "object"}}))
    inbox = tmp_path / "inbox.yaml"
    inbox.write_text(yaml.safe_dump({**yaml.safe_load(inbox.read_text()), "feed_profile": str(profile)}))
    seen = _capture(monkeypatch)
    _run(node, node.config)
    if env_file:
        assert seen["cmd"][:5] == ["direnv", "exec", str(workdir), "claude", "--print"]
        assert seen["cwd"] == str(workdir)
        assert "ANTHROPIC_API_KEY" not in seen["env"]  # the account's credentials win
    else:
        assert seen["cmd"][0].endswith("claude") and seen["cmd"][1] == "--print"
        assert seen["env"] is None and seen["cwd"] != str(workdir)
    assert "--safe-mode" in seen["cmd"] and seen["cmd"][seen["cmd"].index("--tools") + 1] == ""


def test_model_workdir_setting_wins(tmp_path, monkeypatch):
    node = Node(tmp_path)
    workdir = _account(tmp_path, env_file=True)
    cfg = yaml.safe_load(node.config_path.read_text())
    cfg["extension_settings"]["topic_memory"]["model_workdir"] = str(workdir)
    node.config_path.write_text(yaml.safe_dump(cfg))
    seen = _capture(monkeypatch)
    _run(node, node.config)
    assert seen["cmd"][:3] == ["direnv", "exec", str(workdir)]


@pytest.mark.parametrize("stdout, stderr, category", [
    (json.dumps({"is_error": True, "result": "Could not load credentials from any providers"}), "", "auth"),
    (json.dumps({"is_error": True, "api_error_status": 403, "result": "x"}), "", "auth"),
    ("", "Error: The SSO session associated with this profile has expired", "auth"),
    (json.dumps({"is_error": False, "result": "the invalid api key ticket"}), "boom", "exit_nonzero"),
    ("", "segmentation fault", "exit_nonzero"),
])
def test_exit_category(stdout, stderr, category):
    assert executor._exit_category(stdout, stderr) == category


@pytest.mark.parametrize("failure", ["auth", "timeout", "exit_nonzero"])
def test_a_failed_run_is_named_by_category_and_never_by_its_text(tmp_path, monkeypatch, failure):
    node = Node(tmp_path)
    node.entry(1)
    monkeypatch.setattr(executor, "_run_proc", lambda *a, **k: executor.ExecResult(
        success=False, output="secret thread text", error="secret thread text", failure=failure,
        exit_code=1, duration_seconds=1.0))
    config = node.config
    bead = Beads(config.tasks_path).create(title="t", description="d")
    [result] = topic_memory.update(config, None, task_id=bead.id, now=NOW, client=node.hub,
                                   reader=node.reader, sweeper=lambda *a: [])
    assert result.reason == f"model_failed: {failure}"


def test_egress_denial_is_its_own_category():
    assert topic_memory._failure_reason(EgressDenied("text")) == "model_failed: egress_denied"
    assert topic_memory._failure_reason(KeyError("text")) == "model_failed: KeyError"
