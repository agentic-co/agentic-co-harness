"""Hourly inbox handler. Synthetic data only; feed_run, clock, preflight, notifier stubbed."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

import agentco_harness.orchestrator as orchestrator_mod
from agentco_harness import schedules
from agentco_harness.beads import TaskStatus
from agentco_harness.config import AgentConfig, Config, LLMConfig
from agentco_harness.egress import Route
from agentco_harness.feeds import FeedFailure, FeedResult, PreflightFailure, PreflightOk
from agentco_harness.feeds import profile as profile_mod
from agentco_harness.inbox import handler as H
from agentco_harness.inbox.urgent import (
    FileSink,
    build_notifier,
    build_urgent_payload,
    register_urgent_sink,
)
from agentco_harness.inbox.watermark import WatermarkStore

SECRET = "zz-secret-body-zz"
ME = "U0ME"
NOW = datetime(2026, 12, 1, 14, 30, tzinfo=timezone.utc)  # a Tuesday
ROUTES = {"NATIVE": Route("NATIVE", "anthropic", "m", "RESTRICTED", "RESTRICTED", True)}
TEMPLATE = Path(profile_mod.TEMPLATES_DIR) / "slack.yaml"


class Env:
    """A node: config, state dirs, stub feed, stub clock."""

    def __init__(self, tmp_path: Path, rows=None, **cfg):
        self.tmp = tmp_path
        self.tasks = tmp_path / "node" / "tasks.jsonl"
        self.tasks.parent.mkdir(parents=True, exist_ok=True)
        prof = tmp_path / "profile.yaml"
        src = cfg.get("source")  # these check the profile's tool names
        shutil.copy(TEMPLATE.with_name(f"{src}.yaml") if src in ("github", "ado", "jira") else TEMPLATE, prof)
        raw = {
            "user_id": ME, "allowlist": ["C1", "C2"], "feed_profile": str(prof),
            "output_dir": str(tmp_path / "vault"), "state_dir": str(tmp_path / "state"),
            "workspace_base_url": "https://example.test",
            "working_hours": {"always": True}, "sweep_mentions": False,
            "keywords": ["outage"], "initial_lookback_hours": 1e6,  # fixtures use old ts
        }
        raw.update(cfg)
        self.config = H.InboxConfig.from_dict(raw)
        self.rows = rows if rows is not None else {
            "C1": [{"id": "1700000010.1", "author": "U9", "ts": "1700000010.1",
                    "permalink": "https://example.test/p1", "text": f"<@{ME}> {SECRET}"}],
            "C2": [{"id": "1700000020.1", "author": "U8", "ts": "1700000020.1",
                    "permalink": "https://example.test/p2", "text": f"plain {SECRET}"}],
        }
        self.t = 0.0
        self.calls: list[str] = []
        self.step = 0.0
        self.sent: list[dict] = []

    def clock(self):
        return self.t

    def feed(self, prompt):
        self.calls.append(prompt)
        self.t += self.step
        m = re.search(r"channel_id\): (\w+)", prompt)
        if "read ONE Slack conversation" in prompt and m:
            return FeedResult(data={"items": list(self.rows.get(m.group(1), [])), "next_cursor": None})
        return FeedResult(data={"items": [], "next_cursor": None})

    @staticmethod
    def labeller(payload):
        return [{"key": p["key"], "label": "needs_reply", "reason": "someone wants an answer"}
                for p in payload]

    class Notifier:
        def __init__(self, sink): self.sink = sink
        def send(self, payload): self.sink.append(payload)

    def run(self, now=NOW, **kw):
        kw.setdefault("preflight_fn", lambda profile: PreflightOk(server="s"))
        kw.setdefault("notifier", Env.Notifier(self.sent))
        return H.run_inbox_triage(
            type("B", (), {"id": "ac-test"})(), self.config, tasks_path=self.tasks, now=now,
            clock=self.clock, feed_run=self.feed, labeller=self.labeller,
            triage_kwargs={"routes": ROUTES}, **kw)

    def observations(self):
        return [r for r in schedules.read_ledger(self.tasks)
                if r.get("type") == "observation" and r.get("subject") == H.SCHEDULE_ID]

    def wm(self):
        return WatermarkStore(self.tmp / "state" / "watermarks.json")

    def brief_text(self):
        files = sorted((self.tmp / "vault").glob("brief-*.md"))
        return "".join(f.read_text() for f in files)


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


# -- required behaviours -------------------------------------------------------------


def test_two_cycles_in_one_period_produce_one_run(env):
    first = env.run()
    second = env.run(now=NOW.replace(minute=55))
    assert first.status == "ok" and second.status == "duplicate"
    assert env.brief_text().count("## Run ") == 1
    assert len(env.observations()) == 1
    n = len(env.calls)
    env.run(now=NOW.replace(minute=58))
    assert len(env.calls) == n  # the duplicate never touched the feed


def test_next_period_runs_again(env):
    env.run()
    nxt = env.run(now=NOW.replace(hour=15))
    assert nxt.status == "ok"
    assert len(env.observations()) == 2


def test_time_budget_stops_cleanly_and_leaves_unfetched_watermarks(env):
    env.config = H.InboxConfig.from_dict({**_raw(env), "time_budget_minutes": 10})
    env.step = 700  # one container blows the 600s budget
    res = env.run()
    assert res.status == "partial" and res.code == "time_budget"
    assert res.counts["containers_fetched"] == 1
    assert res.counts["containers_skipped_budget"] == 1
    assert env.wm().get("slack", "C1") == "1700000010.1"
    assert env.wm().get("slack", "C2") is None  # unfetched: not committed
    assert "Heartbeat" in env.brief_text()


def test_preflight_failure_is_loud(env):
    fail = PreflightFailure(reason="slack: MCP needs auth", detail="refresh it")
    res = env.run(preflight_fn=lambda profile: fail)
    assert res.status == "failed" and res.code == "preflight" and not res.ok
    text = env.brief_text()
    assert "FEED FAILED" in text and "NOT checked" in text
    assert env.calls == []  # nothing fetched
    assert env.wm().get("slack", "C1") is None
    assert [p["kind"] for p in env.sent] == ["feed_failed"]
    assert env.observations()[0]["detail"] == "failed:preflight"


def test_skip_outside_hours_writes_heartbeat_not_silence(tmp_path):
    e = Env(tmp_path, working_hours={"timezone": "UTC", "start": "08:00", "end": "18:00"})
    night = NOW.replace(hour=3)
    res = e.run(now=night)
    assert res.status == "skipped" and res.ok
    assert e.calls == []
    obs = e.observations()
    assert len(obs) == 1 and obs[0]["detail"] == "skipped:outside_working_hours"
    # a weekend hour is skipped too, and a skip heartbeat is not a silent gap
    sat = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
    assert e.run(now=sat).status == "skipped"
    assert H.silent_gap(e.tasks, night.replace(hour=6), min_periods=3,
                        first_expected=night.replace(hour=2)) == []


def test_24x7_override_runs_at_night(env):
    assert env.run(now=NOW.replace(hour=3)).status == "ok"


def test_brief_is_written_before_watermark_commit_and_crash_loses_nothing(env, monkeypatch):
    real_commit = WatermarkStore.commit

    def boom(self):
        raise RuntimeError("crash between brief and commit")

    monkeypatch.setattr(WatermarkStore, "commit", boom)
    with pytest.raises(RuntimeError):
        env.run()
    assert "## Run" in env.brief_text()  # brief already durable
    assert env.wm().get("slack", "C1") is None  # cursor untouched

    monkeypatch.setattr(WatermarkStore, "commit", real_commit)
    env.calls.clear()
    res = env.run(now=NOW.replace(hour=15))
    assert res.status == "ok" and res.counts["items"] == 2  # re-fetched, not lost
    assert env.wm().get("slack", "C1") == "1700000010.1"


def test_urgent_ping_is_sent_after_commit_and_is_content_free(env):
    res = env.run()
    assert res.counts["urgent"] == 1  # the mention; the plain C2 message is not urgent
    assert len(env.sent) == 1
    blob = json.dumps(env.sent) + res.payload()
    assert SECRET not in blob and "someone wants an answer" not in blob
    p = env.sent[0]
    assert p["kind"] == "urgent_item" and p["container_id"] == "C1"
    assert p["permalink"] == "https://example.test/archives/C1/p17000000101" and p["reason"] == "mention"
    assert set(p) <= {"kind", "count", "container_id", "permalink", "item_key", "reason"}


def test_ping_cap_collapses_to_a_count(tmp_path):
    rows = {"C1": [{"id": f"17000000{i}0.1", "author": "U9", "ts": f"17000000{i}0.1",
                    "permalink": "", "text": f"<@{ME}> {SECRET}"} for i in range(4)]}
    e = Env(tmp_path, rows=rows, max_pings_per_run=2)
    e.run()
    assert [p["kind"] for p in e.sent] == ["urgent_item", "urgent_item", "urgent_summary"]
    assert e.sent[-1]["count"] == 2


def test_default_sink_is_a_local_file(tmp_path):
    e = Env(tmp_path)
    H.run_inbox_triage(
        type("B", (), {"id": "b"})(), e.config, tasks_path=e.tasks, now=NOW, clock=e.clock,
        feed_run=e.feed, labeller=e.labeller, triage_kwargs={"routes": ROUTES},
        preflight_fn=lambda p: PreflightOk(server="s"))
    lines = (tmp_path / "state" / "urgent.jsonl").read_text().splitlines()
    assert json.loads(lines[0])["kind"] == "urgent_item"
    assert SECRET not in "".join(lines)


def test_a_dead_notifier_never_fails_the_run(env):
    class Dead:
        def send(self, payload): raise OSError("channel down")

    res = env.run(notifier=Dead())
    assert res.status == "ok" and res.counts["ping_errors"] == 1


def test_all_containers_failing_is_a_loud_failure(env):
    env.feed = lambda prompt: FeedFailure("claude run timed out")
    res = env.run()
    assert res.status == "failed" and res.code == "fetch"
    assert "FEED FAILED" in env.brief_text()


def test_open_loop_recorded_and_own_reply_closes_it(env):
    env.run()
    ledger = H.OpenLoopLedger(env.tmp / "state", clock=lambda: NOW)
    assert len(ledger.open_items()) == 2  # labeller said needs_reply for both
    first = ledger.open_items()[0]
    env.rows = {}

    def feed(prompt):
        if "replies of ONE" in prompt and f"message_ts (the thread's parent message ts): {first.thread_ts}" in prompt:
            return FeedResult(data={"items": [{"id": "1700099999.1", "author": ME, "ts": "1700099999.1",
                                               "permalink": "", "text": "on it"}], "next_cursor": None})
        return FeedResult(data={"items": [], "next_cursor": None})

    env.feed = feed
    env.run(now=NOW.replace(hour=15))
    assert first.key not in {o.key for o in ledger.open_items()}


# -- urgent payload ---------------------------------------------------------------------


def test_payload_builder_rejects_prose_and_unknown_kinds():
    with pytest.raises(ValueError):
        build_urgent_payload("urgent_item", reason="please reply to the invoice question")
    with pytest.raises(ValueError):
        build_urgent_payload("urgent_item", permalink="see the message about the invoice")
    with pytest.raises(ValueError):
        build_urgent_payload("custom_text")
    ok = build_urgent_payload("urgent_item", container_id="C1", item_key="slack\x1fC1\x1f1.2", reason="mention")
    assert ok["item_key"] == "slack|C1|1.2"


def test_sink_is_config_selected_without_handler_changes(tmp_path):
    got = []
    register_urgent_sink("test-chan", lambda cfg: type("S", (), {"send": lambda s, p: got.append((cfg["room"], p))})())
    n = build_notifier({"sink": "test-chan", "room": "r1"}, default_path=tmp_path / "x")
    n.send({"kind": "urgent_item", "count": 1})
    assert got == [("r1", {"kind": "urgent_item", "count": 1})]
    assert isinstance(build_notifier(None, default_path=tmp_path / "u.jsonl"), FileSink)
    with pytest.raises(ValueError):
        build_notifier({"sink": "nope"}, default_path=tmp_path / "u")


# -- silent-hours audit ------------------------------------------------------------------


def test_three_missing_hours_are_flagged_and_any_heartbeat_clears_it(tmp_path):
    tasks = tmp_path / "tasks.jsonl"
    now = NOW  # 14:30; completed periods are 13, 12, 11
    assert H.silent_gap(tasks, now) == ["2026-12-01T13", "2026-12-01T12", "2026-12-01T11"]
    schedules.observe(tasks, H.SCHEDULE_ID, "2026-12-01T12", detail="skipped:outside_working_hours", now=now)
    assert H.silent_gap(tasks, now) == []  # consecutive means ALL three are missing
    assert H.silent_gap(tasks, now, min_periods=1) == ["2026-12-01T13"]
    # not yet expected -> not silent
    assert H.silent_gap(tmp_path / "other.jsonl", now, first_expected=now.replace(hour=13)) == []


def test_first_run_is_not_a_gap(env):
    env.run()
    assert "silent_hours" not in [p["kind"] for p in env.sent]


def test_run_after_a_silent_gap_reports_it(env):
    schedules.observe(env.tasks, H.SCHEDULE_ID, "2026-12-01T09", now=NOW.replace(hour=9))
    res = env.run()
    assert res.counts["silent_gap_periods"] == 3
    assert "silent_hours" in [p["kind"] for p in env.sent]


# -- cycle-handler seam -------------------------------------------------------------------


@pytest.fixture
def clean_registry():
    saved = dict(orchestrator_mod.CYCLE_HANDLERS)
    yield
    orchestrator_mod.CYCLE_HANDLERS.clear()
    orchestrator_mod.CYCLE_HANDLERS.update(saved)


def _orch(tmp_path) -> orchestrator_mod.Orchestrator:
    config = Config()
    config.tasks_path = str(tmp_path / "node" / "tasks.jsonl")
    config.llm = LLMConfig(default_provider="lmstudio", default_model="local-model")
    config.agents = {"claude": AgentConfig(model="local-model")}
    config.notify.enabled = False
    return orchestrator_mod.Orchestrator(config)


def test_register_adds_the_cycle_handler(clean_registry):
    H.register()
    assert orchestrator_mod.CYCLE_HANDLERS["inbox_triage"] is H.handle_inbox_triage


def test_handler_without_config_fails_the_bead_visibly(tmp_path, monkeypatch, clean_registry):
    monkeypatch.delenv(H.CONFIG_ENV, raising=False)
    H.register()
    orch = _orch(tmp_path)
    task = orch.beads.create(title="inbox", description="", metadata={"type": "inbox_triage"})
    assert orch._execute_cycle_task(task) is False
    done = orch.beads.get(task.id)
    assert done.status == TaskStatus.FAILED
    assert "InboxConfigError" in done.result


def test_handler_duplicate_bead_in_same_hour_is_done_without_a_second_run(tmp_path, monkeypatch, clean_registry):
    Env(tmp_path)  # writes profile.yaml
    cfg = tmp_path / "inbox.yaml"
    cfg.write_text(json.dumps({
        "user_id": ME, "allowlist": ["C1"], "feed_profile": str(tmp_path / "profile.yaml"),
        "output_dir": str(tmp_path / "vault"), "state_dir": str(tmp_path / "state"),
        "working_hours": {"always": True}, "sweep_mentions": False}))
    H.register()
    orch = _orch(tmp_path)
    meta = {"type": "inbox_triage", "inbox_config": str(cfg)}
    a = orch.beads.create(title="inbox", description="", metadata=dict(meta))
    b = orch.beads.create(title="inbox", description="", metadata=dict(meta))
    monkeypatch.setattr(H, "preflight", lambda profile: PreflightFailure(reason="x"))
    assert orch._execute_cycle_task(a) is False  # preflight failed -> bead FAILED, loudly
    assert orch.beads.get(a.id).status == TaskStatus.FAILED
    assert json.loads(orch.beads.get(a.id).result)["code"] == "preflight"
    # same hour: second bead is a duplicate, completes without running
    assert orch._execute_cycle_task(b) is True
    assert json.loads(orch.beads.get(b.id).result)["status"] == "duplicate"


def test_slack_and_jira_in_the_same_hour_do_not_reserve_each_other(tmp_path, monkeypatch, clean_registry):
    Env(tmp_path)  # writes profile.yaml
    common = {"user_id": ME, "feed_profile": str(tmp_path / "profile.yaml"),
              "working_hours": {"always": True}, "sweep_mentions": False}
    slack = tmp_path / "slack.yaml"
    slack.write_text(json.dumps({**common, "allowlist": ["C1"], "output_dir": str(tmp_path / "s"),
                                 "state_dir": str(tmp_path / "s-state")}))
    jira = tmp_path / "jira.yaml"
    jira.write_text(json.dumps({**common, "source": "jira", "workspace_base_url": "https://site.example",
                                "jql_filters": [{"id": "mine", "jql": "assignee = currentUser()"}],
                                "output_dir": str(tmp_path / "j"), "state_dir": str(tmp_path / "j-state")}))
    H.register()
    orch = _orch(tmp_path)
    a = orch.beads.create(title="slack", description="", metadata={"type": "inbox_triage", "inbox_config": str(slack)})
    b = orch.beads.create(title="jira", description="", metadata={"type": "inbox_triage", "inbox_config": str(jira)})
    monkeypatch.setattr(H, "preflight", lambda profile: PreflightFailure(reason="x"))
    orch._execute_cycle_task(a)
    orch._execute_cycle_task(b)
    # both actually ran (and failed preflight); neither was turned away as a duplicate
    assert json.loads(orch.beads.get(a.id).result)["code"] == "preflight"
    assert json.loads(orch.beads.get(b.id).result)["code"] == "preflight"
    assert H.schedule_subject("slack") == H.SCHEDULE_ID
    assert H.schedule_subject("jira") != H.SCHEDULE_ID


# -- config ----------------------------------------------------------------------------------


def _raw(env: Env) -> dict:
    c = env.config
    return {"user_id": c.user_id, "allowlist": list(c.allowlist), "feed_profile": c.feed_profile,
            "output_dir": c.output_dir, "state_dir": c.state_dir, "working_hours": {"always": True},
            "sweep_mentions": False, "initial_lookback_hours": 1e6}


def test_config_requires_private_fields_and_validates():
    with pytest.raises(H.InboxConfigError):
        H.InboxConfig.from_dict({"user_id": ME})
    with pytest.raises(H.InboxConfigError):
        H.InboxConfig.from_dict({"user_id": ME, "allowlist": ["C1"], "feed_profile": "p",
                                 "output_dir": "o", "working_hours": {"days": ["funday"]}})
    c = H.InboxConfig.from_dict({"user_id": ME, "allowlist": ["C1"], "feed_profile": "p", "output_dir": "o"})
    assert c.budget_seconds == 720 and c.hours.start == "08:00" and c.hours.days == ("mon", "tue", "wed", "thu", "fri")


def test_shipped_slack_template_schema_is_replaced_by_adapter_contract(monkeypatch):
    """The template's example schema must never gate real adapter rows."""
    import dataclasses
    from agentco_harness.ext.slack_inbox import OUTPUT_SCHEMA, SlackInboxAdapter
    from agentco_harness.feeds import load_profile
    from agentco_harness.feeds.profile import TEMPLATES_DIR
    import agentco_harness.ext.slack_inbox as si

    seen = {}
    monkeypatch.setattr(si, "run_feed", lambda p, prompt: seen.setdefault("schema", p.output_schema))
    prof = load_profile(TEMPLATES_DIR / "slack.yaml")
    assert prof.output_schema != OUTPUT_SCHEMA
    ad = SlackInboxAdapter(user_id="U0TEST000", allowlist=["C0TEST000"], profile=prof)
    ad._run("x")
    assert seen.get("schema") == OUTPUT_SCHEMA


# -- real schemas through the real runner (only the subprocess stubbed) ---------------


def _real_cmd(rows_by_chan, label_calls):
    """Subprocess stub: answers the adapter with raw rows and the labeller with labels."""
    def run(argv, **kw):
        if argv[-2:] == ["mcp", "list"]:
            return subprocess.CompletedProcess([], 0, "plugin:slack:slack: https://x - ✓ Connected\n", "")
        prompt = kw.get("input", "")
        if "You label chat messages" in prompt:
            keys = re.findall(r'"key": "([^"]+)"', prompt)
            label_calls.append(len(keys))
            data = {"items": [{"key": json.loads(f'"{k}"'), "label": "needs_reply", "reason": "paraphrase"} for k in keys]}
        else:
            m = re.search(r"channel_id\): (\w+)", prompt)
            data = {"items": list(rows_by_chan.get(m.group(1) if m else "", [])), "next_cursor": None}
        return subprocess.CompletedProcess([], 0, json.dumps({"is_error": False, "structured_output": data}), "")
    return run


def test_real_schemas_real_runner_labeller_does_not_fail(tmp_path):
    rows = {"C1": [{"id": f"1700000{i:03d}.1", "author": "U9", "ts": f"1700000{i:03d}.1",
                    "permalink": "https://other.host/x", "text": f"plain {i}"} for i in range(1, 8)]}
    e = Env(tmp_path, label_batch_size=3)
    calls: list[int] = []
    res = H.run_inbox_triage(
        type("B", (), {"id": "ac-test"})(), e.config, tasks_path=e.tasks, now=NOW,
        preflight_fn=lambda profile: PreflightOk(server="s"), notifier=Env.Notifier(e.sent),
        run_cmd=_real_cmd(rows, calls), triage_kwargs={"routes": ROUTES})
    assert res.status == "ok" and res.counts["items"] == 7
    assert calls == [3, 3, 1]  # batched, one call each
    # a failed labeller would yield unclassified, never needs_reply
    assert res.counts["needs_reply"] == 7
    assert "labeller failed" not in e.brief_text()
    links = {i.permalink for i in H.OpenLoopLedger(e.config.state_path).open_items()}
    assert all(not l or l.startswith("https://example.test/archives/") for l in links)


def test_partial_labeller_failure_degrades_only_that_batch(tmp_path):
    rows = {"C1": [{"id": f"1700000{i:03d}.1", "author": "U9", "ts": f"1700000{i:03d}.1",
                    "permalink": "", "text": f"plain {i}"} for i in range(1, 5)]}
    e = Env(tmp_path, label_batch_size=2)
    calls: list[int] = []
    good = _real_cmd(rows, calls)

    def flaky(argv, **kw):
        if "You label chat messages" in kw.get("input", "") and len(calls) == 1:
            calls.append(0)
            return subprocess.CompletedProcess([], 0, json.dumps({"is_error": False, "result": "no json"}), "")
        return good(argv, **kw)

    res = H.run_inbox_triage(
        type("B", (), {"id": "ac-test"})(), e.config, tasks_path=e.tasks, now=NOW,
        preflight_fn=lambda profile: PreflightOk(server="s"), notifier=Env.Notifier(e.sent),
        run_cmd=flaky, triage_kwargs={"routes": ROUTES})
    assert res.status == "ok"
    assert e.brief_text().count("labeller failed") == 2  # only the second batch


def test_initial_lookback_config_default_and_validation():
    base = {"user_id": ME, "allowlist": ["C1"], "feed_profile": "p", "output_dir": "o"}
    assert H.InboxConfig.from_dict(base).initial_lookback_hours == 24
    with pytest.raises(H.InboxConfigError):
        H.InboxConfig.from_dict({**base, "initial_lookback_hours": 0})


def test_handler_passes_the_lookback_to_the_adapter(tmp_path):
    e = Env(tmp_path, initial_lookback_hours=24)
    e.rows = {"C1": [], "C2": []}
    e.run()
    now = NOW.timestamp()
    assert any(f"oldest={now - 86400:.6f}" in c for c in e.calls)


# -- source selection (slack default, jira by config) ------------------------------------


JIRA_FILTERS = [{"id": "mine", "jql": "assignee = currentUser()"}]


def _jira_env(tmp_path, **cfg):
    e = Env(tmp_path, source="jira", jql_filters=JIRA_FILTERS, allowlist=["ignored"],
            workspace_base_url="https://example.invalid", **cfg)
    iso = datetime.fromtimestamp(NOW.timestamp() - 120, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000+0000")
    row = {"kind": "comment", "key": "ABC-7", "id": "1", "comment_id": "55", "author": "Alex Example",
           "author_id": "acct:other", "ts": iso, "text": SECRET, "assignee_id": ME}

    def feed(prompt):
        e.calls.append(prompt)
        return FeedResult(data={"items": [row] if "jql (exact" in prompt else [], "next_cursor": None})

    e.feed = feed
    return e


def test_config_source_defaults_to_slack_and_validates(tmp_path):
    assert Env(tmp_path).config.source == "slack"
    with pytest.raises(H.InboxConfigError, match="source"):
        Env(tmp_path, source="discord")
    with pytest.raises(H.InboxConfigError, match="jql_filters"):
        Env(tmp_path, source="jira")
    with pytest.raises(H.InboxConfigError, match="jql_filters"):
        Env(tmp_path, source="jira", jql_filters=[{"id": "x"}])


def test_jira_config_derives_allowlist_from_filters(tmp_path):
    e = _jira_env(tmp_path)
    assert e.config.source == "jira" and e.config.allowlist == ("mine",)
    assert e.config.jql_filters == (("mine", "assignee = currentUser()"),)


def test_builder_selects_adapter_by_source(tmp_path):
    from agentco_harness.ext import jira_inbox, slack_inbox

    wm = WatermarkStore(tmp_path / "wm.json")
    j = H.build_inbox_adapter(_jira_env(tmp_path / "j").config, lambda p: None, wm, NOW)
    s = H.build_inbox_adapter(Env(tmp_path / "s").config, lambda p: None, wm, NOW)
    assert isinstance(j, jira_inbox.JiraInboxAdapter) and isinstance(s, slack_inbox.SlackInboxAdapter)


def test_handler_runs_jira_end_to_end(tmp_path):
    e = _jira_env(tmp_path)
    res = e.run()
    assert res.status == "ok", res
    assert res.counts["containers_fetched"] == 1 and res.counts["items"] == 1
    assert res.counts["needs_reply"] == 1
    brief = e.brief_text()
    assert "https://example.invalid/browse/ABC-7?focusedCommentId=55" in brief and SECRET not in brief
    assert any("jql (exact" in c for c in e.calls)
    # watermark is stored under the jira source and committed after the brief
    assert e.wm().get("jira", "mine") and e.wm().get("slack", "mine") is None
    again = e.run(now=datetime(2026, 12, 1, 15, 30, tzinfo=timezone.utc))
    assert again.counts["items"] == 0  # same item is not returned twice


# -- github: a review-request loop opened, then closed by a later own comment ------------------

GH_ME = "octo-me"
GH_FILTERS = [{"id": "reviews", "query": "is:pr is:open review-requested:@me"}]


def _gh_rows(*rows):
    def feed(prompt):
        return FeedResult(data={"items": list(rows), "next_cursor": None})
    return feed


def test_handler_github_review_request_loop_closes_on_own_comment(tmp_path):

    e = Env(tmp_path, source="github", filters=GH_FILTERS, allowlist=["ignored"], user_id=GH_ME,
            workspace_base_url="")
    assert e.config.source == "github" and e.config.allowlist == ("reviews",)
    base = NOW.timestamp()
    iso = lambda off: datetime.fromtimestamp(base + off, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    url = "https://github.com/octo-org/app/pull/7"
    pr = {"kind": "item", "repo": "octo-org/app", "number": 7, "is_pr": True, "title": SECRET,
          "author": "octo-other", "updated": iso(-300), "html_url": url, "assignees": [],
          "requested_reviewers": [GH_ME], "checks_state": None}
    calls = []

    def feed1(prompt):
        calls.append(prompt)
        return FeedResult(data={"items": [pr], "next_cursor": None})

    e.feed = feed1
    first = e.run()
    assert first.status == "ok", first
    assert first.counts["items"] == 1 and first.counts["needs_reply"] == 1
    brief = e.brief_text()
    assert url in brief and SECRET not in brief
    assert any("query (exact" in c and "sort:updated-asc" in c for c in calls)
    assert e.wm().get("github", "reviews") and e.wm().get("jira", "reviews") is None

    # later: the user answers on the same PR; the loop closes
    reply = {"kind": "comment", "repo": "octo-org/app", "number": 7, "is_pr": True, "comment_id": "501",
             "author": GH_ME, "ts": iso(1800), "text": f"LGTM {SECRET}", "html_url": url}
    pr_later = {**pr, "updated": iso(1805), "requested_reviewers": []}
    e.feed = _gh_rows(pr_later, reply)
    second = e.run(now=datetime.fromtimestamp(base + 3600, tz=timezone.utc))
    assert second.status == "ok", second
    assert second.counts["loops_closed"] == 1
    assert SECRET not in e.brief_text()


def test_handler_github_review_comment_on_own_pr_opens_a_loop_that_own_reply_closes(tmp_path):
    e = Env(tmp_path, source="github", filters=GH_FILTERS, allowlist=["ignored"], user_id=GH_ME,
            workspace_base_url="", adapter_options={"ignore_authors": ["noisy[bot]"]})
    base = NOW.timestamp()
    iso = lambda off: datetime.fromtimestamp(base + off, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    url = "https://github.com/octo-org/app/pull/7"
    pr = {"kind": "item", "repo": "octo-org/app", "number": 7, "is_pr": True, "title": SECRET,
          "author": GH_ME, "updated": iso(-300), "html_url": url, "assignees": []}
    bot = {"kind": "comment", "repo": "octo-org/app", "number": 7, "is_pr": True,
           "comment_type": "review_comment", "author": "some-reviewer", "ts": iso(-299),
           "text": SECRET, "html_url": url + "#discussion_r11"}
    e.feed = _gh_rows(pr, bot)
    first = e.run()
    assert first.status == "ok", first
    assert first.counts["needs_reply"] == 1 and first.counts["open_loops"] == 1
    brief = e.brief_text()
    assert "Review comment on your PR" in brief and url + "#discussion_r11" in brief
    assert SECRET not in brief

    reply = {**bot, "author": GH_ME, "ts": iso(1800), "html_url": url + "#discussion_r12"}
    e.feed = _gh_rows({**pr, "updated": iso(1801)}, reply)
    second = e.run(now=datetime.fromtimestamp(base + 3600, tz=timezone.utc))
    assert second.counts["loops_closed"] == 1 and second.counts["open_loops"] == 0


def test_handler_reports_a_profile_without_the_adapters_tools(tmp_path):
    e = Env(tmp_path, source="github", filters=GH_FILTERS, user_id=GH_ME)
    shutil.copy(TEMPLATE, e.config.feed_profile)  # a chat profile: no GitHub tools
    res = e.run()
    assert res.status == "failed" and res.code == "profile" and e.calls == []
    assert "FEED FAILED" in e.brief_text()


def test_handler_ado_review_comment_loop_closes_on_own_reply(tmp_path):
    me, base_url = "octo-me@example.com", "https://dev.azure.com/example-org"
    e = Env(tmp_path, source="ado", filters=[{"id": "mine", "query": "created"}], allowlist=["ignored"],
            user_id=me, workspace_base_url=base_url)
    base = NOW.timestamp()
    iso = lambda off: datetime.fromtimestamp(base + off, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    pr = {"kind": "pr", "project": "Example", "repo": "app", "pr_id": 7, "title": SECRET,
          "created_by": me, "created": iso(-600), "reviewers": []}
    bot = {"kind": "comment", "project": "Example", "repo": "app", "pr_id": 7, "thread_id": 3,
           "comment_id": 1, "author": "bot@example.com", "author_name": "Review Bot",
           "comment_type": 1, "ts": iso(-300), "text": SECRET}
    e.feed = _gh_rows(pr, bot)
    first = e.run()
    assert first.status == "ok", first
    assert first.counts["needs_reply"] == 1 and first.counts["open_loops"] == 1
    link = f"{base_url}/Example/_git/app/pullrequest/7?discussionId=3"
    brief = e.brief_text()
    assert link in brief and "Review comment on your PR" in brief and SECRET not in brief
    assert e.wm().get("ado", "mine")

    e.feed = _gh_rows(pr, {**bot, "comment_id": 2, "author": me, "ts": iso(1800)})
    second = e.run(now=datetime.fromtimestamp(base + 3600, tz=timezone.utc))
    assert second.counts["loops_closed"] == 1 and second.counts["open_loops"] == 0
