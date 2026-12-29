"""Agent-started actions from a topic record. Every name is fabricated."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
import yaml
from click.testing import CliRunner

from agentco_harness.beads import Beads, TaskStatus
from agentco_harness.cli import main
from agentco_harness.doctor import collect
from agentco_harness.ext import topic_actions, topic_memory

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


def make(tmp_path, model=None, **extra):
    node = Node(tmp_path)
    cfg = yaml.safe_load(node.config_path.read_text())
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
    assert bead.assigned_agent == "claude" and bead.status == TaskStatus.PENDING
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
