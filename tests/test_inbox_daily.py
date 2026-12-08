"""Daily brief, loop closing, dedupe, names and the assigned-issue snapshot.
Synthetic data only."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agentco_harness.ext.jira_inbox import JiraInboxAdapter, map_assigned
from agentco_harness.ext.slack_inbox import SlackInboxAdapter
from agentco_harness.feeds import FeedResult
from agentco_harness.inbox import handler as H
from agentco_harness.inbox.brief import BriefEntry
from agentco_harness.inbox.daily import AssignedTracker, DayLog, render_section, write_daily
from agentco_harness.inbox.ledger import OpenLoopLedger
from agentco_harness.inbox.model import InboxItem
from agentco_harness.inbox.triage import TriageConfig, triage

from .test_inbox_handler import ME, NOW, ROUTES, SECRET, Env, _jira_env

T0 = NOW.timestamp() - 3600


def item(cid="C1", ts=None, author="U9", kind="channel", **kw):
    return InboxItem(source=kw.pop("source", "slack"), container_id=cid, container_kind=kind,
                     author=author, ts=ts or f"{T0:.6f}", **kw)


def entry(key="k1", ts=None, thread_ts="", cid="C1", kind="channel", link="", **kw):
    return BriefEntry(item_key=key, label=kw.pop("label", "needs_reply"), reason="r", floor=True,
                      source=kw.pop("source", "slack"), container=cid, container_kind=kind,
                      author="U9", ts=ts or f"{T0:.6f}", permalink=link, retention="strict",
                      summary="wants a decision on the rollout", thread_ts=thread_ts, **kw)


# -- dedupe -------------------------------------------------------------------------------


def test_same_message_from_channel_and_sweep_is_listed_once():
    a = item(source="slack:sweep")
    b = item(addressed_to_me=True, author_name="Ana")
    c = item(cid="C2")
    out = H.dedupe_items([a, b, c])
    assert len(out) == 2 and out[0] is b and out[1] is c


def test_handler_lists_a_message_seen_twice_once(tmp_path):
    row = {"id": "1700000010.1", "author": "U9", "author_name": "Ana", "ts": "1700000010.1",
           "permalink": "", "text": f"<@{ME}> {SECRET}"}
    e = Env(tmp_path, rows={"C1": [row], "C2": []}, sweep_mentions=True)
    base = e.feed

    def feed(prompt):
        if "search tool with query: <@" in prompt:
            e.calls.append(prompt)
            return FeedResult(data={"items": [{**row, "channel": "C1"}], "next_cursor": None})
        return base(prompt)

    e.feed = feed
    res = e.run()
    assert res.counts["items"] == 1
    assert e.brief_text().count("p1700000010") == 1
    assert "Ana" in e.brief_text() and "U9" not in e.brief_text()


# -- triage wording ------------------------------------------------------------------------


def test_floor_override_keeps_the_paraphrase_not_an_internal_code():
    it = item(kind="dm", text="hello")
    res = triage([it], TriageConfig(me=ME), lambda p: [{"key": p[0]["key"], "label": "noise",
                                                       "reason": "asks for the deck"}],
                 agent="claude", routes=ROUTES)
    assert res[0].label == "needs_reply" and res[0].reason == "asks for the deck"
    assert "floor:" not in res[0].reason


# -- loop closing -------------------------------------------------------------------------


def _ledger(tmp_path, now=NOW):
    return OpenLoopLedger(tmp_path, clock=lambda: now)


def test_reply_in_the_thread_closes_the_loop(tmp_path):
    led = _ledger(tmp_path)
    led.add(entry(ts="1700000100.1", thread_ts="1700000000.1"))
    led.observe_own_items([item(ts="1700000200.1", author=ME, thread_ts="1700000000.1")])
    assert led.open_items() == []


def test_later_dm_message_closes_a_dm_loop_but_a_channel_message_does_not(tmp_path):
    led = _ledger(tmp_path)
    led.add(entry("dm", cid="D1", kind="dm", ts="1700000100.1"))
    led.add(entry("ch", cid="C1", ts="1700000100.1"))
    led.observe_own_items([item(cid="D1", kind="dm", ts="1700000200.1", author=ME),
                           item(cid="C1", ts="1700000200.1", author=ME)])
    assert [o.key for o in led.open_items()] == ["ch"]


def test_an_older_own_message_does_not_close_a_loop(tmp_path):
    led = _ledger(tmp_path)
    led.add(entry(cid="D1", kind="dm", ts="1700000100.1"))
    led.observe_own_items([item(cid="D1", kind="dm", ts="1700000050.1", author=ME)])
    assert len(led.open_items()) == 1


def test_own_comment_on_the_same_issue_closes_a_jira_loop(tmp_path):
    led = _ledger(tmp_path)
    led.add(entry(source="jira", ts="1700000100.0",
                  link="https://x.invalid/browse/ABC-1?focusedCommentId=5"))
    led.observe_own_items([item(source="jira", ts="1700000200.0", author=ME,
                                permalink="https://x.invalid/browse/ABC-1?focusedCommentId=9")])
    assert led.open_items() == []


def test_loops_expire_after_the_max_age(tmp_path):
    _ledger(tmp_path).add(entry())
    later = _ledger(tmp_path, NOW + timedelta(days=15))
    assert later.expire_older_than(timedelta(days=14)) and later.open_items() == []


def test_handler_closes_a_dm_loop_from_the_own_message_sweep(tmp_path):
    e = Env(tmp_path, rows={"C1": [], "C2": []}, sweep_mentions=True)
    led = OpenLoopLedger(tmp_path / "state", clock=lambda: NOW)
    led.add(entry(cid="D1", kind="dm", ts="1700000100.1"))
    base = e.feed

    def feed(prompt):
        if "from:<@" in prompt:
            return FeedResult(data={"items": [{"id": "x", "author": ME, "ts": "1700000300.1",
                                               "permalink": "", "text": "", "channel": "D1"}],
                                    "next_cursor": None})
        return base(prompt)

    e.feed = feed
    res = e.run()
    assert res.counts["loops_closed"] == 1 and led.open_items() == []


# -- daily brief ----------------------------------------------------------------------------


def test_daily_brief_shows_waiting_loops_across_runs_and_urgent_first(tmp_path):
    ts = f"{NOW.timestamp() - 600:.1f}"
    e = Env(tmp_path, rows={
        "C1": [{"id": ts, "author": "U9", "ts": ts, "permalink": "", "text": f"<@{ME}> {SECRET}"}],
        "C2": [{"id": ts, "author": "U8", "ts": ts, "permalink": "", "text": f"plain {SECRET}"}]})
    e.run()
    e.rows = {}
    e.run(now=NOW.replace(hour=15))  # nothing new this hour
    daily = (tmp_path / "vault" / f"daily-{NOW.astimezone().strftime('%Y-%m-%d')}.md").read_text()
    assert daily.startswith("# Brief ")
    assert "### Urgent (1)" in daily and "### Waiting on you (1)" in daily
    assert daily.index("### Urgent") < daily.index("### Waiting on you")
    assert "2 runs today" in daily and SECRET not in daily


def test_two_sources_share_one_daily_file(tmp_path):
    day = {"runs": 1, "last_run": NOW.isoformat(), "entries": {}}
    write_daily(tmp_path, "jira", render_section("jira", day, [], NOW, assigned=[]), NOW)
    p = write_daily(tmp_path, "slack", render_section("slack", day, [], NOW), NOW)
    text = p.read_text()
    assert text.index("## Slack") < text.index("## Jira") and "None assigned" in text


def test_failed_run_is_loud_in_the_daily_brief(tmp_path):
    env = Env(tmp_path)
    env.feed = lambda prompt: FeedResult(data={"error": "x"})
    res = env.run()
    assert res.status == "failed"
    daily = next((env.tmp / "vault").glob("daily-*.md")).read_text()
    assert "1 FAILED" in daily


def test_day_log_keeps_one_row_per_item(tmp_path):
    log = DayLog(tmp_path, NOW)
    log.record([entry("a")], NOW)
    data = log.record([entry("a"), entry("b")], NOW)
    assert len(DayLog.entries(data)) == 2 and data["runs"] == 2


# -- assigned issues -------------------------------------------------------------------------


def issue(key="ABC-1", status="To Do", cat="To Do", **kw):
    return {"key": key, "summary": "Build the export", "status": status, "status_category": cat,
            "priority": "High", "due": "2026-12-10", "updated": "", "sprint": "", "blocked": False, **kw}


def test_tracker_marks_status_changes_and_issues_that_left(tmp_path):
    tr = AssignedTracker(tmp_path)
    tr.update([issue(), issue("ABC-2")], NOW)
    rows = {r["key"]: r for r in tr.update([issue(status="In Progress", cat="In Progress")],
                                           NOW + timedelta(hours=1))}
    assert rows["ABC-1"]["prev_status"] == "To Do" and rows["ABC-1"]["status_since"]
    assert rows["ABC-2"].get("gone_at")
    text = render_section("jira", {}, [], NOW + timedelta(hours=1), assigned=list(rows.values()),
                          base_url="https://x.invalid")
    assert "To Do → In Progress today" in text and "Left your list today" in text
    assert "https://x.invalid/browse/ABC-1" in text and "due 2026-12-10" in text


def test_blocked_issues_are_listed_first(tmp_path):
    text = render_section("jira", {}, [], NOW, assigned=[
        issue("ABC-1", status="In Progress", cat="In Progress"), issue("ABC-2", blocked=True)])
    assert text.index("**Blocked**") < text.index("**In progress**")


def test_map_assigned_validates_rows():
    assert map_assigned({"key": "bad", "summary": "s", "status": "x"}) is None
    m = map_assigned({"key": "ABC-1", "summary": "s " * 200, "status": "Done", "due": "2026-12-10T00:00",
                      "blocked": "yes"})
    assert m and len(m["summary"]) <= 120 and m["due"] == "2026-12-10" and m["blocked"] is False


def test_fetch_assigned_is_one_call_and_off_without_jql():
    calls = []

    def run(prompt):
        calls.append(prompt)
        return FeedResult(data={"issues": [issue(), issue(), {"key": "nope"}]})

    a = JiraInboxAdapter(user_id="acct:me", filters=[{"id": "mine", "jql": "assignee = currentUser()"}],
                         feed_run=run, assigned_jql="assignee = currentUser()", assigned_run=run)
    assert [r["key"] for r in a.fetch_assigned()] == ["ABC-1"] and len(calls) == 1
    off = JiraInboxAdapter(user_id="acct:me", filters=[{"id": "mine", "jql": "x = 1"}], feed_run=run)
    assert off.fetch_assigned() is None


def test_handler_writes_your_issues_for_jira(tmp_path):
    e = _jira_env(tmp_path, assigned_jql="assignee = currentUser() AND statusCategory != Done",
                  daily_dir=str(tmp_path / "daily"))
    base = e.feed

    def feed(prompt):
        if "Return {\"issues\"" in prompt:
            return FeedResult(data={"issues": [issue(blocked=True)]})
        return base(prompt)

    e.feed = feed
    res = e.run()
    assert res.status == "ok" and "assigned_failed" not in res.counts
    daily = next((tmp_path / "daily").glob("daily-*.md")).read_text()
    assert "### Your issues (1)" in daily and "**Blocked**" in daily and "ABC-1" in daily
    assert "(channel)" not in daily


# -- slack names and own sweep -------------------------------------------------------------


def test_slack_rows_carry_display_name_and_thread():
    a = SlackInboxAdapter(user_id=ME, allowlist=["C1"], feed_run=lambda p: None)
    it = a._to_item({"ts": "1700000100.1", "author": "U9", "author_name": "Ana",
                     "thread_ts": "1700000000.1", "text": "x"}, "C1", "channel", mentions_sweep=False)
    assert it.author == "U9" and it.author_name == "Ana" and it.thread_ts == "1700000000.1"


def test_own_sweep_asks_for_metadata_only():
    seen = []
    a = SlackInboxAdapter(user_id=ME, allowlist=["C1"], clock=lambda: 1700000000.0,
                          feed_run=lambda p: seen.append(p) or FeedResult(data={"items": [
                              {"id": "1", "author": ME, "ts": "1700000300.1", "permalink": "",
                               "text": "", "channel": "D1"}], "next_cursor": None}))
    got = a.sweep_own()
    assert len(seen) == 1 and f"from:<@{ME}>" in seen[0] and "empty string" in seen[0]
    assert got[0].container_kind == "dm" and got[0].author == ME
