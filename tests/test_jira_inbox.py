"""JiraInboxAdapter tests. Synthetic data only; the feed run (or its subprocess) is stubbed."""

from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timezone

import pytest

from agentco_harness.ext import jira_inbox
from agentco_harness.ext.jira_inbox import (
    JiraFetchError,
    JiraInboxAdapter,
    NotAllowlisted,
    build_permalink,
    dedupe_key,
    involves_user,
    mentions_user,
    to_epoch,
)
from agentco_harness.feeds import FeedFailure, FeedResult, ProfileError, load_profile, run_feed
from agentco_harness.feeds.profile import TEMPLATES_DIR, write_verb_of
from agentco_harness.feeds.runner import _check
from agentco_harness.inbox import Container, InboxAdapter, WatermarkStore, get_inbox_adapter

SECRET = "zz-secret-body-zz"
ME = "acct:me-0001"
OTHER = "acct:other-0002"
BASE = "https://example.invalid"
FILTERS = [{"id": "mine", "jql": "assignee = currentUser()"}, {"id": "watch", "jql": "project = ABC"}]
# 2026-12-01T14:00:00Z
T0 = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc).timestamp()


def iso(offset_s=0.0):
    return datetime.fromtimestamp(T0 + offset_s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000+0000")


def comment(cid, offset, key="ABC-1", **kw):
    d = {"kind": "comment", "key": key, "id": "10001", "comment_id": str(cid), "author": "Alex Example",
         "author_id": OTHER, "ts": iso(offset), "text": SECRET, "assignee_id": None, "reporter_id": None,
         "mentioned_ids": []}
    d.update(kw)
    return d


def issue(offset, key="ABC-1", **kw):
    d = {"kind": "issue", "key": key, "id": "10001", "author": "", "author_id": "", "ts": iso(offset),
         "text": SECRET, "assignee_id": None, "reporter_id": None}
    d.update(kw)
    return d


def ok(items, nxt=None, **extra):
    return FeedResult(data={"items": items, "next_cursor": nxt, **extra})


class Stub:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.prompts: list[str] = []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        r = self.responses.pop(0)
        return r(prompt) if callable(r) else r


def make(stub, **kw):
    kw.setdefault("workspace_base_url", BASE)
    kw.setdefault("clock", lambda: T0 + 600)
    return JiraInboxAdapter(user_id=ME, filters=FILTERS, feed_run=stub, **kw)


MINE = Container("mine", "channel")


# -- template ------------------------------------------------------------------------


def test_template_loads_and_allows_only_read_tools():
    p = load_profile(TEMPLATES_DIR / "jira.yaml")
    assert p.kind == "jira" and p.mcp_server == "atlassian" and p.data_class == "CONFIDENTIAL"
    assert set(p.allowed_tools) == {
        "mcp__atlassian__atlassianUserInfo",
        "mcp__atlassian__getAccessibleAtlassianResources",
        "mcp__atlassian__searchJiraIssuesUsingJql",
        "mcp__atlassian__getJiraIssue",
        "mcp__atlassian__listJiraIssueComments",
    }
    # the only write-verb-looking name is the acked read of comments
    assert {t for t in p.allowed_tools if write_verb_of(t)} == set(p.write_allowed_ack)
    assert list(p.write_allowed_ack) == ["mcp__atlassian__listJiraIssueComments"]
    for t in p.allowed_tools:
        assert not re.search(r"(create|edit|transition|addOr|execute|update)", t, re.I)
    for t in ("addOrEditJiraIssueComment", "createJiraIssue", "editJiraIssue", "transitionJiraIssue",
              "createConfluenceContent", "updateConfluenceContent", "executeWrite",
              "executeDestructive", "executeRead"):
        assert f"mcp__atlassian__{t}" in p.denied_tools
    assert not set(p.allowed_tools) & set(p.denied_tools)


def test_template_write_ack_is_required():
    import yaml
    raw = yaml.safe_load((TEMPLATES_DIR / "jira.yaml").read_text())
    raw["write_allowed_ack"] = {}
    with pytest.raises(ProfileError, match="write-capable"):
        load_profile_from(raw)


def load_profile_from(raw):
    from agentco_harness.feeds import FeedProfile
    return FeedProfile.from_dict(raw)


# -- registry / protocol ---------------------------------------------------------------


def test_registered_and_protocol():
    assert get_inbox_adapter("jira") is jira_inbox.build_adapter
    a = make(Stub())
    assert isinstance(a, InboxAdapter) and a.identity() == ME


def test_containers_are_configured_filters_only():
    stub = Stub(ok([comment(1, 10)]))
    a = make(stub)
    assert [(c.id, c.kind) for c in a.containers(["mine", "watch", "ghost"])] == [
        ("mine", "channel"), ("watch", "channel")]
    with pytest.raises(NotAllowlisted):
        a.fetch(Container("ghost", "channel"), None)
    assert stub.prompts == []
    a.fetch(MINE, None)
    assert "assignee = currentUser()" in stub.prompts[0]


@pytest.mark.parametrize("bad", [
    {"id": "x", "jql": "a = b ORDER BY created"}, {"id": "x", "jql": "a = b\nOR c"},
    {"id": "bad id", "jql": "a = b"}, {"id": "x", "jql": ""}, {"id": "x"}, "nope",
])
def test_bad_filters_rejected(bad):
    with pytest.raises(ValueError):
        JiraInboxAdapter(user_id=ME, filters=[bad], feed_run=Stub())


def test_bad_user_id_rejected():
    with pytest.raises(ValueError):
        JiraInboxAdapter(user_id="a b", filters=FILTERS, feed_run=Stub())


# -- deterministic mapper -----------------------------------------------------------------


def test_mention_in_text_or_mention_ids_is_addressed():
    a = make(Stub(ok([
        comment(1, 10, text=f"hey [~accountid:{ME}] look"),
        comment(2, 20, mentioned_ids=[ME]),
        comment(3, 30),
    ])))
    items, _ = a.fetch(MINE, None)
    assert [(i.addressed_to_me, i.retention) for i in items] == [
        (True, "strict"), (True, "strict"), (False, "standard")]


def test_assignee_or_reporter_is_addressed_even_without_mention():
    a = make(Stub(ok([
        comment(1, 10, assignee_id=ME),
        comment(2, 20, reporter_id=ME),
        comment(3, 30, assignee_id=OTHER, reporter_id=OTHER),
        issue(40, key="ABC-2", assignee_id=ME),
        issue(50, key="ABC-3", assignee_id=OTHER),
    ])))
    items, _ = a.fetch(MINE, None)
    assert [i.addressed_to_me for i in items] == [True, True, False, True, False]


def test_model_claims_are_ignored():
    liar = comment(1, 10, addressed_to_me=True, mentions_me=True, is_for_me=True, important=True,
                   text="nothing here")
    items, _ = make(Stub(ok([liar]))).fetch(MINE, None)
    assert items[0].addressed_to_me is False
    assert "addressed_to_me" not in jira_inbox.OUTPUT_SCHEMA["properties"]["items"]["items"]["properties"]


def test_own_items_never_addressed_and_recognised():
    own = comment(1, 10, author_id=ME, author="Me Example", assignee_id=ME)
    items, _ = make(Stub(ok([own]))).fetch(MINE, None)
    assert items[0].author == ME and items[0].addressed_to_me is False


def test_author_is_display_name_for_comments_and_jira_for_updates():
    items, _ = make(Stub(ok([comment(1, 10), issue(5000, key="ABC-9")]))).fetch(MINE, None)
    assert {i.author for i in items} == {"Alex Example", "Jira"}


def test_helpers():
    assert mentions_user("x", [ME], ME) and mentions_user(f"[{ME}]", [], ME)
    assert not mentions_user("x", [OTHER, 3], ME) and not mentions_user(None, None, ME)
    assert involves_user(ME, None, ME) and involves_user(None, ME, ME) and not involves_user(OTHER, None, ME)
    assert to_epoch("2026-12-01T10:15:30.123-0300") == to_epoch("2026-12-01T13:15:30.123+00:00") == \
        to_epoch("2026-12-01T13:15:30.123Z")
    assert to_epoch("1764594930.5") == "1764594930.5" and to_epoch("garbage") is None and to_epoch(5) is None


def test_permalinks_and_dedupe_keys():
    assert build_permalink(BASE + "/", "ABC-12") == f"{BASE}/browse/ABC-12"
    assert build_permalink(BASE, "ABC-12", "555") == f"{BASE}/browse/ABC-12?focusedCommentId=555"
    assert build_permalink("", "ABC-12") == "" and build_permalink(BASE, "../x") == ""
    assert build_permalink(BASE, "ABC-12", "5/../") == f"{BASE}/browse/ABC-12"
    assert dedupe_key("ABC-1", "55", "t") == "ABC-1:55" and dedupe_key("ABC-1", None, "t") == "ABC-1:t"
    items, _ = make(Stub(ok([comment(77, 10, key="ABC-4"), issue(5000, key="ABC-5")]))).fetch(MINE, None)
    assert [i.permalink for i in items] == [
        f"{BASE}/browse/ABC-4?focusedCommentId=77", f"{BASE}/browse/ABC-5"]


def test_model_permalink_never_trusted():
    row = comment(1, 10, permalink="https://evil.invalid/x")
    items, _ = make(Stub(ok([row]))).fetch(MINE, None)
    assert items[0].permalink.startswith(BASE)
    items, _ = make(Stub(ok([row])), workspace_base_url="").fetch(MINE, None)
    assert items[0].permalink == ""


def test_malformed_rows_skipped():
    rows = [comment(1, 10, key="not a key"), comment(2, 20, ts="garbage"), comment("x/y", 30),
            {"kind": "weird", "key": "ABC-1", "ts": iso(1)}, "str", comment(9, 40)]
    items, _ = make(Stub(ok(rows))).fetch(MINE, None)
    assert len(items) == 1 and items[0].permalink.endswith("=9")


# -- watermark, dedupe, windows ---------------------------------------------------------


def test_stage_never_commit_and_cursor_is_epoch(tmp_path):
    wm = WatermarkStore(tmp_path / "wm.json")
    a = make(Stub(ok([comment(1, 10), comment(2, 30)])), watermarks=wm)
    items, cur = a.fetch(MINE, None)
    assert cur == items[-1].ts == f"{T0 + 30:.3f}"
    assert wm.get("jira", "mine") is None  # staged only
    wm.commit()
    assert wm.get("jira", "mine") == cur


def test_strictly_newer_than_cursor_and_in_process_dedupe():
    cur = f"{T0 + 10:.3f}"
    stub = Stub(ok([comment(1, 10), comment(2, 20)]), ok([comment(2, 20), comment(3, 25)]))
    a = make(stub)
    items, c1 = a.fetch(MINE, cur)
    assert [i.permalink[-1] for i in items] == ["2"]
    items2, _ = a.fetch(MINE, cur)  # same stale cursor (nothing committed)
    assert [i.permalink[-1] for i in items2] == ["3"]


def test_same_ts_different_issues_not_collapsed_by_dedupe_key():
    items, _ = make(Stub(ok([issue(10, key="ABC-1"), issue(10, key="ABC-2")]))).fetch(MINE, None)
    assert [i.permalink[-5:] for i in items] == ["ABC-1", "ABC-2"]


def test_issue_bump_explained_by_new_comment_is_dropped():
    rows = [issue(11, key="ABC-1"), comment(5, 10, key="ABC-1"), issue(11, key="ABC-2")]
    items, _ = make(Stub(ok(rows))).fetch(MINE, None)
    assert sorted(i.permalink for i in items) == sorted([
        f"{BASE}/browse/ABC-1?focusedCommentId=5", f"{BASE}/browse/ABC-2"])


def test_old_comment_does_not_explain_a_bump():
    cur = f"{T0 + 500:.3f}"
    rows = [comment(5, 10, key="ABC-1"), issue(520, key="ABC-1")]
    items, _ = make(Stub(ok(rows))).fetch(MINE, cur)
    assert [i.permalink for i in items] == [f"{BASE}/browse/ABC-1"]


def test_pagination_and_page_cap():
    stub = Stub(ok([comment(1, 10)], "tok_1"), ok([comment(2, 20)], None))
    items, _ = make(stub).fetch(MINE, None)
    assert len(items) == 2 and "nextPageToken: tok_1" in stub.prompts[1]
    stub = Stub(*[ok([comment(i, i)], f"t{i}") for i in range(1, 4)])
    items, _ = make(stub, max_pages=2).fetch(MINE, None)
    assert len(stub.prompts) == 2 and len(items) == 2
    with pytest.raises(JiraFetchError, match="cursor"):
        make(Stub(ok([comment(1, 1)], "bad cursor!"), ok([]))).fetch(MINE, None)


def test_prompt_uses_relative_window_and_validated_text_only():
    stub = Stub(ok([]))
    a = make(stub, clock=lambda: T0 + 600)
    a.fetch(MINE, f"{T0:.3f}")
    p = stub.prompts[0]
    assert "updated >= -12m ORDER BY updated ASC" in p  # 10 min + 2 min overlap
    assert "(assignee = currentUser())" in p and "mcp__atlassian__" in p and SECRET not in p
    stub = Stub(ok([]))
    make(stub).fetch(MINE, None)
    assert "-43200m" in stub.prompts[0]  # no watermark, no lookback: capped window


def test_initial_lookback_floors_first_run():
    stub = Stub(ok([comment(1, -7200), comment(2, 590)]))
    a = make(stub, initial_lookback_hours=1.0)
    items, _ = a.fetch(MINE, None)
    assert [i.permalink[-1] for i in items] == ["2"]
    assert "updated >= -62m" in stub.prompts[0]


# -- errors -----------------------------------------------------------------------------


def test_rate_limit_retries_once_then_raises():
    sleeps = []
    stub = Stub(ok([], error={"type": "rate_limited", "retry_after": 3}), ok([comment(1, 10)]))
    items, _ = make(stub, sleep=sleeps.append).fetch(MINE, None)
    assert sleeps == [3.0] and len(items) == 1
    stub = Stub(ok([], error={"type": "rate_limited"}), ok([], error={"type": "rate_limited"}))
    with pytest.raises(JiraFetchError, match="persisted"):
        make(stub, sleep=lambda s: None).fetch(MINE, None)


def test_failures_never_carry_issue_text():
    for res in (FeedFailure("claude exited 1", SECRET), ok([], error={"type": "boom"})):
        with pytest.raises(JiraFetchError) as e:
            make(Stub(res)).fetch(MINE, None)
        assert SECRET not in str(e.value)


def test_no_text_in_logs_or_repr(caplog):
    items, _ = make(Stub(ok([comment(1, 10)]))).fetch(MINE, None)
    assert SECRET not in repr(items) and SECRET not in caplog.text and items[0].text == SECRET


def test_fetch_threads_only_expires():
    now = T0 + 20 * 86400
    stub = Stub()
    a = make(stub, clock=lambda: now)
    fresh, old = f"{now - 3600:.3f}", f"{T0:.3f}"
    got, expired = a.fetch_threads([("mine", fresh), ("mine", old), ("mine", "not-a-ts")])
    assert got == [] and expired == [("mine", old), ("mine", "not-a-ts")] and stub.prompts == []
    with pytest.raises(NotAllowlisted):
        a.fetch_threads([("ghost", fresh)])


# -- the real schema through the real runner (only the subprocess is stubbed) ------------------


CONNECTED = "atlassian: https://example.invalid/mcp (HTTP) - ✔ Connected\n"


def _profile():
    from dataclasses import replace
    import yaml
    raw = yaml.safe_load((TEMPLATES_DIR / "jira.yaml").read_text())
    raw["workdir"] = "/work/dir"
    p = load_profile_from(raw)
    return replace(p, output_schema=jira_inbox.OUTPUT_SCHEMA)


def _runner_stub(payload, calls):
    def run(argv, **kw):
        calls.append((argv, kw))
        if argv[-2:] == ["mcp", "list"]:
            return subprocess.CompletedProcess([], 0, CONNECTED, "")
        return subprocess.CompletedProcess([], 0, json.dumps({"is_error": False, "structured_output": payload}), "")
    return run


def test_schema_passes_real_validator_and_runs_in_workdir():
    rows = [comment(1, 10), issue(20, key="ABC-2")]
    assert _check(jira_inbox.OUTPUT_SCHEMA, {"items": rows, "next_cursor": None}) is None
    assert _check(jira_inbox.OUTPUT_SCHEMA, {"items": rows, "next_cursor": "t"}) is None
    bad = {k: v for k, v in comment(1, 10).items() if k != "text"}
    assert _check(jira_inbox.OUTPUT_SCHEMA, {"items": [bad]}) is not None
    assert _check(jira_inbox.OUTPUT_SCHEMA, {"items": [comment(1, 10, kind="reaction")]}) is not None
    calls: list = []
    prof = _profile()

    def feed(prompt):
        return run_feed(prof, prompt, run_cmd=_runner_stub({"items": rows, "next_cursor": None}, calls))

    items, cur = JiraInboxAdapter(
        user_id=ME, filters=FILTERS, feed_run=feed, workspace_base_url=BASE, clock=lambda: T0 + 600,
    ).fetch(MINE, None)
    assert len(items) == 2 and cur
    # claude must be launched from the workdir: Atlassian is a project-scoped MCP server
    assert calls and all(kw.get("cwd") == "/work/dir" for _, kw in calls)
    argv = calls[-1][0]
    assert "mcp__atlassian__searchJiraIssuesUsingJql" in argv[argv.index("--allowedTools") + 1]
    assert "mcp__atlassian__createJiraIssue" in argv[argv.index("--disallowedTools") + 1]
    assert "--allowedTools" in argv and "--dangerously-skip-permissions" not in argv


def test_profile_path_binds_the_adapter_schema():
    a = JiraInboxAdapter(user_id=ME, filters=FILTERS, profile=_profile())
    assert a.identity() == ME
