"""Close-out of owed items: what happened at the source, written once. All names made up."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
import yaml

from agentco_harness import owed, owed_close_out
from agentco_harness.asop_store import AsopStore
from agentco_harness.beads import TaskStatus
from agentco_harness.feeds import FeedResult
from agentco_harness.owed_sources import ThreadContext, _code_context
from tests.test_hub_sync import SECRET, hub  # noqa: F401  (the fake hub fixture)
from tests.test_owed import ASOP_DIR, THREAD, Node, _backend, _ok, fake  # noqa: F401

LATER = "9999999999.1"       # after anything asked
SUMMARY = "Sam got an answer about the export date."


@pytest.fixture
def world(fake):
    """The fake feed, returning `world.thread` as the Slack thread, and a model that summarises."""
    fake.thread = [{"id": "1", "author": "U2", "author_name": "Sam", "ts": "1000.1", "permalink": "",
                    "text": THREAD}]
    real = fake.open_feed

    def open_feed(inbox):
        def opener(schema):
            run = real(inbox)(schema)

            def call(prompt):
                got = run(prompt)
                return FeedResult({"items": fake.thread}) if isinstance(got, FeedResult) else got

            return call

        return opener

    owed.open_feed, fake.answer = open_feed, {"summary": SUMMARY}
    return fake


def reply():
    return {"id": "2", "author": "U1", "author_name": "Dana", "ts": LATER, "permalink": "",
            "text": "yes it ships on friday as planned for everyone"}


def one_item(tmp_path, extra=""):
    node = Node(tmp_path, extra=extra)
    node.loop()
    _ok(node.run("owed", "run"))
    return node, node.items()[0]


def record(node):
    return owed.meta_of(node.items()[0]).get("close_out")


@pytest.mark.parametrize("result,note", [("marked done on the board: told Sam in person", "told Sam in person"),
                                         ("handled", "handled"), (None, "")])
def test_done_by_the_person_with_the_source_untouched(tmp_path, world, result, note):
    node, item = one_item(tmp_path)
    _ok(node.run("work", "done", item.id, *(["-r", result] if result else [])))
    assert not world.reads                                      # done itself reads nothing
    _ok(node.run("owed", "run"))
    got = record(node)
    assert (got["closed_how"], got["source"], got["note"]) == ("user", "open", note)
    assert got["flag"] == owed_close_out.STILL_OPEN and got["events"] == []
    assert got["asked"] == "asks about the export date" and got["link"] == "https://acme.example/C0AAA/1000.1"
    closed = node.items()[0]
    assert closed.status is TaskStatus.DONE and closed.result == result      # never reopened, note kept
    assert "CLOSED OUT" in closed.description and len(node.items()) == 1
    reads = len(world.reads)
    _ok(node.run("owed", "run"))
    assert len(world.reads) == reads == 1                       # once only
    out = _ok(node.run("owed", "list", "--all")).output
    assert SUMMARY in out and owed_close_out.STILL_OPEN.capitalize() in out
    assert "nothing owed" in _ok(node.run("owed", "list")).output


def test_a_reply_seen_by_the_triage_is_recorded_in_item_ledger_and_day_log(tmp_path, world):
    node, _ = one_item(tmp_path)
    world.thread.append(reply())
    node.ledger().observe_own_reply("C0AAA", "1000.1")
    _ok(node.run("owed", "run"))
    got = record(node)
    assert (got["closed_how"], got["source"]) == ("source", "settled") and "flag" not in got
    assert got["events"] == [{"who": "you", "what": "replied", "when": LATER}]
    assert node.items()[0].result == f"you replied. {SUMMARY}"
    (entry,) = node.ledger().entries().values()
    assert entry["close_out"]["summary"] == SUMMARY and entry["status"] == "closed"
    day = json.loads(next(node.state.glob("day-*.json")).read_text())
    assert list(day["closed_out"].values())[0]["summary"] == SUMMARY
    stored = (tmp_path / "tasks.jsonl").read_text() + (node.state / "open.json").read_text() + json.dumps(day)
    assert THREAD not in stored and reply()["text"] not in stored


def test_a_summary_that_copies_a_message_is_replaced_by_the_facts(tmp_path, world):
    node, item = one_item(tmp_path)
    world.thread.append(reply())
    world.answer = {"summary": reply()["text"]}
    _ok(node.run("work", "done", item.id))
    _ok(node.run("owed", "run"))
    assert record(node)["summary"] == "At the source since: you replied."


def test_a_failed_read_is_retried_three_times_then_recorded(tmp_path, world):
    node, item = one_item(tmp_path)
    _ok(node.run("work", "done", item.id))
    world.read_error = "claude run timed out"
    for attempt in (1, 2):
        _ok(node.run("owed", "run"))
        assert record(node) is None and owed.meta_of(node.items()[0])["close_out_attempts"] == attempt
    _ok(node.run("owed", "run"))
    got = record(node)
    assert got["source"] == "unread" and got["summary"] == "could not read the source" and "flag" not in got
    _ok(node.run("owed", "run"))
    assert len(world.reads) == 3 and not world.prompts


def test_a_source_with_no_reader_is_recorded_at_once(tmp_path, world):
    node = Node(tmp_path, source="teams")
    node.loop(source="teams")
    _ok(node.run("owed", "run"))
    _ok(node.run("work", "done", node.items()[0].id))
    _ok(node.run("owed", "run"))
    assert record(node)["source"] == "unread" and not world.reads


def test_the_number_per_run_is_capped(tmp_path, world):
    node = Node(tmp_path, extra="    close_out: {max_per_run: 2}\n")
    for n in range(3):
        node.loop(f"{n + 1}000.1")
    _ok(node.run("owed", "run"))
    for t in node.items():
        _ok(node.run("work", "done", t.id))
    _ok(node.run("owed", "run"))
    assert len(world.reads) == 2
    _ok(node.run("owed", "run"))
    assert len(world.reads) == 3


@pytest.mark.parametrize("extra", ["    close_out: {enabled: false}\n", "    close_out: {max_age_days: 0}\n"])
def test_off_or_too_old_reads_nothing(tmp_path, world, extra):
    node, item = one_item(tmp_path, extra)
    _ok(node.run("work", "done", item.id))
    _ok(node.run("owed", "run"))
    assert not world.reads and record(node) is None


def test_dry_run_names_what_it_would_close_out(tmp_path, world):
    node, item = one_item(tmp_path)
    _ok(node.run("work", "done", item.id))
    assert f"would close out: {item.id}" in _ok(node.run("owed", "run", "--dry-run")).output
    assert not world.reads


def test_the_hub_gets_the_summary_when_the_node_resolves_and_a_hub_done_is_recorded(
        hub, tmp_path, world, monkeypatch):  # noqa: F811
    state, url = hub
    monkeypatch.setenv("AGENTCO_HUB_SECRET", SECRET)
    node = Node(tmp_path, hub_block=f"hub:\n  url: {url}\n  actor: rt\n  human: dana\n")
    node.loop()
    _ok(node.run("owed", "run"))
    (hub_item,) = state.items.values()
    world.thread.append(reply())
    node.ledger().observe_own_reply("C0AAA", "1000.1")
    _ok(node.run("owed", "run"))
    assert state.items[hub_item["id"]]["status"] == "done"
    assert state.items[hub_item["id"]]["result"] == f"you replied. {SUMMARY}"


def test_an_old_procedure_version_runs_without_it_until_revised(tmp_path, world):
    body = yaml.safe_load((ASOP_DIR / "owed-reply-track.yaml").read_text())
    old = {**body, "roles": {k: v for k, v in body["roles"].items() if k != "recorder"},
           "steps": [{**s, "step": n} for n, s in
                     enumerate((s for s in body["steps"] if s["role"] != "recorder"), 1)]}
    node = Node(tmp_path)
    AsopStore(node.config.asops_path).path.unlink()
    (tmp_path / "v1.yaml").write_text(yaml.safe_dump(old))
    for name, path in (("owed-reply-track", tmp_path / "v1.yaml"), ("owed-reply-draft",
                                                                    ASOP_DIR / "owed-reply-draft.yaml")):
        _ok(node.run("sop", "create", str(path), "--author", "t", "--id", name))
        _ok(node.run("sop", "activate", name, "1"))
    node.loop()
    _ok(node.run("owed", "run"))
    _ok(node.run("work", "done", node.items()[0].id))
    out = _ok(node.run("owed", "run"))
    assert "no close-out step" in out.output and not world.reads
    _ok(node.run("sop", "revise", "owed-reply-track", str(ASOP_DIR / "owed-reply-track.yaml"), "--author", "t"))
    _ok(node.run("sop", "activate", "owed-reply-track", "2"))
    _ok(node.run("owed", "run"))
    assert record(node)["source"] == "open"


META = {"asked_ts": "2026-12-01T12:00:00Z", "source_status": "To Do"}
T = "2026-12-01T13:00:00Z"


def ctx(**fields):
    return ThreadContext(messages=[], fields=fields)


@pytest.mark.parametrize("fields,what,settled", [
    ({"merged": True, "merged_by": "hubot", "state": "closed"}, ["merged"], True),
    ({"last_commit_at": T, "last_commit_by": "hubot"}, ["new commit"], False),
    ({"review_threads": [True, True]}, ["review threads: 2 resolved, 0 open"], True),
    ({"review_threads": [True, False]}, ["review threads: 1 resolved, 1 open"], False),
    ({"reviews": [{"author": "octocat", "state": "APPROVED", "ts": T, "mine": True}]},
     ["reviewed (approved)"], True),
    ({"status": "In Progress"}, ["status changed: To Do -> In Progress"], False),
    ({"status": "Done"}, ["status changed: To Do -> Done"], True),
    ({"last_commit_at": "2026-12-01T11:00:00Z"}, [], False),
])
def test_what_counts_as_settled(fields, what, settled):
    events, got = owed_close_out.observe(META, ctx(**fields))
    assert ([e["what"] for e in events], got) == (what, settled)


def test_the_code_host_context_keeps_the_state_a_close_out_needs():
    got = _code_context({"title": "t", "comments": [], "merged": True, "state": "closed",
                         "review_threads": [{"resolved": False}],
                         "reviews": [{"author": "OctoCat", "state": "APPROVED", "ts": T}]}, "octocat")
    assert got.fields["merged"] and got.fields["review_threads"] == [False] and got.fields["reviews"][0]["mine"]
