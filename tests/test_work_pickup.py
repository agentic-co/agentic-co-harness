"""Answers on work items, and what the node does with them. Every name is fabricated."""

from __future__ import annotations

import json
import re

import pytest
import yaml
from click.testing import CliRunner

from agentco_harness import executor
from agentco_harness.beads import Beads, TaskStatus
from agentco_harness.cli import main
from agentco_harness.config import Config
from agentco_harness.ext import topic_actions, topic_memory, work_pickup
from agentco_harness.hub_client import HubClient, HubRefusal
from agentco_harness.hub_sync import SYNC_KEY
from agentco_harness.orchestrator import Orchestrator
from agentco_harness.ritual import gather

from .test_topic_actions import connect

ACT = '{"class": "act", "work": "prepare"}'
CODE = '{"class": "act", "work": "code"}'


class Model:
    def __init__(self, reply=ACT):
        self.reply, self.prompts = reply, []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        return self.reply


class Node:
    def __init__(self, root, *, on=True, hub_url=None, extensions=True):
        self.root = root
        cfg = {"tasks_path": str(root / "tasks.jsonl"), "extension_settings": {}}
        if on:
            cfg["extension_settings"]["work_pickup"] = {"enabled": True}
        if extensions:
            cfg["extensions"] = [topic_actions.EXTENSION]
        (root / "inbox-state").mkdir()
        self.state = root / "inbox-state"
        [inbox], _ = connect(self, "slack")
        cfg["extension_settings"]["topic_memory"] = {"inboxes": [inbox]}
        if hub_url:
            cfg["hub"] = {"url": hub_url, "actor": "rt", "human": "dana"}
        else:
            cfg["hub"] = {"human": "dana"}
        self.path = root / "config.yaml"
        self.path.write_text(yaml.safe_dump(cfg))

    @property
    def config(self):
        return Config.load(str(self.path))

    @property
    def beads(self):
        return Beads(self.config.tasks_path)

    def cli(self, *args):
        return CliRunner().invoke(main, ["-c", str(self.path), "work", *args])

    def item(self, title="Vendor Alpha renewal", body="Which plan? https://x.example/plan",
             source="work-cli", metadata=None):
        return self.beads.create(title=title, description=body, assigned_to="human:dana",
                                 source=source, metadata=metadata).id

    def answer(self, ref, text):
        got = self.cli("answer", ref, text)
        assert got.exit_code == 0, got.output

    def answer_locally(self, ref, text):
        """An answer as the hub sync leaves it on a bead."""
        self.beads.annotate(ref, {"work_answers": [{"text": text, "option": None, "by": "dana",
                                                    "at": "2030-01-15T12:00:00+00:00"}]})

    def run(self, model, **kw):
        return work_pickup.run(self.config, model=model, **kw)[0]

    def agent_beads(self):
        return [b for b in self.beads.list() if b.assigned_agent]


@pytest.mark.parametrize("reply,kind", [
    ('{"class": "noted"}', "noted"), ('{"class": "owner_only"}', "owner_only"),
    ("sure", "noted"), ('{"class": "act"}', "noted"), ('{"class": "act", "work": "deploy"}', "noted"),
    ("[1]", "noted")])
def test_only_act_files(tmp_path, reply, kind):
    node = Node(tmp_path)
    ref = node.item()
    node.answer(ref, "Look into it")
    model = Model(reply)
    assert node.run(model) == [f"{ref}: {kind}, nothing filed"]
    assert not node.agent_beads() and node.beads.get(ref).status == TaskStatus.PENDING
    assert node.run(model) == [] and len(model.prompts) == 1


@pytest.mark.parametrize("reply,agent", [(ACT, "topic-reader"), (CODE, "claude")])
def test_act_files_one_bead_however_many_cycles(tmp_path, reply, agent):
    node = Node(tmp_path)
    ref = node.item()
    node.answer(ref, "Compare the two plans for me")
    node.run(Model(reply))
    node.run(Model(reply))
    [bead] = node.agent_beads()
    assert bead.assigned_agent == agent
    for text in ("Compare the two plans for me", "Vendor Alpha renewal", "https://x.example/plan"):
        assert text in bead.description
    assert node.beads.get(ref).metadata["work_pickup"]["bead"] == bead.id
    assert bead.metadata["work_pickup"]["work"] == ref


@pytest.mark.parametrize("answer", ["Send it to them", "yes, merge and deploy", "pay the invoice",
                                    "Delete the old draft", "post it in the channel"])
def test_a_send_request_is_the_owners_whatever_the_model_says(tmp_path, answer):
    node = Node(tmp_path)
    ref = node.item()
    node.answer(ref, answer)
    assert node.run(Model(ACT)) == [f"{ref}: owner_only, nothing filed"] and not node.agent_beads()


def test_the_check_covers_the_whole_bead_description(tmp_path):
    node = Node(tmp_path)
    ref = node.item(body="Send the contract to Vendor Alpha")
    node.answer(ref, "go ahead")
    assert node.run(Model(ACT)) == [f"{ref}: owner_only, nothing filed"] and not node.agent_beads()


def test_off_by_default(tmp_path):
    node = Node(tmp_path, on=False)
    ref = node.item()
    node.answer(ref, "Research it")
    Orchestrator(node.config).cycle(force=True)
    assert not node.agent_beads()
    assert node.cli("pickup").exit_code == 1
    assert topic_actions.AGENT and not work_pickup.enabled(node.config)


def test_a_dry_run_changes_nothing(tmp_path, monkeypatch):
    node = Node(tmp_path, on=False)
    ref = node.item()
    node.answer(ref, "Research it")
    monkeypatch.setattr(topic_memory, "default_model", lambda *a: Model())
    got = node.cli("pickup", "--dry-run")
    assert got.exit_code == 0 and f"{ref}: act, would file a prepare bead" in got.output
    assert not node.agent_beads() and "work_pickup" not in node.beads.get(ref).metadata


def test_no_enforceable_policy_files_nothing_and_tries_again(tmp_path):
    node = Node(tmp_path, extensions=False)
    ref = node.item()
    node.answer(ref, "Research it")
    assert "not filed" in node.run(Model())[0] and not node.agent_beads()
    assert "not filed" in node.run(Model())[0]


@pytest.mark.parametrize("source,metadata", [
    ("owed-reply", {"owed_reply": {"inbox": "slack"}}),  # inbox entries, PR-bot comments
    ("ritual", {"ritual_key": "standup:x", "work_kind": "decision"}),  # meetings, briefs
    ("rca", {"rca_for": "ac-1"}),
    ("hub", {"origin": "runtime", SYNC_KEY: {"item_id": "w-1", "direction": "down"}}),
    ("recurring", None), (None, None),
    ("work-cli", {"owed_reply": {}}), ("manual", {"origin": "hub"}),
    ("manual", {SYNC_KEY: {"direction": "down"}})])
def test_someone_elses_text_only_reaches_a_read_only_bead(tmp_path, source, metadata):
    node = Node(tmp_path)
    ref = node.item(body="Fix the date parser", source=source, metadata=metadata)
    node.answer_locally(ref, "yes, implement it")
    said = node.run(Model(CODE))
    assert said and all(b.assigned_agent == "topic-reader" for b in node.agent_beads())
    assert len(node.agent_beads()) == 1


@pytest.mark.parametrize("source", ["work-cli", "manual"])
def test_this_nodes_own_item_may_start_ordinary_code_work(tmp_path, source):
    node = Node(tmp_path)
    ref = node.item(body="Fix the date parser", source=source)
    node.answer(ref, "yes, implement it")
    node.run(Model(CODE))
    assert [b.assigned_agent for b in node.agent_beads()] == ["claude"]


def test_a_finished_preparation_waits_for_the_owner(tmp_path):
    node = Node(tmp_path)
    ref = node.item()
    node.answer(ref, "Research it")
    node.run(Model())
    [bead] = node.agent_beads()
    node.beads.complete(bead.id, result=json.dumps({"type": "result", "result": "Plan two is cheaper. More."}))
    model = Model()
    assert node.run(model) == [f"{ref}: prepared by {bead.id}, waiting for your review"]
    assert node.run(model) == [] and not model.prompts
    item = node.beads.get(ref)
    assert item.status == TaskStatus.PENDING and len(node.agent_beads()) == 1
    mine = item.metadata["work_answers"][-1]
    assert mine["by"] == "topic-reader" and f"work-pickup/{bead.id}.md" in mine["text"]
    assert "More." in (node.root / "work-pickup" / f"{bead.id}.md").read_text()
    assert "waiting for your review" in node.cli("list").output
    [source] = gather(node.config, "standup", "2030-01-15")["sources"]
    assert "waiting for your review" in source["text"]
    node.answer(ref, "thanks, noted")
    assert node.run(Model('{"class": "noted"}')) == [f"{ref}: noted, nothing filed"]
    assert node.cli("done", ref).exit_code == 0 and node.beads.get(ref).status == TaskStatus.DONE


def test_the_classification_run_keeps_no_record_and_runs_no_hooks(tmp_path, monkeypatch):
    node = Node(tmp_path)
    ref = node.item()
    node.answer(ref, "Research it")
    seen = []

    def fake(cmd, prompt, timeout, claude_bin, **kw):
        seen.append(cmd)
        return executor.ExecResult(success=True, output=json.dumps({"result": '{"class": "noted"}'}),
                                   exit_code=0, duration_seconds=1.0, error=None)

    monkeypatch.setattr(executor, "_run_proc", fake)
    work_pickup.run(node.config)
    [cmd] = seen
    assert "--safe-mode" in cmd and "--no-session-persistence" in cmd and cmd[cmd.index("--tools") + 1] == ""


def test_a_code_bead_waits_for_verification_like_any_other(tmp_path):
    node = Node(tmp_path)
    ref = node.item(body="Fix the date parser")
    node.answer(ref, "Yes, do it")
    node.run(Model(CODE))
    [bead] = node.agent_beads()
    claimed = node.beads.claim(bead.id, "claude")
    node.beads.report_result(bead.id, claimed.lease_attempt, TaskStatus.DONE, result="patched")
    assert node.beads.get(bead.id).status == TaskStatus.AWAITING_VERIFY
    assert node.run(Model()) == [] and node.beads.get(ref).status == TaskStatus.PENDING


def test_the_cycle_picks_up_when_switched_on(tmp_path, monkeypatch):
    node = Node(tmp_path)
    ref = node.item()
    node.answer(ref, "Research it")
    monkeypatch.setattr(topic_memory, "default_model", lambda *a: Model('{"class": "noted"}'))
    Orchestrator(node.config).cycle(force=True)
    assert node.beads.get(ref).metadata["work_pickup"]["class"] == "noted"


def test_a_later_owner_only_answer_keeps_the_item_open(tmp_path):
    node = Node(tmp_path)
    ref = node.item()
    node.answer(ref, "Research it")
    node.run(Model())
    node.answer(ref, "hold on, I must decide")
    node.run(Model('{"class": "owner_only"}'))
    node.beads.complete(node.agent_beads()[0].id, result="findings")
    node.run(Model())
    assert node.beads.get(ref).status == TaskStatus.PENDING


def test_a_failed_bead_leaves_the_item_open_and_the_ritual_says_so(tmp_path):
    node = Node(tmp_path)
    ref = node.item()
    node.answer(ref, "Research it")
    node.run(Model())
    [bead] = node.agent_beads()
    node.beads.fail(bead.id, "boom")
    assert node.run(Model()) == [f"{ref}: agent bead {bead.id} failed; the item stays open"]
    assert node.run(Model()) == [] and node.beads.get(ref).status == TaskStatus.PENDING
    [source] = gather(node.config, "standup", "2030-01-15")["sources"]
    assert f"pickup: agent bead {bead.id} failed" in source["text"]
    assert "failed" in node.cli("list").output


def test_answer_show_and_list_without_a_hub(tmp_path):
    node = Node(tmp_path)
    ref = node.item()
    node.answer(ref, "The second plan")
    [row] = json.loads(node.cli("list", "--json").output)
    assert row["answers"][0]["text"] == "The second plan" and row["answeredAt"]
    assert "The second plan" in node.cli("show", ref).output
    assert node.cli("answer", ref, "x" * 2001).exit_code == 1
    assert node.cli("answer", ref, "ok", "--option", "Nope").exit_code == 1


# -- with a hub ------------------------------------------------------------------------


@pytest.fixture
def hub(monkeypatch):
    """The client's transport, kept in memory: items, and the answer route."""
    items: dict = {}
    calls: list = []
    old = {"on": False}

    def request(self, method, path, payload=None, query=None):
        calls.append((method, path, payload))
        if path == "/hub":
            return {"hubId": "hub-1"}
        if (method, path) == ("POST", "/work"):
            item = {"id": f"w-{len(items) + 1}", "title": payload["title"], "status": "pending", "leased_by": None,
                    "assigned_agent": payload.get("assignedAgent"), "natural_key": payload.get("naturalKey"),
                    "result": None, "metadata": dict(payload.get("metadata") or {})}
            items[item["id"]] = item
            return {"item": item}
        if (method, path) == ("GET", "/work"):
            return {"items": list(items.values())}
        m = re.fullmatch(r"/work/(w-\d+)(/\w+)?", path)
        if m and m.group(2) == "/answer":
            if old["on"]:
                raise HubRefusal("http_404", '{"detail":"Not Found"}', http_status=404)
            meta = items[m.group(1)]["metadata"]
            meta.setdefault("answers", []).append(
                {"text": payload["text"], "option": payload.get("option"), "by": "rt",
                 "at": f"2030-01-15T12:00:0{len(meta['answers']) if 'answers' in meta else 0}+00:00"})
            meta["answered_at"] = meta["answers"][-1]["at"]
            return {"state": "accepted", "item": items[m.group(1)]}
        if m and m.group(2) == "/resolve":
            items[m.group(1)].update(status="done", result=payload.get("result"))
            return {"state": "accepted", "item": items[m.group(1)]}
        if m and method == "GET":
            return {"item": items[m.group(1)]}
        raise AssertionError((method, path))

    monkeypatch.setattr(HubClient, "_request", request)
    monkeypatch.setenv("AGENTCO_HUB_SECRET", "s3cret")
    items["w-9"] = {"id": "w-9", "title": "Filed by another node", "status": "pending", "leased_by": None,
                    "assigned_agent": "dana", "natural_key": "rt:other:1", "result": None, "metadata": {}}
    return items, calls, old


def test_an_item_another_node_filed_is_answered_and_the_result_comes_back(tmp_path, hub):
    items, calls, _ = hub
    node = Node(tmp_path, hub_url="http://127.0.0.1:1")
    node.answer("w-9", "Research it")  # no local bead yet
    assert ("POST", "/work/w-9/answer", {"text": "Research it"}) in calls
    assert "Research it" in node.cli("show", "w-9").output
    from agentco_harness.hub_sync import sync
    from agentco_harness.hub_client import client_from_config
    sync(client_from_config(node.config), node.beads, "dana")
    node.run(Model(CODE))
    [bead] = node.agent_beads()
    assert bead.assigned_agent == "topic-reader"  # not written by this node
    node.beads.complete(bead.id, result="findings")
    said, closed = work_pickup.run(node.config, model=Model())
    assert not closed and "waiting for your review" in said[0]
    assert items["w-9"]["status"] == "pending"
    assert items["w-9"]["metadata"]["answers"][-1]["text"].startswith("[agent result]")
    model = Model()
    assert node.run(model) == [] and not model.prompts


def test_an_old_hub_is_one_clear_line(tmp_path, hub):
    items, _, old = hub
    old["on"] = True
    node = Node(tmp_path, hub_url="http://127.0.0.1:1")
    got = node.cli("answer", "w-9", "ok")
    assert got.exit_code == 1 and "no `work answer` yet" in got.output and "Traceback" not in got.output
    ref = node.item()
    got = node.cli("answer", ref, "ok")
    assert got.exit_code == 1 and "no `work answer` yet" in got.output
