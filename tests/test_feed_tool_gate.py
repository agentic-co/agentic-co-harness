"""Every feed run is limited to its profile's tools, whatever the machine allows."""

from __future__ import annotations

import dataclasses
import json
import subprocess

import pytest

from agentco_harness import executor
from agentco_harness.ext import topic_memory
from agentco_harness.feeds import FeedFailure, PreflightOk, build_command, load_profile, run_feed
from agentco_harness.feeds.profile import TEMPLATES_DIR
from agentco_harness.inbox import handler as H

from .test_inbox_handler import NOW, ROUTES, Env, _real_cmd

SEND = "mcp__plugin_slack_slack__slack_send_message"
READ = "mcp__plugin_slack_slack__slack_read_thread"


def gate(cmd, tool, tool_input=None, transcript="/nowhere/session.jsonl"):
    """Run the hook the command line carries, as the CLI would: exit 0 lets the call through."""
    settings = json.loads(cmd[cmd.index("--settings") + 1])
    assert settings["disableAllHooks"] is False
    [hook] = settings["hooks"]["PreToolUse"]
    assert hook["matcher"] == "*"
    call = {"tool_name": tool, "tool_input": tool_input or {}, "transcript_path": transcript}
    return subprocess.run(["/bin/sh", "-c", hook["hooks"][0]["command"]], input=json.dumps(call),
                          capture_output=True, text=True).returncode


def assert_gated(runs, allowed=READ):
    """The machine's settings may allow a send; the hook still blocks it."""
    assert runs
    for cmd in runs:
        assert gate(cmd, SEND) == 2
        assert gate(cmd, "mcp__someone__else_entirely") == 2
        assert gate(cmd, "Bash") == 2
        assert gate(cmd, allowed) == 0
        assert gate(cmd, "ToolSearch") == 0 and gate(cmd, "StructuredOutput") == 0


def test_the_inbox_fetch_and_labelling_runs_are_gated(tmp_path):
    env = Env(tmp_path)
    runs: list = []
    inner = _real_cmd(env.rows, [])

    def capture(argv, **kw):
        if argv[-2:] != ["mcp", "list"]:
            runs.append(argv)
        return inner(argv, **kw)

    H.run_inbox_triage(type("B", (), {"id": "ac-test"})(), env.config, tasks_path=env.tasks, now=NOW,
                       preflight_fn=lambda profile: PreflightOk(server="s"), notifier=Env.Notifier(env.sent),
                       run_cmd=capture, triage_kwargs={"routes": ROUTES})
    assert len(runs) >= 3  # two containers and a labelling batch
    assert_gated(runs)


@pytest.fixture
def spawned(monkeypatch):
    """Every `claude -p` started through the default runner."""
    runs: list = []

    def fake(argv, **kw):
        if argv[-2:] == ["mcp", "list"]:
            return subprocess.CompletedProcess(argv, 0, "plugin:slack:slack: x - ✓ Connected\n", "")
        runs.append(argv)
        data = {"items": [], "next_cursor": None}
        return subprocess.CompletedProcess(argv, 0, json.dumps({"is_error": False, "structured_output": data}), "")

    monkeypatch.setattr(subprocess, "run", fake)
    return runs


def _source(tmp_path):
    return topic_memory.Source("slack", Env(tmp_path).config)


def _checked(monkeypatch, spawned):
    monkeypatch.undo()  # the gate itself is run for real
    assert_gated(spawned)


def test_a_thread_read_is_gated(tmp_path, spawned, monkeypatch):
    try:
        topic_memory.default_reader(_source(tmp_path), topic_memory.ItemRef(
            "slack", container="C1", thread_ts="1700000010.1", item_ts="1700000010.1"), NOW)
    except Exception:  # noqa: BLE001 - an empty answer may not be a thread
        pass
    _checked(monkeypatch, spawned)


def test_fetch_threads_is_gated(tmp_path, spawned, monkeypatch):
    env = Env(tmp_path)
    from agentco_harness.owed import open_feed
    from agentco_harness.ext.slack_inbox import OUTPUT_SCHEMA

    adapter = H.build_inbox_adapter(env.config, open_feed(env.config)(OUTPUT_SCHEMA), None, NOW)
    adapter.containers(["C1"])
    adapter.fetch_threads([("C1", f"{NOW.timestamp():.6f}")], include_parent=True)
    _checked(monkeypatch, spawned)


def test_a_sweep_is_gated(tmp_path, spawned, monkeypatch):
    topic_memory.default_sweeper(_source(tmp_path), {"C1"}, NOW, NOW)
    _checked(monkeypatch, spawned)


@pytest.mark.parametrize("kind", ["slack", "jira", "github", "ado", "outlook", "teams"])
def test_every_shipped_profile_allows_its_tools_and_nothing_it_denies(kind):
    profile = load_profile(TEMPLATES_DIR / f"{kind}.yaml")
    cmd = build_command(profile)
    assert gate(cmd, profile.allowed_tools[0]) == 0
    assert gate(cmd, profile.denied_tools[0]) == 2


def test_a_declared_draft_tool_is_the_only_one_a_drafting_profile_can_call():
    draft = "mcp__plugin_slack_slack__slack_send_message_draft"
    base = load_profile(TEMPLATES_DIR / "slack.yaml")
    profile = dataclasses.replace(base, allowed_tools=(draft,), write_allowed_ack={draft: "places a draft"},
                                  denied_tools=(SEND,))
    cmd = build_command(profile)
    assert gate(cmd, draft) == 0
    assert gate(cmd, SEND) == 2 and gate(cmd, READ) == 2


def test_a_run_may_read_only_a_listed_tools_saved_result(tmp_path):
    cmd = build_command(load_profile(TEMPLATES_DIR / "slack.yaml"))
    project = tmp_path / "project"
    transcript = str(project / "s1.jsonl")
    results = project / "s2" / "tool-results"  # the id differs from the session's
    saved = "mcp-plugin_slack_slack-slack_read_thread-abc.txt"

    def read(path):
        return gate(cmd, "Read", {"file_path": str(path)}, transcript)

    assert read(results / saved) == 0
    assert read(results / "toolu_123.txt") == 2  # some other tool's output
    assert read(results / "mcp-mail-search-abc.txt") == 2
    assert read(tmp_path / "other" / "s2" / "tool-results" / saved) == 2  # another project
    assert read(project / "s2.jsonl") == 2
    assert read("/etc/hosts") == 2
    results.mkdir(parents=True)
    (results / saved).symlink_to("/etc/hosts")
    assert read(results / saved) == 2


def test_no_run_where_the_gate_cannot_be_enforced(tmp_path, monkeypatch):
    managed = tmp_path / "managed-settings.json"
    managed.write_text('{"disableAllHooks": true}')
    monkeypatch.setattr(executor, "MANAGED_SETTINGS", (managed,))
    result = run_feed(load_profile(TEMPLATES_DIR / "slack.yaml"), "p",
                      run_cmd=lambda *a, **k: pytest.fail("ran"))
    assert isinstance(result, FeedFailure) and "hooks off" in result.reason
