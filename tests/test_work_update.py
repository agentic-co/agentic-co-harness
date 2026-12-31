"""A changed title or description reaches the hub item this node filed (`work revise`).

The fake hub is `test_hub_sync`'s, which keeps real items and can play a hub
too old to have the route. Synthetic data only.
"""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from agentco_harness.beads import TaskStatus
from agentco_harness.cli import main
from agentco_harness.hub_client import HubRefusal
from agentco_harness.hub_sync import SYNC_KEY, sync
from agentco_harness.outbox import Outbox, OutboxConfig, OutboxRefused
from agentco_harness.owed import META, save_meta
from tests.test_hub_sync import SECRET, beads_at, client, got, hub, human_bead  # noqa: F401  (hub is a fixture)


def synced(beads, url):
    return sync(client(url), beads, "dana")


def only(state):
    (item,) = state.items.values()
    return item


def info(beads, task):
    return got(beads, task.id).metadata[SYNC_KEY]


def test_a_changed_title_or_description_is_pushed_once(hub, tmp_path):
    state, url = hub
    beads = beads_at(tmp_path)
    task = human_bead(beads)
    synced(beads, url)
    assert state.revisions == [], "unchanged text is not sent"
    beads.update(task.id, title="call the bank today", description="they moved the date")
    assert synced(beads, url).revised == [task.id]
    item = only(state)
    assert (item["title"], item["metadata"]["description"]) == ("call the bank today", "they moved the date")
    assert synced(beads, url).revised == [] and len(state.revisions) == 1


def test_an_owed_reply_refresh_reaches_the_hub(hub, tmp_path):
    state, url = hub
    beads = beads_at(tmp_path)
    meta = {"conversation": "c-1", "base_body": "first message", "status": None}
    task = human_bead(beads, metadata={META: meta})
    synced(beads, url)
    save_meta(beads, got(beads, task.id), {**meta, "base_body": "a later message"})
    synced(beads, url)
    assert only(state)["metadata"]["description"] == "a later message"


def test_an_item_synced_before_text_was_recorded_is_brought_up_to_date(hub, tmp_path):
    state, url = hub
    beads = beads_at(tmp_path)
    task = human_bead(beads)
    synced(beads, url)
    old = {k: v for k, v in info(beads, task).items() if k != "text"}
    beads.annotate(task.id, {SYNC_KEY: old})
    only(state)["metadata"]["description"] = "stale"
    synced(beads, url)
    assert only(state)["metadata"]["description"] == "d"


def test_a_repeated_key_returning_an_older_text_is_revised(hub, tmp_path):
    state, url = hub
    a, b = beads_at(tmp_path, "a.jsonl"), beads_at(tmp_path, "b.jsonl")
    human_bead(a, natural_key="inbox:msg-1")
    human_bead(b, title="newer title", natural_key="inbox:msg-1")
    synced(a, url)
    synced(b, url)
    synced(b, url)
    assert only(state)["title"] == "newer title"


def test_the_last_change_is_sent_before_the_item_is_closed(hub, tmp_path):
    state, url = hub
    beads = beads_at(tmp_path)
    task = human_bead(beads)
    synced(beads, url)
    beads.update(task.id, description="what happened")
    beads.report_result(task.id, 0, TaskStatus.DONE)
    report = synced(beads, url)
    assert report.revised == [task.id] and report.reported == [task.id]
    assert only(state)["status"] == "done" and only(state)["metadata"]["description"] == "what happened"


def test_an_item_filed_elsewhere_is_never_revised(hub, tmp_path):
    state, url = hub
    state.items["w-50"] = {"id": "w-50", "title": "approve", "status": "pending", "natural_key": "umbrella:1",
                           "assigned_agent": "dana", "leased_by": None, "result": None,
                           "metadata": {"description": "two quotes", "filed_by": "other"}}
    beads = beads_at(tmp_path)
    synced(beads, url)
    (task,) = beads.list()
    beads.update(task.id, description="my own note")
    synced(beads, url)
    assert state.revisions == []


def test_an_older_hub_is_recorded_and_the_sweep_carries_on(hub, tmp_path):
    state, url = hub
    beads = beads_at(tmp_path)
    one, two = human_bead(beads, "a"), human_bead(beads, "b")
    synced(beads, url)
    state.old = True
    beads.update(one.id, title="a2")
    beads.update(two.id, title="b2")
    new = human_bead(beads, "c")
    report = synced(beads, url)
    assert report.filed == [new.id] and report.revised == []
    assert len(report.errors) == 1 and "revise_unsupported" in report.errors[0]
    assert "revise_unsupported" in info(beads, one)["text_error"]
    assert len(state.revisions) == 1, "one probe per sweep"
    assert synced(beads, url).errors == [], "said once, not every cycle"
    state.old = False                                     # the hub is upgraded
    assert synced(beads, url).revised == [one.id, two.id]
    assert info(beads, one)["text_error"] is None
    assert {i["title"] for i in state.items.values()} == {"a2", "b2", "c"}


def test_a_final_refusal_is_not_resent_until_the_text_changes(hub, tmp_path):
    state, url = hub
    beads = beads_at(tmp_path)
    task = human_bead(beads)
    synced(beads, url)
    state.refuse_revise = (409, "revisions_full")
    beads.update(task.id, title="x")
    assert len(synced(beads, url).errors) == 1
    assert synced(beads, url).errors == [] and len(state.revisions) == 1
    beads.update(task.id, title="y")
    synced(beads, url)
    assert len(state.revisions) == 2


def test_a_server_error_is_retried(hub, tmp_path):
    state, url = hub
    beads = beads_at(tmp_path)
    task = human_bead(beads)
    synced(beads, url)
    state.refuse_revise = (500, "internal_error")
    beads.update(task.id, title="x")
    synced(beads, url)
    state.refuse_revise = None
    assert synced(beads, url).revised == [task.id]


def test_the_client_names_an_older_hub(hub):
    state, url = hub
    state.old = True
    with pytest.raises(HubRefusal) as e:
        client(url).revise_work("w-1", title="x")
    assert e.value.code == "revise_unsupported"


# ------------------------------------------------------------------ CLI

@pytest.fixture()
def node(hub, tmp_path, monkeypatch):
    state, url = hub
    monkeypatch.setenv("WORK_UPDATE_SECRET", SECRET)
    config = tmp_path / "config.yaml"
    config.write_text(f"tasks_path: tasks.jsonl\nhub:\n  url: {url}\n  actor: rt\n  human: dana\n"
                      f"  secret_env: WORK_UPDATE_SECRET\n")

    def run(*args):
        return CliRunner().invoke(main, ["-c", str(config), "work", *args])

    return state, run, beads_at(tmp_path)


def test_cli_update_changes_the_bead_and_the_hub(node):
    state, run, beads = node
    assert run("new", "pick a vendor", "--body", "two quotes").exit_code == 0
    (task,) = beads.list()
    out = run("update", task.id, "--title", "pick a vendor by Friday", "--body", "three quotes")
    assert out.exit_code == 0, out.output
    assert (got(beads, task.id).title, got(beads, task.id).description) == ("pick a vendor by Friday",
                                                                           "three quotes")
    assert (only(state)["title"], only(state)["metadata"]["description"]) == ("pick a vendor by Friday",
                                                                             "three quotes")
    # by the hub's id too, and a field not given is kept
    assert run("update", only(state)["id"], "--body", "one quote").exit_code == 0
    assert got(beads, task.id).title == "pick a vendor by Friday" and only(state)["metadata"]["description"] == "one quote"


def test_cli_update_says_when_the_hub_is_older(node):
    state, run, beads = node
    run("new", "t")
    state.old = True
    (task,) = beads.list()
    out = run("update", task.id, "--title", "t2")
    assert out.exit_code == 0, out.output
    assert "revise_unsupported" in out.output and got(beads, task.id).title == "t2"


def test_cli_update_refuses_what_would_be_lost_or_is_not_this_nodes(node):
    state, run, beads = node
    assert "give --title" in run("update", "x").output
    owed = human_bead(beads, "owed", metadata={"owed_reply": {"conversation": "c"}})
    assert "would be overwritten" in run("update", owed.id, "--body", "mine").output
    mirrored = human_bead(beads, "theirs", metadata={SYNC_KEY: {"direction": "down", "item_id": "w-9"}})
    assert "filed elsewhere" in run("update", mirrored.id, "--title", "x").output
    assert got(beads, mirrored.id).title == "theirs"


# ------------------------------------------------------------------ outbox

def outbox(tmp_path):
    lists = tmp_path / "clean-room.json"
    lists.write_text('{"schemaVersion": 1, "internal_names": ["Quillfeather"]}')
    return Outbox(OutboxConfig(path=str(tmp_path / "o.jsonl"), clean_room_path=str(lists)), store_dir=tmp_path)


def test_the_outbox_carries_a_work_revise_line_once(tmp_path):
    box = outbox(tmp_path)
    payload = {"itemId": "w-1", "expected_version": 1, "description": "moved on"}
    assert box.push("work_revise", payload).written is True
    assert box.push("work_revise", payload).written is False


@pytest.mark.parametrize("payload", [
    {"expected_version": 1, "title": "x"},
    {"itemId": "w-1", "title": "x"},
    {"itemId": "w-1", "expected_version": 1},
    {"itemId": "w-1", "expected_version": 1, "title": "x", "status": "done"},
])
def test_the_outbox_refuses_a_bad_work_revise_line(tmp_path, payload):
    with pytest.raises(OutboxRefused):
        outbox(tmp_path).push("work_revise", payload)
