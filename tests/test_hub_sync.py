"""Work items both ways between local beads and a hub (hub ADR 0019).

The fake hub keeps real state and applies the hub's rules for filing and for
`resolve`: a natural key is idempotent, only the assignee's party may answer,
declined returns the item to the pool. A second node on the same fake plays "the
hub changed something elsewhere".
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from click.testing import CliRunner

from agentco_harness.beads import Beads, TaskStatus
from agentco_harness.cli import main
from agentco_harness.config import Config
from agentco_harness.hub_client import HubClient, HubRefusal, intake_enabled
from agentco_harness.hub_sync import SYNC_KEY, SyncReport, sync, sync_cycle

SECRET = "s3cret"


class State:
    def __init__(self):
        self.items: dict[str, dict] = {}
        self.n = 0
        self.answers_for = {"rt", "dana"}   # actors whose party owns items assigned to dana
        self.old = False                    # a hub with no `work revise` route
        self.refuse_revise = None           # (status, code) to answer a revision with
        self.revisions: list[dict] = []     # every revision request received


def make_hub():
    state = State()

    class H(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send(self, status, payload):
            raw = json.dumps(payload).encode()
            self.send_response(status); self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw))); self.end_headers(); self.wfile.write(raw)

        def _ok(self, method, body):
            ts = self.headers.get("x-agentco-timestamp")
            exp = hmac.new(SECRET.encode(), f"{method}\n{self.path}\n{ts}\n{hashlib.sha256(body).hexdigest()}".encode(),
                           hashlib.sha256).hexdigest()
            return hmac.compare_digest(exp, self.headers.get("x-agentco-signature") or "")

        def do_GET(self):
            if not self._ok("GET", b""):
                return self._send(401, {"state": "refused", "code": "unauthenticated", "message": "x"})
            if self.path == "/hub":
                return self._send(200, {"hubId": "hub-1"})
            if self.path == "/work":
                return self._send(200, {"state": "accepted", "items": list(state.items.values())})
            self._send(404, {"state": "refused", "code": "nope", "message": self.path})

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            if not self._ok("POST", body):
                return self._send(401, {"state": "refused", "code": "unauthenticated", "message": "x"})
            actor = self.headers.get("x-agentco-actor")
            p = json.loads(body or b"{}")
            if self.path == "/work":
                for it in state.items.values():
                    if it["natural_key"] == p.get("naturalKey"):
                        return self._send(200, {"state": "accepted", "item": it})
                state.n += 1
                it = {"id": f"w-{state.n}", "title": p["title"], "status": "pending", "natural_key": p.get("naturalKey"),
                      "assigned_agent": p.get("assignedAgent"), "leased_by": None, "result": None,
                      "metadata": {**(p.get("metadata") or {}), "filed_by": actor}}
                state.items[it["id"]] = it
                return self._send(200, {"state": "accepted", "item": it})
            m = re.fullmatch(r"/work/(w-\d+)/revise", self.path)
            if m:
                state.revisions.append(p)
                if state.old:
                    return self._send(404, {"detail": "Not Found"})
                if state.refuse_revise:
                    status, code = state.refuse_revise
                    return self._send(status, {"state": "refused", "code": code, "message": "no"})
                it = state.items[m.group(1)]
                if it["metadata"]["filed_by"] != actor:
                    return self._send(403, {"state": "refused", "code": "not_the_filer", "message": "no"})
                if it["status"] == "done":
                    return self._send(409, {"state": "refused", "code": "work_conflict", "message": "closed"})
                if "title" in p:
                    it["title"] = p["title"]
                if "description" in p:
                    it["metadata"]["description"] = p["description"]
                return self._send(200, {"state": "accepted", "item": it})
            m = re.fullmatch(r"/work/(w-\d+)/resolve", self.path)
            if m:
                it = state.items[m.group(1)]
                if actor not in state.answers_for or it["assigned_agent"] != "dana":
                    return self._send(403, {"state": "refused", "code": "not_the_assignee", "message": "no"})
                out = p["outcome"]
                if out == "done":
                    it["status"], it["result"] = "done", p.get("result")
                elif out == "declined":
                    it["status"], it["assigned_agent"] = "pending", None
                else:
                    it["metadata"]["snoozed_until"] = p["until"]
                return self._send(200, {"state": "accepted", "item": it})
            self._send(404, {"state": "refused", "code": "nope", "message": self.path})

    server = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return state, f"http://127.0.0.1:{server.server_port}", server


@pytest.fixture()
def hub():
    state, url, server = make_hub()
    yield state, url
    server.shutdown()


def client(url):
    return HubClient(url=url, actor="rt", secret=SECRET)


def got(beads, task_id):
    task = beads.get(task_id)
    assert task is not None
    return task


def beads_at(tmp_path, name="tasks.jsonl"):
    return Beads(tmp_path / name)


def human_bead(beads, title="call the bank", **kw):
    return beads.create(title=title, description="d", assigned_to="human:dana", **kw)


# ------------------------------------------------------------------ UP

def test_a_human_bead_is_filed_once_however_often_the_sweep_runs(hub, tmp_path):
    state, url = hub
    beads = beads_at(tmp_path)
    task = human_bead(beads)
    for _ in range(3):
        sync(client(url), beads, "dana")
    assert len(state.items) == 1
    item = next(iter(state.items.values()))
    assert item["assigned_agent"] == "dana" and item["natural_key"] == f"rt:rt:{task.id}"
    assert item["metadata"]["origin"] == "runtime" and item["metadata"]["work_kind"] == "task"
    assert got(beads, task.id).metadata[SYNC_KEY]["item_id"] == item["id"]


def test_the_bead_natural_key_makes_a_recreated_bead_the_same_item(hub, tmp_path):
    state, url = hub
    a = beads_at(tmp_path, "a.jsonl"); b = beads_at(tmp_path, "b.jsonl")
    human_bead(a, natural_key="inbox:msg-1"); human_bead(b, natural_key="inbox:msg-1")
    sync(client(url), a, None); sync(client(url), b, None)
    assert len(state.items) == 1


def test_agent_beads_and_leased_mirrors_are_not_filed(hub, tmp_path):
    state, url = hub
    beads = beads_at(tmp_path)
    beads.create(title="agent work", description="d", assigned_agent="claude")
    beads.create(title="mirror", description="d", assigned_to="human:dana", metadata={"hub": {"item_id": "w-9"}})
    sync(client(url), beads, "dana")
    assert state.items == {}


# ------------------------------------------------------------------ STATUS up

def test_completing_declining_and_snoozing_reach_the_hub(hub, tmp_path):
    state, url = hub
    beads = beads_at(tmp_path)
    done, declined, snoozed = human_bead(beads, "a"), human_bead(beads, "b"), human_bead(beads, "c")
    sync(client(url), beads, "dana")
    beads.report_result(done.id, 0, TaskStatus.DONE, result="ok")
    from agentco_harness.humans import decline_task, snooze_task
    decline_task(beads, declined.id, "not mine", terminal=True)
    snooze_task(beads, snoozed.id, "2d")
    report = sync(client(url), beads, "dana")
    by_title = {i["title"]: i for i in state.items.values()}
    assert by_title["a"]["status"] == "done"
    assert by_title["b"]["status"] == "pending" and by_title["b"]["assigned_agent"] is None
    assert by_title["c"]["metadata"]["snoozed_until"]
    assert len(report.reported) == 3
    assert sync(client(url), beads, "dana").reported == []      # reported once


def test_a_refused_answer_is_recorded_on_the_bead_and_the_sweep_goes_on(hub, tmp_path):
    state, url = hub
    beads = beads_at(tmp_path)
    t1, t2 = human_bead(beads, "x"), human_bead(beads, "y")
    sync(client(url), beads, "dana")
    state.answers_for = set()                                  # the hub no longer lets this actor answer
    beads.report_result(t1.id, 0, TaskStatus.DONE)
    report = sync(client(url), beads, "dana")
    assert report.reported == [] and got(beads, t2.id).status is TaskStatus.PENDING
    assert got(beads, t1.id).metadata[SYNC_KEY]["closed"] is True      # nothing more to try


# ------------------------------------------------------------------ DOWN

def test_hub_items_for_the_human_become_local_human_beads(hub, tmp_path):
    state, url = hub
    state.items["w-50"] = {"id": "w-50", "title": "approve vendor", "status": "pending", "natural_key": "umbrella:1",
                           "assigned_agent": "dana", "leased_by": None, "result": None,
                           "metadata": {"work_kind": "decision", "description": "two quotes", "origin": "umbrella"}}
    state.items["w-51"] = {**state.items["w-50"], "id": "w-51", "assigned_agent": "someone-else", "natural_key": "k2"}
    state.items["w-52"] = {**state.items["w-50"], "id": "w-52", "assigned_agent": None, "natural_key": "k3"}
    beads = beads_at(tmp_path)
    for _ in range(2):
        report = sync(client(url), beads, "dana")
    mine = [t for t in beads.list() if t.assigned_to == "human:dana"]
    assert len(mine) == 1 and mine[0].title == "approve vendor" and mine[0].description == "two quotes"
    assert mine[0].metadata["work_kind"] == "decision" and mine[0].metadata[SYNC_KEY]["item_id"] == "w-50"
    assert sync(client(url), beads, "dana").filed == []          # never filed back up
    assert len(state.items) == 3


def test_without_a_human_nothing_is_mirrored_down(hub, tmp_path):
    state, url = hub
    state.items["w-1"] = {"id": "w-1", "title": "t", "status": "pending", "natural_key": "k", "assigned_agent": "dana",
                          "leased_by": None, "result": None, "metadata": {}}
    beads = beads_at(tmp_path)
    sync(client(url), beads, None)
    assert beads.list() == []


def test_done_on_the_hub_closes_the_local_bead_and_does_not_echo(hub, tmp_path):
    state, url = hub
    beads = beads_at(tmp_path)
    task = human_bead(beads)
    sync(client(url), beads, "dana")
    item = next(iter(state.items.values()))
    item["status"], item["result"] = "done", "done by the umbrella"
    report = sync(client(url), beads, "dana")
    assert report.closed == [task.id] and got(beads, task.id).status is TaskStatus.DONE
    assert sync(client(url), beads, "dana").reported == []


def test_taken_away_on_the_hub_retires_the_local_bead_without_declining_back(hub, tmp_path):
    state, url = hub
    beads = beads_at(tmp_path)
    task = human_bead(beads)
    sync(client(url), beads, "dana")
    next(iter(state.items.values()))["assigned_agent"] = "someone-else"
    sync(client(url), beads, "dana")
    assert got(beads, task.id).status is TaskStatus.SKIPPED
    assert next(iter(state.items.values()))["assigned_agent"] == "someone-else"   # no decline echoed


def test_a_snooze_set_on_the_hub_hides_the_local_bead(hub, tmp_path):
    state, url = hub
    beads = beads_at(tmp_path)
    task = human_bead(beads)
    sync(client(url), beads, "dana")
    next(iter(state.items.values()))["metadata"]["snoozed_until"] = "2099-01-01T00:00:00+00:00"
    sync(client(url), beads, "dana")
    assert got(beads, task.id).metadata["snoozed_until"] == "2099-01-01T00:00:00+00:00"
    assert sync(client(url), beads, "dana").reported == []


# ------------------------------------------------------------------ cycle + config

class _Orch:
    def __init__(self, cfg, beads):
        self.config, self.beads = cfg, beads


def _cfg(tmp_path, url, **hub):
    c = Config()
    c.tasks_path = str(tmp_path / "tasks.jsonl")
    c.hub.url, c.hub.actor = url, "rt"
    for k, v in hub.items():
        setattr(c.hub, k, v)
    return c


def test_the_cycle_sync_runs_with_a_hub_and_is_silent_without_one(hub, tmp_path, monkeypatch):
    state, url = hub
    monkeypatch.setenv("AGENTCO_HUB_SECRET", SECRET)
    beads = beads_at(tmp_path)
    human_bead(beads)
    assert sync_cycle(_Orch(Config(), beads)) is None
    assert sync_cycle(_Orch(_cfg(tmp_path, url, sync=False), beads)) is None and state.items == {}
    report = sync_cycle(_Orch(_cfg(tmp_path, url), beads))
    assert report is not None and report.filed
    assert len(state.items) == 1


def test_an_unreachable_hub_skips_the_sync_and_never_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCO_HUB_SECRET", SECRET)
    beads = beads_at(tmp_path)
    human_bead(beads)
    assert sync_cycle(_Orch(_cfg(tmp_path, "http://127.0.0.1:1"), beads)) is None


def test_intake_default_needs_a_hub_and_an_executor():
    c = Config()
    assert intake_enabled(c.hub) is False
    c.hub.url = "https://h"
    assert intake_enabled(c.hub) is False
    c.hub.executor = "claude"
    assert intake_enabled(c.hub) is True
    c.hub.intake = False
    assert intake_enabled(c.hub) is False


def test_config_reads_human_sync_and_a_tristate_intake(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("hub:\n  url: https://h.example\n  human: dana\n  sync: false\n")
    h = Config.load(str(p)).hub
    assert (h.human, h.sync, h.intake) == ("dana", False, None)


# ------------------------------------------------------------------ CLI

def test_the_work_commands_round_trip_through_the_hub(hub, tmp_path, monkeypatch):
    state, url = hub
    monkeypatch.setenv("AGENTCO_HUB_SECRET", SECRET)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"tasks_path: {tmp_path}/tasks.jsonl\nhub:\n  url: {url}\n  actor: rt\n  human: dana\n")
    # the fake hub is http on loopback; the real check allows that only for loopback
    run = lambda *a: CliRunner().invoke(main, ["--config", str(cfg), *a], catch_exceptions=False)
    out = run("work", "new", "Approve vendor", "--kind", "decision", "--assign", "dana", "--json")
    assert out.exit_code == 0, out.output
    made = json.loads(out.output.strip().splitlines()[-1])
    assert made["hubItem"] and made["kind"] == "decision"
    assert state.items[made["hubItem"]]["metadata"]["work_kind"] == "decision"
    listing = run("work", "list")
    assert "Approve vendor" in listing.output and made["hubItem"] in listing.output
    assert run("work", "snooze", made["id"], "2d").exit_code == 0
    assert state.items[made["hubItem"]]["metadata"]["snoozed_until"]
    assert run("work", "done", made["hubItem"]).exit_code == 0       # by hub id
    assert state.items[made["hubItem"]]["status"] == "done"
    assert "no open work items" in run("work", "list").output
    again = run("work", "new", "Other", "--assign", "dana")
    bead = again.output.split()[0]
    assert run("work", "decline", bead, "--reason", "nope").exit_code == 0
    assert [i for i in state.items.values() if i["title"] == "Other"][0]["assigned_agent"] is None


def test_work_done_settles_an_item_another_node_filed(hub, tmp_path, monkeypatch):
    state, url = hub
    monkeypatch.setenv("AGENTCO_HUB_SECRET", SECRET)

    def node(name):
        cfg = tmp_path / f"{name}.yaml"
        cfg.write_text(f"tasks_path: {tmp_path}/{name}.jsonl\nhub:\n  url: {url}\n  actor: rt\n  human: dana\n")
        return lambda *a: CliRunner().invoke(main, ["--config", str(cfg), *a])

    first, second = node("first"), node("second")
    out = first("work", "new", "Review the widget export", "--assign", "dana", "--json")
    item = json.loads(out.output.strip().splitlines()[-1])["hubItem"]
    done = second("work", "done", item, "-r", "reviewed")          # the second node holds no bead for it
    assert done.exit_code == 0, done.output
    assert "done at the hub" in done.output
    assert state.items[item]["status"] == "done"


def test_work_done_on_an_unknown_reference_still_fails(hub, tmp_path, monkeypatch):
    state, url = hub
    monkeypatch.setenv("AGENTCO_HUB_SECRET", SECRET)
    with_hub = tmp_path / "a.yaml"
    with_hub.write_text(f"tasks_path: {tmp_path}/a.jsonl\nhub:\n  url: {url}\n  actor: rt\n  human: dana\n")
    out = CliRunner().invoke(main, ["--config", str(with_hub), "work", "done", "w-nope"])
    assert out.exit_code != 0 and "did not settle" in out.output
    no_hub = tmp_path / "b.yaml"
    no_hub.write_text(f"tasks_path: {tmp_path}/b.jsonl\n")
    out = CliRunner().invoke(main, ["--config", str(no_hub), "work", "done", "w-nope"])
    assert out.exit_code != 0 and "no work item" in out.output
