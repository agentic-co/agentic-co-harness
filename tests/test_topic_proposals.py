"""Topic proposals from recurring day-log entries. Every name is fabricated."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
import yaml
from click.testing import CliRunner

from agentco_harness import topics
from agentco_harness.cli import main
from agentco_harness.ext import topic_proposals

from .topic_fixtures import NOW, TOPIC, Node


@pytest.fixture
def node(tmp_path):
    node = Node(tmp_path)
    cfg = yaml.safe_load(node.config_path.read_text())
    cfg["extension_settings"]["topic_proposals"] = {"owner": "team-a"}
    node.config_path.write_text(yaml.safe_dump(cfg))
    return node


def add(node, n, *, container="C0BETA", summary="Parking permit renewal", days_ago=0):
    """One day-log entry of the inbox, in the day file it belongs to."""
    day = NOW - timedelta(days=days_ago)
    ts = f"{int(day.timestamp()) - 3600 + n}.000100"
    path = node.state / f"day-{day.date().isoformat()}.json"
    data = json.loads(path.read_text()) if path.exists() else {"entries": {}}
    key = f"slack\x1f{container}\x1f{ts}"
    data["entries"][key] = {
        "item_key": key, "source": "slack", "container": container, "ts": ts,
        "permalink": f"https://chat.example.com/archives/{container}/p{ts.replace('.', '')}",
        "summary": summary, "label": "fyi"}
    path.write_text(json.dumps(data))


def found(node):
    return topic_proposals.refresh(node.config, NOW)


@pytest.mark.parametrize("days,expected", [([1, 1], []), ([0, 0, 0], []), ([2, 1, 0], ["c-c0beta"])])
def test_the_threshold_is_entries_over_distinct_days(node, days, expected):
    for n, ago in enumerate(days):
        add(node, n, days_ago=ago)
    assert [p["slug"] for p in found(node)] == expected


def test_what_a_proposal_holds(node):
    for n in range(4):
        add(node, n, days_ago=n % 2)
    [p] = found(node)
    assert p["match"] == {"containers": ["C0BETA"]} and p["entries"] == 4
    assert (p["first"], p["last"]) == ("2030-01-14", "2030-01-15")
    assert len(p["links"]) == 3 and {"parking", "permit", "renewal"} <= set(p["terms"])
    assert "Parking permit renewal" not in (node.root / "topics" / "proposals.json").read_text()


def test_a_ticket_prefix_is_proposed_once_not_again_by_its_container(node):
    for n in range(3):
        add(node, n, summary=f"Permit work BETA-{n}", days_ago=n)
    assert [(p["slug"], p["match"]) for p in found(node)] == [("beta", {"ticket_prefixes": ["BETA"]})]


def test_a_matched_entry_is_never_proposed(node):
    for n in range(3):
        add(node, n, container="C0ALPHA", days_ago=n)
        add(node, 10 + n, summary=f"Vendor Alpha ALPHA-{n}", days_ago=n)
    assert found(node) == []


def test_dismiss_sticks(node):
    for n in range(3):
        add(node, n, days_ago=n)
    found(node)
    cli = ["-c", str(node.config_path), "topic"]
    assert CliRunner().invoke(main, [*cli, "dismiss", "c-c0beta"]).exit_code == 0
    add(node, 9)
    assert found(node) == []
    assert "no proposals" in CliRunner().invoke(main, [*cli, "proposals"]).output


def publish(node, item_id="mem-new", state="published", code=None):
    [line] = node.lines()
    row = {"line_id": line["line_id"], "state": state}
    row.update({"result": {"item_id": item_id, "version": 1}} if state == "published" else {"code": code})
    (node.root / "receipts.jsonl").write_text(json.dumps(row) + "\n")
    (node.root / "outbox.jsonl").write_text("")


def test_accept_seeds_a_record_and_lists_the_topic_once_it_has_an_id(node):
    for n in range(3):
        add(node, n, days_ago=n)
    found(node)
    (node.root / "topics.yaml").write_text("# kept by hand\ntopics:\n" + "".join(
        f"  {line}\n" for line in yaml.safe_dump([TOPIC]).splitlines()))
    assert topic_proposals.accept(node.config, "c-c0beta", now=NOW) == "queued"
    [line] = node.lines()
    assert line["verb"] == "memory_create"
    assert line["payload"]["label"] == {"owner": "team-a", "level": "internal"}
    assert "## Threads\n- " in line["payload"]["body"] and "Parking permit" not in line["payload"]["body"]
    assert [t.slug for t in topics.load_topics(node.root / "topics.yaml")] == ["vendor-alpha"]
    assert found(node) == []  # not proposed again while it is being created
    publish(node)
    assert topic_proposals.settle(node.config) == ["c-c0beta: added to topics.yaml"]
    listed = topics.load_topics(node.root / "topics.yaml")
    assert [(t.slug, t.item_id) for t in listed] == [("vendor-alpha", "mem-1"), ("c-c0beta", "mem-new")]
    assert listed[1].containers == ("C0BETA",)
    assert (node.root / "topics.yaml").read_text().startswith("# kept by hand\n")
    assert topic_proposals.settle(node.config) == []


def test_accept_without_a_topic_list_writes_one(node):
    (node.root / "topics.yaml").unlink()
    for n in range(3):
        add(node, n, days_ago=n)
    found(node)
    topic_proposals.accept(node.config, "c-c0beta", now=NOW)
    publish(node)
    topic_proposals.settle(node.config)
    assert [t.slug for t in topics.load_topics(node.root / "topics.yaml")] == ["c-c0beta"]


def test_a_refused_seed_is_proposed_again(node):
    for n in range(3):
        add(node, n, days_ago=n)
    found(node)
    topic_proposals.accept(node.config, "c-c0beta", now=NOW)
    publish(node, state="refused", code="memory_disabled")
    assert topic_proposals.settle(node.config) == ["c-c0beta: the hub refused the record (memory_disabled)"]
    assert [p["slug"] for p in found(node)] == ["c-c0beta"]


def test_accept_needs_an_owner_label(node):
    cfg = yaml.safe_load(node.config_path.read_text())
    del cfg["extension_settings"]["topic_proposals"]
    node.config_path.write_text(yaml.safe_dump(cfg))
    for n in range(3):
        add(node, n, days_ago=n)
    found(node)
    with pytest.raises(topics.TopicError, match="owner"):
        topic_proposals.accept(node.config, "c-c0beta", now=NOW)
    assert not node.lines()


def test_the_scheduled_task_refreshes_proposals(node, monkeypatch):
    from agentco_harness.ext import topic_memory

    calls = []
    monkeypatch.setattr(topic_proposals, "refresh_quietly", lambda config, now: calls.append(now))
    monkeypatch.setattr(topic_memory, "update", lambda *a, **k: [])

    class Orch:
        config = node.config

        def _claim(self, task, label):
            return 1

        class beads:
            @staticmethod
            def report_result(*a, **k):
                pass

    class Task:
        id, metadata = "t", {}

    assert topic_memory.handle(Orch(), Task(), NOW) and calls == [NOW]
