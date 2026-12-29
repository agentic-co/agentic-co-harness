"""Sources are what the node has connected. Every name is fabricated."""

from __future__ import annotations

import json

import yaml

from agentco_harness.ext import topic_memory
from tests.topic_fixtures import NOW, Node

TRACKER = "https://tracker.example.com"


def connect_tracker(node, *, section="owed_replies", with_entry=True):
    """A second inbox, listed by another extension: a ticket tracker."""
    state = node.root / "tracker-state"
    state.mkdir()
    (node.root / "tracker.yaml").write_text(yaml.safe_dump({
        "source": "jira", "user_id": "UOWNER", "feed_profile": "p.yaml", "output_dir": str(node.root / "t"),
        "state_dir": str(state), "workspace_base_url": TRACKER,
        "filters": [{"id": "mine", "query": "assignee = currentUser()"}]}))
    cfg = yaml.safe_load(node.config_path.read_text())
    cfg["extension_settings"][section] = {"inboxes": [str(node.root / "tracker.yaml")]}
    node.config_path.write_text(yaml.safe_dump(cfg))
    entries = {}
    if with_entry:
        entries["jira\x1fid\x1f1"] = {
            "item_key": "jira\x1fid\x1f1", "source": "jira", "container": "mine", "ts": str(NOW.timestamp() - 60),
            "permalink": f"{TRACKER}/browse/ALPHA-9", "summary": "Contract ticket moved"}
    (state / "day-2030-01-15.json").write_text(json.dumps({"entries": entries}))


def test_sources_come_from_configured_inboxes_only(tmp_path):
    node = Node(tmp_path)
    assert [s.label for s in topic_memory.connected(node.config)] == ["slack (inbox)"]
    connect_tracker(node)
    assert sorted(s.label for s in topic_memory.connected(node.config)) == ["jira (tracker)", "slack (inbox)"]
    node.entry(1)
    assert node.update().inputs == 2
    assert sorted(label for label, _ in node.reader.calls) == ["jira (tracker)", "slack (inbox)"]
    body = node.body()
    assert f"| jira | {TRACKER}/browse/ALPHA-9" in body and f"| {TRACKER}/browse/ALPHA-9 | ALPHA-9" in body


def test_an_unread_source_is_named_in_the_record_and_its_input_kept(tmp_path):
    node = Node(tmp_path)
    node.entry(1)
    node.reader.error = True
    first = node.update()
    assert first.status == "pushed" and first.inputs == 0
    assert "## Not reached\n- slack (inbox): could not be read" in node.body()
    assert "- Old state." in node.body() and node.model.prompts == []
    node.drain()
    again = node.update()  # the same news is not pushed twice
    assert (again.status, again.reason) == ("failed", "sources_not_read") and node.lines() == []
    node.reader.error = False
    assert node.update().inputs == 1
    assert "## Not reached" not in node.body()


def test_an_inbox_that_cannot_be_looked_at_is_reported(tmp_path):
    node = Node(tmp_path)
    connect_tracker(node, with_entry=False)
    (tmp_path / "tracker-state" / "day-2030-01-15.json").unlink()
    assert node.update().not_reached == ("jira (tracker): no triage run in the lookback window",)
    node.drain()
    assert node.update().status == "nothing_new"
    (tmp_path / "tracker.yaml").write_text("source: nope")
    assert node.update().not_reached == ("tracker: its inbox config cannot be loaded",)


def test_a_source_with_no_reader_is_applied_and_named(tmp_path):
    node = Node(tmp_path)
    node.entry(1)

    def reader(source, ref, now):
        raise NotImplementedError

    result = topic_memory.update_topic(node.config, node.topic(), now=NOW, model=node.model,
                                       client=node.hub, reader=reader, sweeper=node.sweeper)
    assert (result.status, result.inputs) == ("pushed", 1)
    assert "slack (inbox): no reader for its threads, summaries only" in node.body()
