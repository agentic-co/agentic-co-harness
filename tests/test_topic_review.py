"""Regressions for the topic record: what is carried, retried, reported and sent."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from click.testing import CliRunner

from agentco_harness import owed, topics
from agentco_harness.cli import main
from agentco_harness.ext import topic_memory
from agentco_harness.ext.teams_inbox import TeamsInboxAdapter
from agentco_harness.feeds import FeedResult
from agentco_harness.inbox.handler import InboxConfig
from agentco_harness.owed_sources import ContextUnavailable, ItemRef, get_owed_source

from .test_topic_ask import node_with
from .topic_fixtures import NOW, Node

CHANNEL = "team:00000000-0000-0000-0000-000000000000/channel:19:abc@thread.tacv2"
ANCHOR = "1894600000000"


@pytest.fixture
def node(tmp_path):
    return Node(tmp_path)


def _row(i, ts, text):
    return {"id": i, "author": "U1", "author_id": "u1", "ts": ts, "permalink": "", "web_url": "",
            "text": text}


def _section(body, name):
    return body.split(f"## {name}\n")[1].split("\n## ")[0]


# 1 -- a run that only changes "Not reached" leaves the model's sections alone


def test_prose_and_sub_bullets_survive_a_not_reached_only_run(node):
    state = "Talks go on.\n- one\n  - nested\n  continued\n"
    node.hub.item["body"] = f"## State\n{state}\n## Open actions\nnone yet\n"
    (node.state / "day-2030-01-15.json").unlink()  # the source now reports "no triage run"
    assert node.update().status == "pushed"
    assert _section(node.body(), "State").rstrip("\n") == state.rstrip("\n")
    assert _section(node.body(), "Open actions").rstrip("\n") == "none yet"


# 2 -- a thread that is gone does not block its input for ever


def test_a_permanent_read_failure_falls_back_to_the_summary(node):
    key = node.entry(1)

    def gone(source, ref, now):
        raise ContextUnavailable("the thread came back empty", permanent=True)

    node.reader = gone
    result = node.update()
    assert (result.status, result.inputs) == ("pushed", 1)
    assert topic_memory.UNREADABLE in node.body()
    node.drain()
    assert node.update().status == "nothing_new"
    assert key in topics.TopicState(node.root, "vendor-alpha").seen()


@pytest.mark.parametrize("source,ref", [("jira", ItemRef("jira")), ("github", ItemRef("github")),
                                        ("ado", ItemRef("ado")), ("slack", ItemRef("slack", "C0ALPHA"))])
def test_a_loop_with_no_usable_link_is_permanent(source, ref):
    cfg = InboxConfig.from_dict({"source": "slack", "user_id": "UOWNER", "allowlist": ["C0ALPHA"],
                                 "feed_profile": "p.yaml", "output_dir": "o", "state_dir": "s"})
    with pytest.raises(ContextUnavailable) as e:
        get_owed_source(source).fetch_context(ref, cfg, lambda schema: None)
    assert e.value.permanent


# 3 -- a refused revision is a problem, and is not paid for for ever


def _refuse(node, code="memory_invalid"):
    node.drain("refused", code)


def test_a_refused_revision_fails_the_check_until_one_is_published(node):
    node.entry(1)
    node.update()
    _refuse(node)
    assert node.update().last == "refused: memory_invalid"
    assert "vendor-alpha: last revision refused: memory_invalid" in topic_memory.last_failures(node.config)
    node.drain()
    node.update()
    assert not any("refused" in p for p in topic_memory.last_failures(node.config))


def test_the_handler_fails_on_a_refused_revision(node):
    node.entry(1)
    node.update()
    _refuse(node)
    result = node.update()
    assert topic_memory.problem(node.config, result)


def test_the_same_refusal_twice_stops_the_model_runs_for_a_day(node):
    node.entry(1)
    node.update()
    _refuse(node)
    node.update()
    _refuse(node)
    runs = len(node.model.prompts)
    result = node.update()
    assert (result.status, result.reason) == ("failed", "refused_twice: memory_invalid")
    assert len(node.model.prompts) == runs
    assert node.update(now=NOW + timedelta(hours=25)).status == "pushed"


def test_a_refusal_settled_by_the_waiter_is_still_reported(node):
    node.entry(1)
    node.update()
    _refuse(node)
    assert topic_memory.wait_for_hub(node.config, node.topic()).startswith("revision refused")
    state = topics.TopicState(node.root, "vendor-alpha")
    assert state.refusal()["code"] == "memory_invalid"


# 4, 5 -- what `ask` sends and what it accepts


def test_owner_notes_are_shown_and_never_sent(tmp_path, monkeypatch):
    node = node_with(tmp_path, {"claim": "Sam is the buyer.", "link": "memory:mem-1"})
    answer = node.ask("Who is the buyer at Vendor Alpha?")
    assert all("Renewal is in March" not in p for p in node.model.prompts)
    assert answer.owner_notes.startswith("Renewal is in March.") and "keep me" in answer.owner_notes
    assert all("keep me" not in p for p in node.model.prompts)
    monkeypatch.setattr(topic_memory, "ask", lambda *a, **k: answer)
    out = CliRunner().invoke(main, ["-c", str(node.config_path), "topic", "ask", "q"]).output
    assert "owner notes" in out and "Renewal is in March." in out


@pytest.mark.parametrize("link", [["memory:mem-1"], {"a": 1}, None])
def test_a_link_that_is_not_a_string_drops_the_claim(tmp_path, link):
    node = node_with(tmp_path, {"claim": "Fine.", "link": "memory:mem-1"}, {"claim": "Bad.", "link": link})
    answer = node.ask("Who is the buyer at Vendor Alpha?")
    assert [c["claim"] for c in answer.claims] == ["Fine."]
    assert answer.withheld == 1


# 6 -- a Teams parent that is not found is said, at a small cost


def test_a_missing_teams_parent_is_marked(monkeypatch, node):
    calls = []

    def feed(prompt):
        calls.append(prompt)
        if "parentMessageId: " in prompt:
            return FeedResult({"items": [_row("1894600005000", "2030-01-15T00:00:05Z", "a reply")]})
        return FeedResult({"items": [], "next_cursor": "more"})

    adapter = TeamsInboxAdapter(user_id="uowner", user_name="Owner", allowlist=[CHANNEL], feed_run=feed,
                                clock=lambda: 1894600100.0)
    items, _ = adapter.fetch_threads([(CHANNEL, ANCHOR)], include_parent=True)
    assert [i.text for i in items] == ["a reply"]
    assert adapter.parents_missing == [(CHANNEL, ANCHOR)]
    assert len(calls) == 3

    cfg = InboxConfig.from_dict({"source": "teams", "user_id": "uowner", "user_name": "Owner",
                                 "allowlist": [CHANNEL], "feed_profile": "p.yaml", "output_dir": "o",
                                 "state_dir": "s"})
    monkeypatch.setattr(owed, "open_feed", lambda inbox: lambda schema: feed)
    got = topic_memory.default_reader(topic_memory.Source("teams (x)", cfg),
                                      ItemRef("teams", CHANNEL, ANCHOR), NOW)
    assert got.note == topic_memory.PARENT_MISSING and got

    notes: dict = {}
    rows = [(topic_memory.Source("teams (x)", cfg), {"item_key": "k", "container": CHANNEL, "ts": "1"})]
    topic_memory.fetch_messages(rows, NOW, lambda *a: got, notes)
    assert notes == {"teams (x)": topic_memory.PARENT_MISSING}


# 7 -- a ticket line keeps its link


def test_a_later_ticket_line_without_a_link_only_moves_the_date():
    url = "https://t.example/browse/ALPHA-4"
    old, new = f"- 2030-01-10 | {url} | ALPHA-4", "2030-01-14 | - | ALPHA-4"
    assert topic_memory.merge_links(old, [new], 10) == [f"2030-01-14 | {url} | ALPHA-4"]
    assert topic_memory.merge_links(f"- {new}", [f"2030-01-10 | {url} | ALPHA-4"], 10) == [
        f"2030-01-14 | {url} | ALPHA-4"]


# 8 -- a sweep cut off by the page cap is not counted as done


def test_the_sweeper_pages_within_a_budget_and_says_when_it_stopped(node, monkeypatch):
    calls = []

    def feed(prompt):
        calls.append(prompt)
        return FeedResult({"items": [], "next_cursor": "more"})

    monkeypatch.setattr(owed, "open_feed", lambda inbox: lambda schema: feed)
    [source] = topic_memory.connected(node.config)
    got = topic_memory.default_sweeper(source, {"C0ALPHA"}, NOW - timedelta(days=1), NOW)
    assert got.note == topic_memory.SWEEP_INCOMPLETE
    assert len(calls) == topic_memory.SWEEP_PAGES


def test_an_incomplete_sweep_keeps_its_mark_and_stays_listed(node):
    def capped(source, containers, since, now):
        node.sweeps.append((source.label, containers, since))
        return topic_memory.Partial([], topic_memory.SWEEP_INCOMPLETE)

    node.sweeper = capped
    node.entry(1)
    assert node.update().status == "pushed"
    state = json.loads((node.root / "topics" / "vendor-alpha.sweep.json").read_text())
    assert state["at"] == ""
    assert topic_memory.SWEEP_INCOMPLETE in node.body()
    node.hub.item["body"] = node.body()
    node.drain()
    node.entry(2)
    node.update(now=NOW + timedelta(hours=1))
    assert len(node.sweeps) == 1  # not swept again the same day
    assert topic_memory.SWEEP_INCOMPLETE in node.body()
    node.drain()
    node.update(now=NOW + timedelta(hours=21))
    assert len(node.sweeps) == 2
