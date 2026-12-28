"""Owed replies (`agentic-co owed`, `asops/owed-replies/`). Fabricated data, fake feed and model.

What would fail if this were dishonest: a loop filed twice; an answered loop left open, or an
unanswered one closed; a draft made when nobody asked for one; a thread that could not be read
looking handled; the model being given tools, or anything being sent.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from agentco_harness import backends, egress, executor, owed
from agentco_harness.beads import Beads, TaskStatus
from agentco_harness.cli import main
from agentco_harness.config import Config
from agentco_harness.feeds import FeedFailure, FeedResult
from agentco_harness.inbox.brief import BriefEntry
from agentco_harness.inbox.daily import AssignedTracker
from agentco_harness.inbox.ledger import OpenLoopLedger
from agentco_harness.owed_sources import ItemRef, get_owed_source
from tests.test_hub_sync import SECRET, hub  # noqa: F401  (the fake hub fixture)

ASOP_DIR = Path(__file__).resolve().parent.parent / "asops" / "owed-replies"
THREAD = "please can you confirm whether the acme export ships on friday or slips"


@pytest.fixture(autouse=True)
def _backend():
    backends.register_executor_backend(owed.BACKEND, owed.execute, route="NATIVE", egress_checked=False)
    yield
    backends.EXECUTOR_BACKENDS.pop(owed.BACKEND, None)
    egress.AGENT_ROUTE.pop(owed.BACKEND, None)


class Fake:
    """The feed and the model. Records what each was asked."""

    def __init__(self):
        self.reads: list[str] = []
        self.prompts: list[str] = []
        self.read_error = ""
        self.answer = {"ask": "status", "needs_human": False, "missing": "",
                       "draft": "It ships Friday.", "unverified": ["the Friday date"],
                       "evidence": [{"claim": "they asked about the ship date", "source": "message 1"}]}

    def open_feed(self, inbox):
        def opener(schema):
            def run(prompt):
                self.reads.append(prompt)
                if self.read_error:
                    return FeedFailure(self.read_error)
                if inbox.source == "jira":
                    return FeedResult({"title": "Export", "requester": "Sam", "description": "ship it?",
                                       "comments": [{"author": "Sam", "text": THREAD}], "links": ["PROJ-2"]})
                return FeedResult({"items": [{"id": "1", "author": "U2", "author_name": "Sam", "ts": "1000.1",
                                              "permalink": "", "text": THREAD}]})
            return run
        return opener

    def model(self, config, bead, prompt, tier, timeout):
        self.prompts.append(prompt)
        return self.answer if isinstance(self.answer, str) else json.dumps(self.answer)


@pytest.fixture
def fake(monkeypatch):
    f = Fake()
    monkeypatch.setattr(owed, "open_feed", f.open_feed)
    monkeypatch.setattr(owed, "run_model", f.model)
    return f


class Node:
    def __init__(self, tmp_path, drafting="", source="slack", extra="", hub_block="hub:\n  human: dana\n"):
        self.dir = tmp_path
        self.state = tmp_path / "inbox-state"
        inbox = tmp_path / "inbox.yaml"
        specific = ("allowlist: [C0AAA]\n" if source != "jira" else
                    "jql_filters: [{id: mine, jql: 'assignee = currentUser()'}]\n"
                    "assigned_jql: 'assignee = currentUser()'\n")
        inbox.write_text(f"source: {source}\nuser_id: U1\n{specific}feed_profile: {tmp_path}/p.yaml\n"
                         f"output_dir: {tmp_path}/out\nstate_dir: {self.state}\n"
                         "workspace_base_url: https://acme.example\n")
        self.inbox = inbox
        self.cfg = tmp_path / "config.yaml"
        self.cfg.write_text(
            f"tasks_path: {tmp_path}/tasks.jsonl\n{hub_block}"
            "extensions: [agentco_harness.ext.owed_replies]\n"
            f"extension_settings:\n  owed_replies:\n    inboxes: [{inbox}]\n{drafting}{extra}")
        for name in ("owed-reply-track", "owed-reply-draft"):
            assert self.run("sop", "create", str(ASOP_DIR / f"{name}.yaml"), "--author", "t", "--id", name).exit_code == 0
            assert self.run("sop", "activate", name, "1").exit_code == 0

    def run(self, *args):
        return CliRunner().invoke(main, ["--config", str(self.cfg), *args])

    @property
    def config(self):
        return Config.load(str(self.cfg))

    @property
    def beads(self):
        return Beads(self.dir / "tasks.jsonl")

    def items(self):
        return owed.items(self.beads)

    def ledger(self, at=None):
        return OpenLoopLedger(self.state, **({"clock": lambda: at} if at else {}))

    def loop(self, ts="1000.1", *, container="C0AAA", kind="channel", thread="", urgent=False,
             hours_ago=1.0, permalink="", source="slack"):
        entry = BriefEntry(item_key=f"{source}|{container}|{ts}", label="needs_reply", reason="", floor=True,
                           source=source, container=container, container_kind=kind, author="U2", ts=ts,
                           permalink=permalink or f"https://acme.example/{container}/{ts}", retention="strict",
                           summary="asks about the export date", author_name="Sam", urgent=urgent)
        self.ledger(datetime.now(timezone.utc) - timedelta(hours=hours_ago)).add(entry, thread_ts=thread or ts)


DRAFTING = "    drafting: {enabled: true}\n"


def _ok(out):
    assert out.exit_code == 0, out.output
    return out


def test_off_unless_configured(tmp_path, fake):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"tasks_path: {tmp_path}/tasks.jsonl\n")
    out = _ok(CliRunner().invoke(main, ["--config", str(cfg), "owed", "run"]))
    assert "off on this node" in out.output and not Beads(tmp_path / "tasks.jsonl").list()


def test_one_item_per_conversation_and_a_rerun_files_nothing(tmp_path, fake):
    node = Node(tmp_path)
    node.loop("1000.1", thread="1000.1")
    node.loop("1001.1", thread="1000.1")          # second message, same thread
    node.loop("2000.1", container="D0BBB", kind="dm")
    node.loop("2001.1", container="D0BBB", kind="dm")   # same direct chat
    _ok(node.run("owed", "run"))
    assert len(node.items()) == 2
    before = len(node.beads.list())
    _ok(node.run("owed", "run"))
    assert len(node.beads.list()) == before       # a quiet run files not even a run
    item = node.items()[0]
    assert item.assigned_to == "human:dana" and "Sam" in item.title
    assert not fake.reads and not fake.prompts    # drafting is off


def test_dry_run_writes_nothing(tmp_path, fake):
    node = Node(tmp_path)
    node.loop()
    out = _ok(node.run("owed", "run", "--dry-run"))
    assert "would file" in out.output and not node.beads.list()


def test_a_reply_closes_the_item_and_it_stays_closed(tmp_path, fake):
    node = Node(tmp_path)
    node.loop()
    _ok(node.run("owed", "run"))
    node.ledger().observe_own_reply("C0AAA", "1000.1")
    _ok(node.run("owed", "run"))
    (item,) = node.items()
    assert item.status is TaskStatus.DONE and item.result == "you replied"
    node.loop("1002.1", thread="1000.1")          # they write again: a new debt
    _ok(node.run("owed", "run"))
    assert sorted(t.status.value for t in node.items()) == ["done", "pending"]


def test_an_item_closed_by_hand_is_not_filed_again(tmp_path, fake):
    node = Node(tmp_path)
    node.loop()
    _ok(node.run("owed", "run"))
    _ok(node.run("work", "done", node.items()[0].id))
    _ok(node.run("owed", "run"))
    assert len(node.items()) == 1


def test_an_expired_loop_is_not_treated_as_answered(tmp_path, fake):
    node = Node(tmp_path)
    node.loop(hours_ago=24 * 20)
    _ok(node.run("owed", "run"))
    node.ledger().expire_older_than(timedelta(days=14))
    _ok(node.run("owed", "run"))
    (item,) = node.items()
    assert item.status is TaskStatus.PENDING and "stopped tracking" in item.description


def test_an_unreadable_ledger_closes_nothing_and_is_reported(tmp_path, fake):
    node = Node(tmp_path)
    node.loop()
    _ok(node.run("owed", "run"))
    (node.state / "open.json").write_text("{not json")
    out = node.run("owed", "run")
    assert out.exit_code == 1 and "source not read" in out.output
    assert node.items()[0].status is TaskStatus.PENDING


def test_assigned_tickets_are_filed_merged_with_their_comments_and_closed(tmp_path, fake):
    node = Node(tmp_path, source="jira")
    now = datetime.now(timezone.utc)
    row = {"key": "PROJ-12", "summary": "Ship the export", "status": "To Do", "status_category": "new",
           "blocked": False}
    AssignedTracker(node.state).update([row], now)
    node.loop(container="mine", source="jira", permalink="https://acme.example/browse/PROJ-12?focusedCommentId=5")
    _ok(node.run("owed", "run"))
    (item,) = node.items()
    assert item.title.startswith("PROJ-12") and "Waiting on you" in item.description
    _ok(node.run("owed", "draft", item.id))
    assert "PROJ-12" in fake.reads[0] and '"PROJ-2"' in fake.prompts[0]
    node.ledger().observe_own_reply("mine", "1000.1")
    _ok(node.run("owed", "run"))
    assert node.items()[0].status is TaskStatus.PENDING      # answered, but still assigned
    AssignedTracker(node.state).update([], now)
    _ok(node.run("owed", "run"))
    assert node.items()[0].status is TaskStatus.DONE


def test_only_urgent_or_old_items_are_drafted(tmp_path, fake):
    node = Node(tmp_path, DRAFTING)
    node.loop("1000.1", hours_ago=1)
    node.loop("3000.1", hours_ago=30)
    node.loop("4000.1", urgent=True)
    _ok(node.run("owed", "run"))
    by = {owed.meta_of(t)["ref"]["item_ts"]: owed.meta_of(t).get("status") for t in node.items()}
    assert by == {"1000.1": None, "3000.1": "ready", "4000.1": "ready"}
    assert len(fake.prompts) == 2


def test_a_draft_is_attached_with_evidence_and_the_item_stays_open(tmp_path, fake):
    node = Node(tmp_path)
    node.loop()
    _ok(node.run("owed", "run"))
    item = node.items()[0]
    out = _ok(node.run("owed", "draft", item.id))
    item = node.items()[0]
    assert item.status is TaskStatus.PENDING and owed.meta_of(item)["status"] == "ready"
    for part in ("DRAFT, not sent", "Ask: status", "It ships Friday.", "[message 1]", "the Friday date"):
        assert part in item.description and part in out.output
    assert THREAD not in (tmp_path / "tasks.jsonl").read_text()      # message text is not kept
    assert not list((tmp_path / "owed").rglob("context.json"))
    assert "[draft: ready]" in node.run("work", "list").output
    assert "draft: ready" in node.run("me").output
    run = [t for t in node.beads.list() if t.title.startswith("owed-reply-draft ")]
    assert run[0].status is TaskStatus.DONE                          # the gates passed
    assert "Committing the person to a date" in fake.prompts[0]      # the ASOP text drives the model


def test_revising_the_asop_changes_what_the_model_is_told(tmp_path, fake):
    node = Node(tmp_path)
    node.loop()
    _ok(node.run("owed", "run"))
    store_path = node.config.asops_path
    from agentco_harness.asop_store import AsopStore

    store = AsopStore(store_path)
    steps = [{k: v for k, v in s.__dict__.items() if v not in (None, [], {}) and k != "step"}
             for s in store.get("owed-reply-draft").steps]
    steps[1]["common_mistakes"] = [*steps[1]["common_mistakes"], "Signing off with a slogan."]
    store.revise("owed-reply-draft", {"steps": steps}, author="t", author_kind="human")
    store.activate("owed-reply-draft", 2, by_kind="human")
    _ok(node.run("owed", "draft", node.items()[0].id))
    assert "Signing off with a slogan." in fake.prompts[0]


def test_needing_the_person_writes_no_draft_and_says_what_is_missing(tmp_path, fake):
    fake.answer = {"ask": "commitment", "needs_human": True, "missing": "whether you can take the Friday slot",
                   "draft": "Sure!", "evidence": [], "unverified": []}
    node = Node(tmp_path)
    node.loop()
    _ok(node.run("owed", "run"))
    _ok(node.run("owed", "draft", node.items()[0].id))
    item = node.items()[0]
    assert "Friday slot" in item.description and "Sure!" not in item.description
    assert "draft" not in owed.meta_of(item)


@pytest.mark.parametrize("how,status", [("read", "context_failed"), ("model", "draft_failed"),
                                        ("source", "context_unsupported")])
def test_a_failure_is_written_on_the_item(tmp_path, fake, how, status):
    node = Node(tmp_path, DRAFTING, source="teams" if how == "source" else "slack")
    node.loop(urgent=True, source="teams" if how == "source" else "slack")
    if how == "read":
        fake.read_error = "claude run timed out"
    if how == "model":
        fake.answer = "I would rather not"
    out = node.run("owed", "run")
    assert out.exit_code == 1, out.output
    (item,) = node.items()
    assert item.status is TaskStatus.PENDING and owed.meta_of(item)["status"] == status
    assert "Nothing was drafted" in item.description and "DRAFT, not sent" not in item.description
    (run,) = [t for t in node.beads.list() if t.title.startswith("owed-reply-draft ")]
    states = {t.status.value for t in node.beads.list() if run.id in (t.id, t.parent_id)}
    assert "failed" in states and not states & {"pending", "blocked", "in_progress"}
    calls = len(fake.prompts)
    node.run("owed", "run")
    assert len(fake.prompts) == calls            # not retried on its own


def test_a_conversation_outside_the_allowlist_is_never_read(tmp_path, fake):
    node = Node(tmp_path)
    node.loop(container="C0ZZZ")
    _ok(node.run("owed", "run"))
    out = node.run("owed", "draft", node.items()[0].id)
    assert out.exit_code == 1 and "allowlist" in out.output and not fake.reads


def test_a_new_message_retires_the_old_draft(tmp_path, fake):
    node = Node(tmp_path)
    node.loop()
    _ok(node.run("owed", "run"))
    _ok(node.run("owed", "draft", node.items()[0].id))
    node.loop("1005.1", thread="1000.1")
    _ok(node.run("owed", "run"))
    item = node.items()[0]
    assert owed.meta_of(item)["status"] == "stale" and "It ships Friday." not in item.description


def test_the_cycle_backend_works_a_leftover_step(tmp_path, fake):
    node = Node(tmp_path)
    node.loop()
    _ok(node.run("owed", "run"))
    parent = owed.request_draft(node.config, node.items()[0].id)

    class Orch:
        config = node.config

    while True:
        step = next((t for t in node.beads.ready() if t.parent_id == parent.id), None)
        if step is None:
            break
        assert backends.resolve(step.assigned_agent).execute(Orch(), step)
    assert owed.meta_of(node.items()[0])["status"] == "ready"


def test_the_item_reaches_the_hub_once_and_closes_there(hub, tmp_path, fake, monkeypatch):  # noqa: F811
    state, url = hub
    monkeypatch.setenv("AGENTCO_HUB_SECRET", SECRET)
    node = Node(tmp_path, hub_block=f"hub:\n  url: {url}\n  actor: rt\n  human: dana\n")
    node.loop()
    _ok(node.run("owed", "run"))
    _ok(node.run("owed", "run"))
    (hub_item,) = state.items.values()
    assert hub_item["assigned_agent"] == "dana" and "Sam" in hub_item["title"]
    node.ledger().observe_own_reply("C0AAA", "1000.1")
    _ok(node.run("owed", "run"))
    assert state.items[hub_item["id"]]["status"] == "done"


def test_the_model_is_given_no_tools(monkeypatch):
    seen = {}
    monkeypatch.setattr(executor, "_run_proc", lambda cmd, *a, **k: seen.setdefault("cmd", cmd))
    executor.run_claude_text_only("untrusted", model="claude-sonnet-5")
    cmd = seen["cmd"]
    assert cmd[cmd.index("--tools") + 1] == "" and "--strict-mcp-config" in cmd
    assert "--dangerously-skip-permissions" not in cmd


def test_a_draft_run_is_checked_costed_and_read_from_the_envelope(tmp_path, monkeypatch):
    envelope = json.dumps({"type": "result", "subtype": "success", "result": "{\"ask\": 1}"})
    monkeypatch.setattr(executor, "_run_proc", lambda *a, **k: executor.ExecResult(
        success=True, output=envelope, exit_code=0, duration_seconds=1.0, error=None))
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"tasks_path: {tmp_path}/tasks.jsonl\n")
    bead = Beads(tmp_path / "tasks.jsonl").create(title="t", description="d")
    assert owed.run_model(Config.load(str(cfg)), bead, "p", "worker", 5) == '{"ask": 1}'


def test_thread_ids_and_unsupported_sources():
    assert get_owed_source("github").thread_id(
        ItemRef("github", permalink="https://x.example/a/b/pull/3#note")) == "https://x.example/a/b/pull/3"
    assert get_owed_source("outlook").thread_id(ItemRef("outlook", "Inbox", "conv-9", "1")) == "conv-9"
    for name in ("outlook", "teams", "unknown"):
        with pytest.raises(NotImplementedError):
            get_owed_source(name).fetch_context(ItemRef(name), None, None)


@pytest.mark.parametrize("name", ["owed-reply-track", "owed-reply-draft"])
def test_the_asops_stay_generic_and_gated(name):
    text = (ASOP_DIR / f"{name}.yaml").read_text()
    assert not re.search(r"/Users/|/home/|slack|jira|teams|outlook|github", text, re.I)
    gates = re.findall(r"check: >-\n\s+(.*)", text)
    assert len(gates) == (4 if name == "owed-reply-track" else 3) and all(g.startswith("agentic-co owed check ") for g in gates)
