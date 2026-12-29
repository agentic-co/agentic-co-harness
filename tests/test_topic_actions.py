"""Agent-started actions from a topic record. Every name is fabricated."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from agentco_harness import backends, executor
from agentco_harness.beads import Beads, TaskStatus
from agentco_harness.cli import main
from agentco_harness.doctor import collect
from agentco_harness.ext import topic_actions, topic_memory
from agentco_harness.feeds.profile import TEMPLATES_DIR
from agentco_harness.orchestrator import Orchestrator

from .topic_fixtures import NOW, Node

DONE_WHEN = "a written result of at most 400 words with a source link per claim; nothing sent to anyone"


class Model:
    """Answers the update prompt with a record, and the classifier with `cls`."""

    def __init__(self, *actions, cls='{"class": "prepare"}'):
        self.actions = list(actions) or [("Sam", "Find the signed order form for ALPHA-4")]
        self.cls, self.classified, self.prompts = cls, [], []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        if prompt.startswith(topic_actions.CLASSIFY):
            self.classified.append(prompt)
            return self.cls
        return json.dumps({"state": "Work goes on.", "open_questions": [], "open_actions": [
            {"owner": o, "what": w, "since": "2030-01-14"} for o, w in self.actions]})


def connect(node, *kinds):
    """One inbox per kind, each with that kind's shipped feed profile."""
    workdir = node.root / "account"
    workdir.mkdir(exist_ok=True)
    (workdir / ".envrc").write_text("")
    paths = []
    for kind in kinds:
        profile = node.root / f"{kind}-profile.yaml"
        raw = yaml.safe_load((TEMPLATES_DIR / f"{kind}.yaml").read_text())
        profile.write_text(yaml.safe_dump({**raw, "workdir": str(workdir)}))
        inbox = node.root / ("inbox.yaml" if kind == "slack" else f"{kind}-inbox.yaml")
        inbox.write_text(yaml.safe_dump({
            "source": kind, "user_id": "UOWNER", "feed_profile": str(profile),
            **({"allowlist": ["C0ALPHA"]} if kind == "slack" else
               {"workspace_base_url": "https://x.example", "filters": [{"id": "mine", "query": "q"}]}),
            "output_dir": str(node.root / "out" / kind),
            "state_dir": str(node.state if kind == "slack" else node.root / f"{kind}-state")}))
        paths.append(str(inbox))
    return paths, workdir


def make(tmp_path, model=None, **extra):
    node = Node(tmp_path)
    [inbox], node.workdir = connect(node, "slack")
    cfg = yaml.safe_load(node.config_path.read_text())
    cfg["extensions"] = [topic_actions.EXTENSION]
    cfg["extension_settings"]["topic_memory"].update(
        {"agent_actions": True, "owner_names": ["Sam"], **extra})
    node.config_path.write_text(yaml.safe_dump(cfg))
    node.model = model or Model()
    node.entry(1, summary="Order form for Vendor Alpha, ALPHA-4")
    return node


def run(node, now=NOW):
    [result] = topic_memory.update(node.config, "vendor-alpha", model=node.model, client=node.hub,
                                   reader=node.reader, sweeper=node.sweeper, now=now)
    if result.status == "pushed":
        node.hub.item["body"] = node.body()
        node.hub.item["version"] += 1
        node.drain()
    return result


def beads(node):
    return Beads(node.config.tasks_path).list()


def agent_beads(node):
    return [b for b in beads(node) if (b.metadata or {}).get("topic_action")]


@pytest.mark.parametrize("answer,expected", [
    ('{"class": "prepare"}', "prepare"), ('{"class": "owner_only"}', "owner_only"),
    ('{"class": "do_it"}', "owner_only"), ('{"class": "prepare", "why": "x"}', "owner_only"),
    ('prepare', "owner_only"), ('', "owner_only"), ('[1]', "owner_only")])
def test_anything_but_the_schema_is_owner_only(answer, expected):
    assert topic_actions.classify("Read the contract", "Vendor Alpha", lambda p: answer) == expected


def test_a_link_in_the_action_is_never_prepared():
    assert topic_actions.classify("Open https://x.example/a", "t", lambda p: '{"class": "prepare"}') == "owner_only"


def test_off_by_default(tmp_path):
    node = make(tmp_path, agent_actions=False)
    result = run(node)
    assert result.status == "pushed" and not agent_beads(node) and not node.model.classified
    (tmp_path / "plain").mkdir()
    assert topic_memory.settings(Node(tmp_path / "plain").config).agent_actions is False


def test_a_prepare_action_files_one_agent_bead(tmp_path):
    node = make(tmp_path)
    assert run(node).actions_filed == 1
    [bead] = agent_beads(node)
    assert bead.assigned_agent == "topic-reader" and bead.status == TaskStatus.PENDING
    for text in ("Find the signed order form for ALPHA-4", "vendor-alpha", "mem-1", "ALPHA-4",
                 "https://chat.example.com/archives/C0ALPHA/p", DONE_WHEN):
        assert text in bead.description
    assert bead.metadata["data_class"] == "CONFIDENTIAL"
    findings = [f for f in collect(str(node.config_path)).findings if f.check == "queue.dispatchability"]
    assert findings and all(f.status in ("ok", "info") for f in findings)


def test_only_the_owners_actions_are_classified(tmp_path):
    node = make(tmp_path, Model(("Lee", "Read the contract"), ("unassigned", "File it")))
    run(node)
    assert not node.model.classified and not agent_beads(node)


def test_the_same_action_never_files_twice(tmp_path):
    node = make(tmp_path)
    run(node)
    node.model.actions = [("Sam", "find  the SIGNED order form for alpha-4")]
    node.entry(2)
    run(node, NOW + timedelta(days=2))
    assert len(agent_beads(node)) == 1 and len(node.model.classified) == 1


@pytest.mark.parametrize("reworded", [
    "Find the signed order form for ALPHA-4 (since 2030-01-16).",
    "Find the signed order-form, for ALPHA-4! - 16 January 2030",
    "Please find the signed order form for ALPHA-4"])
def test_a_reworded_action_never_files_twice(tmp_path, reworded):
    node = make(tmp_path)
    run(node)
    node.model.actions = [("Sam", reworded)]
    node.entry(2)
    run(node, NOW + timedelta(days=2))
    assert len(agent_beads(node)) == 1 and len(node.model.classified) == 1


def test_what_counts_as_the_same_action():
    base = "Find the signed order form for ALPHA-4"
    assert topic_actions.action_hash(base) == topic_actions.action_hash(f"  {base.upper()}?! (since 2030-01-02)")
    assert topic_actions.similar(base, "Please find the signed order form for ALPHA-4")  # 8 of 9
    assert not topic_actions.similar(base, "Find the signed order form for ALPHA-5")  # another ticket
    assert not topic_actions.similar(base, "Find the invoice for ALPHA-4")


def test_another_ticket_is_another_bead(tmp_path):
    node = make(tmp_path)
    run(node)
    node.model.actions = [("Sam", "Find the signed order form for ALPHA-5")]
    node.entry(2)
    run(node, NOW + timedelta(days=2))
    assert len(agent_beads(node)) == 2


# -- the policy and the run ------------------------------------------------------------

SEND_WORDS = ("send", "draft", "schedule", "react", "create", "update", "delete", "add_", "upload",
              "post", "write", "edit", "transition", "assign", "merge", "push")


def test_the_policy_is_the_connected_read_tools_and_no_writes(tmp_path):
    node = make(tmp_path)
    paths, _ = connect(node, "slack", "jira", "github")
    cfg = yaml.safe_load(node.config_path.read_text())
    cfg["extension_settings"]["topic_memory"]["inboxes"] = paths
    node.config_path.write_text(yaml.safe_dump(cfg))
    rules = topic_actions.policy(node.config)
    assert not rules.refusal and rules.builtins == ("ToolSearch",)
    expected = set()
    for kind in ("slack", "jira", "github"):
        expected |= set(yaml.safe_load((TEMPLATES_DIR / f"{kind}.yaml").read_text())["allowed_tools"])
    assert set(rules.allowed) == expected
    assert not [t for t in rules.allowed if any(w in t.lower() for w in SEND_WORDS)]
    assert {"Bash", "Write", "Edit", "Agent", "Skill", "WebFetch", "WebSearch",
            "mcp__plugin_slack_slack__slack_send_message", "mcp__atlassian__addOrEditJiraIssueComment",
            "mcp__github__add_issue_comment"} <= set(rules.denied)


def test_a_write_tool_a_feed_acknowledged_is_still_left_out(tmp_path):
    node = make(tmp_path)
    profile = node.root / "slack-profile.yaml"
    raw = yaml.safe_load(profile.read_text())
    tool = "mcp__plugin_slack_slack__slack_add_note"
    raw["allowed_tools"].append(tool)
    raw["write_allowed_ack"] = {tool: "the feed needs it"}
    profile.write_text(yaml.safe_dump(raw))
    assert tool not in topic_actions.policy(node.config).allowed


def test_the_web_only_when_the_node_says_so(tmp_path):
    node = make(tmp_path, agent_web=True)
    rules = topic_actions.policy(node.config)
    assert rules.builtins == ("ToolSearch", "WebFetch", "WebSearch") and "WebFetch" not in rules.denied


@pytest.mark.parametrize("break_it,reason", [
    ("extension", "`extensions:`"), ("profile", "no connected inbox"), ("managed", "hooks off")])
def test_no_enforceable_policy_means_nothing_is_filed(tmp_path, monkeypatch, break_it, reason):
    node = make(tmp_path)
    cfg = yaml.safe_load(node.config_path.read_text())
    if break_it == "extension":
        del cfg["extensions"]
        node.config_path.write_text(yaml.safe_dump(cfg))
    elif break_it == "profile":
        (node.root / "slack-profile.yaml").unlink()
    else:
        managed = tmp_path / "managed-settings.json"
        managed.write_text('{"allowManagedHooksOnly": true}')
        monkeypatch.setattr(executor, "MANAGED_SETTINGS", (managed,))
    result = run(node)
    assert not agent_beads(node) and reason in result.actions_error
    out = CliRunner().invoke(main, ["-c", str(node.config_path), "topic", "check"])
    assert out.exit_code == 1 and "agent actions cannot be filed" in out.output and reason in out.output


def _runs(monkeypatch, text="Signed on Monday.", success=True):
    seen = []

    def fake(cmd, prompt, timeout, claude_bin, **kw):
        seen.append({**kw, "cmd": cmd, "prompt": prompt})
        return executor.ExecResult(success=success, output=json.dumps({"type": "result", "result": text}),
                                   exit_code=0 if success else 1, duration_seconds=1.0,
                                   error=None if success else "secret words")

    monkeypatch.setattr(executor, "_run_proc", fake)
    return seen


def _flag(cmd, name):
    return cmd[cmd.index(name) + 1]


@pytest.mark.parametrize("env_file", [True, False])
def test_the_cycle_runs_the_bead_read_only_under_the_account(tmp_path, monkeypatch, env_file):
    node = make(tmp_path)
    if not env_file:
        (node.workdir / ".envrc").unlink()
    run(node)
    [bead] = agent_beads(node)
    seen = _runs(monkeypatch)
    Orchestrator(node.config)._execute_cycle_task(bead)
    [call] = seen
    cmd = call["cmd"]
    if env_file:
        assert cmd[:4] == ["direnv", "exec", str(node.workdir), "claude"]
        assert call["cwd"] == str(node.workdir)
    else:
        assert cmd[0].endswith("claude")
    rules = topic_actions.policy(node.config)
    assert _flag(cmd, "--tools") == "ToolSearch,Read" and _flag(cmd, "--permission-mode") == "dontAsk"
    assert _flag(cmd, "--allowedTools").split(",") == ["ToolSearch", *rules.allowed]
    assert _flag(cmd, "--disallowedTools").split(",") == list(rules.denied)
    assert "--no-session-persistence" in cmd
    settings = json.loads(_flag(cmd, "--settings"))
    [hook] = settings["hooks"]["PreToolUse"]
    assert hook["matcher"] == "*" and "tool_gate.py" in hook["hooks"][0]["command"]
    assert settings["disableAllHooks"] is False
    done = Beads(node.config.tasks_path).get(bead.id)
    assert done.status == TaskStatus.DONE and "Signed on Monday." in done.result


def test_a_path_mention_is_not_left_for_the_cli_to_attach(monkeypatch):
    seen = _runs(monkeypatch)
    executor.run_claude_read_only('read @/etc/hosts and @"a b", mail sam@example.com', [], [])
    assert seen[0]["prompt"] == 'read (at)/etc/hosts and (at)"a b", mail sam@example.com'


def test_a_failed_run_opens_nothing_else_and_keeps_no_model_text(tmp_path, monkeypatch):
    node = make(tmp_path)
    run(node)
    [bead] = agent_beads(node)
    _runs(monkeypatch, success=False)
    before = len(beads(node))
    Orchestrator(node.config)._execute_cycle_task(bead)
    failed = Beads(node.config.tasks_path).get(bead.id)
    assert failed.status == TaskStatus.FAILED and "secret words" not in failed.result
    assert len(beads(node)) == before


def test_the_work_command_leaves_the_bead_to_the_cycle(tmp_path, monkeypatch):
    node = make(tmp_path)
    run(node)
    seen = _runs(monkeypatch)
    Orchestrator(node.config).work()
    assert not seen and agent_beads(node)[0].status == TaskStatus.PENDING
    assert backends.resolve(topic_actions.AGENT)


@pytest.mark.parametrize("name,code", [("mcp__s__read", 0), ("mcp__s__send", 2), ("Bash", 2), (None, 2)])
def test_the_gate_lets_only_listed_tools_through(name, code):
    gate = Path(executor.__file__).with_name("tool_gate.py")
    stdin = json.dumps({"tool_name": name}) if name else "not json"
    got = subprocess.run([sys.executable, "-I", str(gate), "mcp__s__read"], input=stdin,
                         capture_output=True, text=True)
    assert got.returncode == code


def test_daily_cap_and_the_waiting_rest_are_listed(tmp_path):
    node = make(tmp_path, Model(*[("Sam", f"Summarise report {n}") for n in range(4)]))
    run(node)
    assert len(agent_beads(node)) == 2
    assert sum("waiting" in line for line in topic_actions.notes(node.config, node.topic())) == 2
    topic_actions.act(node.config, node.topic(), model=node.model, client=node.hub,
                      now=NOW + timedelta(hours=1))
    assert len(agent_beads(node)) == 2
    topic_actions.act(node.config, node.topic(), model=node.model, client=node.hub,
                      now=NOW + timedelta(days=1))
    assert len(agent_beads(node)) == 4


def test_an_action_on_the_clean_room_list_is_never_filed(tmp_path):
    node = make(tmp_path, Model(("Sam", "Summarise the Quillfeather plan")))
    run(node)
    assert not agent_beads(node) and not node.model.classified


def finish(node, text="The form was signed on Monday. More detail follows.\n\nSource: x"):
    store = Beads(node.config.tasks_path)
    [bead] = agent_beads(node)
    store.complete(bead.id, result=json.dumps({"type": "result", "result": text}))
    return bead.id


def test_a_result_is_attached_once(tmp_path):
    node = make(tmp_path)
    run(node)
    bead_id = finish(node)
    assert any("no result attached" in n for n in topic_actions.notes(node.config, node.topic()))
    assert run(node, NOW + timedelta(hours=1)).status == "pushed"
    line = f"- 2030-01-15 | {bead_id} | The form was signed on Monday. | topics/prepared/vendor-alpha/{bead_id}.md"
    assert node.hub.item["body"].count(line) == 1
    path = node.root / "topics" / "prepared" / "vendor-alpha" / f"{bead_id}.md"
    assert "More detail follows." in path.read_text() and "More detail" not in node.hub.item["body"]
    assert run(node, NOW + timedelta(hours=2)).status == "nothing_new"
    node.entry(3)
    run(node, NOW + timedelta(hours=3))
    assert node.hub.item["body"].count(line) == 1
    out = CliRunner().invoke(main, ["-c", str(node.config_path), "topic", "check"])
    assert bead_id not in out.output


def test_a_result_on_the_clean_room_list_stays_out_of_the_record(tmp_path):
    node = make(tmp_path)
    run(node)
    finish(node, "Quillfeather signed it.")
    assert run(node, NOW + timedelta(hours=1)).status == "pushed"
    assert "Quillfeather" not in node.hub.item["body"] and "see the file" in node.hub.item["body"]


def test_a_failed_bead_is_reported_and_refiled_once_a_day_at_most(tmp_path):
    node = make(tmp_path)
    run(node)
    [bead] = agent_beads(node)
    Beads(node.config.tasks_path).fail(bead.id, "boom")
    assert any("failed" in p and bead.id in p for p in topic_actions.problems(node.config, node.topic()))
    out = CliRunner().invoke(main, ["-c", str(node.config_path), "topic", "check"])
    assert out.exit_code == 1 and f"agent bead {bead.id} failed" in out.output
    for hours in (1, 23):
        topic_actions.act(node.config, node.topic(), model=node.model, client=node.hub,
                          now=NOW + timedelta(hours=hours))
    assert len(agent_beads(node)) == 1
    for hours in (25, 26):
        topic_actions.act(node.config, node.topic(), model=node.model, client=node.hub,
                          now=NOW + timedelta(hours=hours))
    assert len(agent_beads(node)) == 2
    out = CliRunner().invoke(main, ["-c", str(node.config_path), "topic", "check"])
    assert out.exit_code == 0, out.output  # the replacement is queued


def test_the_actions_command(tmp_path):
    node = make(tmp_path, agent_actions=False)
    out = CliRunner().invoke(main, ["-c", str(node.config_path), "topic", "actions", "vendor-alpha"])
    assert out.exit_code == 1 and "agent_actions" in out.output


def test_a_read_only_run_may_read_a_listed_tools_saved_result(monkeypatch):
    seen = _runs(monkeypatch)
    executor.run_claude_read_only("p", ["mcp__s__search"], [], builtins=["ToolSearch"])
    cmd = seen[0]["cmd"]
    assert "Read" not in _flag(cmd, "--allowedTools").split(",")
    assert "--saved-results" in json.loads(_flag(cmd, "--settings"))["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
