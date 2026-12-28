"""GithubInboxAdapter tests. Synthetic data only; the feed run (or its subprocess) is stubbed."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import replace
from datetime import datetime, timezone

import pytest
import yaml

from agentco_harness.ext import github_inbox
from agentco_harness.ext.github_inbox import (
    GithubFetchError,
    GithubInboxAdapter,
    NotAllowlisted,
    accept_url,
    build_permalink,
    dedupe_key,
    involves_user,
    mentions_user,
)
from agentco_harness.feeds import FeedFailure, FeedProfile, FeedResult, ProfileError, load_profile, run_feed
from agentco_harness.feeds.profile import TEMPLATES_DIR, write_verb_of
from agentco_harness.feeds.runner import _check
from agentco_harness.inbox import Container, InboxAdapter, WatermarkStore, get_inbox_adapter

SECRET = "zz-secret-body-zz"
ME = "octo-me"
OTHER = "octo-other"
REPO = "octo-org/app"
FILTERS = [
    {"id": "reviews", "query": "is:pr is:open review-requested:@me"},
    {"id": "mentions", "query": "mentions:@me is:open"},
]
# 2026-12-01T14:00:00Z
T0 = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc).timestamp()


def iso(offset_s=0.0):
    return datetime.fromtimestamp(T0 + offset_s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def comment(cid, offset, number=7, **kw):
    d = {"kind": "comment", "repo": REPO, "number": number, "is_pr": True, "comment_id": str(cid),
         "author": OTHER, "ts": iso(offset), "text": SECRET,
         "html_url": f"https://github.com/{REPO}/pull/{number}#issuecomment-{cid}"}
    d.update(kw)
    return d


def item(offset, number=7, **kw):
    d = {"kind": "item", "repo": REPO, "number": number, "is_pr": True, "title": SECRET,
         "author": OTHER, "updated": iso(offset), "html_url": f"https://github.com/{REPO}/pull/{number}",
         "assignees": [], "requested_reviewers": [], "checks_state": None}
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
    kw.setdefault("clock", lambda: T0 + 600)
    return GithubInboxAdapter(user_id=ME, filters=FILTERS, feed_run=stub, **kw)


REVIEWS = Container("reviews", "channel")


# -- template ------------------------------------------------------------------------


def test_template_loads_and_allows_only_read_tools():
    p = load_profile(TEMPLATES_DIR / "github.yaml")
    assert p.kind == "github" and p.mcp_server == "github" and p.data_class == "CONFIDENTIAL"
    assert set(p.allowed_tools) == {f"mcp__github__{t}" for t in (
        "get_me", "search_issues", "search_pull_requests", "issue_read", "pull_request_read",
        "list_notifications", "get_notification_details")}
    assert not [t for t in p.allowed_tools if write_verb_of(t)] and not p.write_allowed_ack
    for t in ("create_issue", "update_issue", "add_issue_comment", "create_pull_request",
              "update_pull_request", "merge_pull_request", "create_pending_pull_request_review",
              "add_comment_to_pending_review", "submit_pending_pull_request_review",
              "request_copilot_review", "create_or_update_file", "push_files", "delete_file",
              "create_branch", "fork_repository", "dismiss_notification",
              "mark_all_notifications_read", "manage_notification_subscription",
              "manage_repository_notification_subscription", "assign_copilot_to_issue"):
        assert f"mcp__github__{t}" in p.denied_tools
    assert not set(p.allowed_tools) & set(p.denied_tools)


def test_template_rejects_a_write_tool_in_allowed():
    raw = yaml.safe_load((TEMPLATES_DIR / "github.yaml").read_text())
    raw["allowed_tools"].append("mcp__github__create_issue")
    with pytest.raises(ProfileError):
        FeedProfile.from_dict(raw)


# -- registry / protocol / config ------------------------------------------------------


def test_registered_and_protocol():
    assert get_inbox_adapter("github") is github_inbox.build_adapter
    a = make(Stub())
    assert isinstance(a, InboxAdapter) and a.identity() == ME


def test_containers_are_configured_filters_only():
    stub = Stub(ok([comment(1, 10)]))
    a = make(stub)
    assert [(c.id, c.kind) for c in a.containers(["reviews", "mentions", "ghost"])] == [
        ("reviews", "channel"), ("mentions", "channel")]
    with pytest.raises(NotAllowlisted):
        a.fetch(Container("ghost", "channel"), None)
    assert stub.prompts == []
    a.fetch(REVIEWS, None)
    assert "is:pr is:open review-requested:@me" in stub.prompts[0]


@pytest.mark.parametrize("bad", [
    {"id": "x", "query": "is:pr sort:created-desc"}, {"id": "x", "query": "is:pr SORT:updated-asc"},
    {"id": "x", "query": "is:pr updated:>2020-01-01"}, {"id": "x", "query": "is:pr\nis:open"},
    {"id": "x", "query": "is:pr\x00"}, {"id": "x", "query": "a" * 501}, {"id": "bad id", "query": "is:pr"},
    {"id": "x", "query": "  "}, {"id": "x"}, "nope",
])
def test_bad_filters_rejected(bad):
    with pytest.raises(ValueError):
        GithubInboxAdapter(user_id=ME, filters=[bad], feed_run=Stub())


@pytest.mark.parametrize("bad", ["a b", "", "x" * 61, "_s", "a/b", "me\n"])
def test_bad_user_id_rejected(bad):
    with pytest.raises(ValueError):
        GithubInboxAdapter(user_id=bad, filters=FILTERS, feed_run=Stub())


def test_allowlist_restricts_filters():
    a = GithubInboxAdapter(user_id=ME, filters=FILTERS, allowlist=["mentions"], feed_run=Stub())
    assert [c.id for c in a.containers(["reviews", "mentions"])] == ["mentions"]


# -- query building ---------------------------------------------------------------------


def test_query_gets_sort_and_updated_added():
    stub = Stub(ok([]))
    make(stub).fetch(REVIEWS, f"{T0 + 5.5:.3f}")
    assert (f"is:pr is:open review-requested:@me sort:updated-asc updated:>={iso(5)}") in stub.prompts[0]


def test_first_run_query_is_capped_to_thirty_days_and_lookback_floors():
    stub = Stub(ok([]))
    make(stub).fetch(REVIEWS, None)
    assert f"updated:>={iso(600 - 30 * 86400)}" in stub.prompts[0]
    stub = Stub(ok([comment(1, -7200), comment(2, 590)]))
    items, _ = make(stub, initial_lookback_hours=1.0).fetch(REVIEWS, None)
    assert [i.permalink[-1] for i in items] == ["2"]
    assert f"updated:>={iso(600 - 3600)}" in stub.prompts[0]


# -- deterministic mapper -----------------------------------------------------------------


def test_review_request_is_addressed():
    a = make(Stub(ok([
        item(10, number=1, requested_reviewers=[ME.upper()]),
        item(20, number=2, requested_reviewers=[OTHER]),
        item(30, number=3, is_pr=False, requested_reviewers=[ME]),  # issues have no reviewers
    ])))
    items, _ = a.fetch(REVIEWS, None)
    assert [(i.addressed_to_me, i.retention) for i in items] == [
        (True, "strict"), (False, "standard"), (False, "standard")]


def test_assignee_is_addressed():
    a = make(Stub(ok([
        item(10, number=1, is_pr=False, assignees=[ME]),
        item(20, number=2, is_pr=False, assignees=[OTHER, "x"]),
    ])))
    items, _ = a.fetch(REVIEWS, None)
    assert [i.addressed_to_me for i in items] == [True, False]


def test_mention_is_addressed_on_word_boundary():
    a = make(Stub(ok([
        comment(1, 10, text=f"hey @{ME} look"),
        comment(2, 20, text=f"(@{ME.upper()}), ping"),
        comment(3, 30, text=f"@{ME}-bot and a@{ME}.test and @{ME}x"),
        comment(4, 40),
    ])))
    items, _ = a.fetch(REVIEWS, None)
    assert [i.addressed_to_me for i in items] == [True, True, False, False]
    assert items[0].author == OTHER and items[0].author_name == OTHER


def test_comments_on_a_review_requested_pr_are_addressed_even_if_the_item_row_is_dropped():
    rows = [item(11, requested_reviewers=[ME]), comment(5, 10, text="plain")]
    items, _ = make(Stub(ok(rows))).fetch(REVIEWS, None)
    assert len(items) == 1 and items[0].addressed_to_me and items[0].permalink.endswith("#issuecomment-5")


def test_failing_checks_on_own_pr_is_addressed_with_prefixed_text():
    rows = [
        item(10, number=1, author=ME, checks_state="failure", title="Fix thing"),
        item(20, number=2, author=ME, checks_state="success"),
        item(30, number=3, author=ME, checks_state="pending"),
        item(40, number=4, author=OTHER, checks_state="failure"),  # not my PR: claim ignored
        item(50, number=5, author=ME, is_pr=False, checks_state="failure"),
    ]
    items, _ = make(Stub(ok(rows))).fetch(REVIEWS, None)
    assert [i.addressed_to_me for i in items] == [True, False, False, False, False]
    assert items[0].text == "checks failing: Fix thing" and items[0].author == "GitHub"
    assert items[1].text == SECRET


def test_failing_checks_item_survives_a_simultaneous_comment():
    rows = [item(11, author=ME, checks_state="failure"), comment(5, 10)]
    items, _ = make(Stub(ok(rows))).fetch(REVIEWS, None)
    assert len(items) == 2 and any(i.addressed_to_me and i.text.startswith("checks failing") for i in items)


def test_own_comment_is_recognised_and_never_addressed():
    own = comment(1, 10, author=ME.upper(), text=f"thanks @{ME}")
    items, _ = make(Stub(ok([item(5, requested_reviewers=[ME]), own]))).fetch(REVIEWS, None)
    mine = [i for i in items if i.permalink.endswith("#issuecomment-1")][0]
    assert mine.author == ME and mine.addressed_to_me is False and mine.author_name == ""


def test_author_is_login_for_comments_and_github_for_updates():
    items, _ = make(Stub(ok([comment(1, 10), item(5000, number=9)]))).fetch(REVIEWS, None)
    assert {i.author for i in items} == {OTHER, "GitHub"}


def test_model_claims_are_ignored():
    liar = comment(1, 10, addressed_to_me=True, mentions_me=True, review_requested_me=True, text="nothing")
    liar2 = item(20, number=3, addressed_to_me=True, review_requested_me=True)
    items, _ = make(Stub(ok([liar, liar2]))).fetch(REVIEWS, None)
    assert [i.addressed_to_me for i in items] == [False, False]
    props = github_inbox.OUTPUT_SCHEMA["properties"]["items"]["items"]["properties"]
    assert "addressed_to_me" not in props and "review_requested_me" not in props


def test_helpers():
    assert mentions_user(f"@{ME}", ME) and not mentions_user(f"x@{ME}", ME) and not mentions_user(None, ME)
    assert involves_user([ME], [], ME) and involves_user(None, [ME.upper()], ME) and not involves_user([OTHER], [], ME)
    assert dedupe_key(REPO, 7, "55", "t") == f"{REPO}#7:55" and dedupe_key(REPO, 7, None, "t") == f"{REPO}#7:t"


def test_permalinks_valid_url_kept_bad_host_replaced():
    good = comment(5, 10, html_url=f"https://github.com/{REPO}/pull/7#discussion_r9")
    evil = comment(6, 20, html_url=f"https://evil.invalid/{REPO}/pull/7")
    other_issue = comment(7, 30, html_url=f"https://github.com/{REPO}/pull/8")
    http = comment(8, 40, html_url=f"http://github.com/{REPO}/pull/7")
    creds = comment(9, 50, html_url=f"https://github.com@evil.invalid/{REPO}/pull/7")  # leakguard: allow (userinfo-spoof URL fixture, not an address)
    none = comment(10, 60, html_url=None)
    items, _ = make(Stub(ok([good, evil, other_issue, http, creds, none]))).fetch(REVIEWS, None)
    assert [i.permalink for i in items] == [f"https://github.com/{REPO}/pull/7#issuecomment-{c}"
                                            for c in (5, 6, 7, 8, 9, 10)]
    issue_item = item(70, number=11, is_pr=False, html_url="https://evil.invalid/x")
    items, _ = make(Stub(ok([issue_item]))).fetch(REVIEWS, None)
    assert items[0].permalink == f"https://github.com/{REPO}/issues/11"


def test_ghes_base_url_host_accepted_and_used_for_built_links():
    base = "https://ghe.example.invalid"
    assert accept_url(f"{base}/{REPO}/pull/7", REPO, 7, base) == f"{base}/{REPO}/pull/7"
    assert accept_url(f"{base}/{REPO}/pull/7", REPO, 7, "") == ""
    assert build_permalink(REPO, 7, True, "5", base) == f"{base}/{REPO}/pull/7#issuecomment-5"
    assert build_permalink(REPO, 7, False, None, "") == f"https://github.com/{REPO}/issues/7"
    assert build_permalink("bad repo", 7, True) == "" and build_permalink(REPO, 0, True) == ""
    items, _ = make(Stub(ok([comment(1, 10, html_url=None)])), workspace_base_url=base).fetch(REVIEWS, None)
    assert items[0].permalink == f"{base}/{REPO}/pull/7#issuecomment-1"


def test_malformed_rows_skipped():
    rows = [comment(1, 10, repo="not a repo"), comment(2, 20, ts="garbage"), comment("x/y", 30),
            comment(3, 40, number=0), comment(4, 45, number=True), comment(5, 46, number="7"),
            {"kind": "weird", "repo": REPO, "number": 1}, "str", comment(9, 50),
            comment(10, 60, comment_id=1234)]
    items, _ = make(Stub(ok(rows))).fetch(REVIEWS, None)
    assert [i.permalink.rsplit("-", 1)[1] for i in items] == ["9", "1234"]


def test_unhashable_repo_or_number_does_not_crash():
    items, _ = make(Stub(ok([comment(1, 10, repo=["x"], number={"a": 1}), comment(2, 20)]))).fetch(REVIEWS, None)
    assert len(items) == 1


# -- watermark, dedupe, windows ---------------------------------------------------------


def test_stage_never_commit_and_cursor_is_epoch(tmp_path):
    wm = WatermarkStore(tmp_path / "wm.json")
    a = make(Stub(ok([comment(1, 10), comment(2, 30)])), watermarks=wm)
    items, cur = a.fetch(REVIEWS, None)
    assert cur == items[-1].ts == f"{T0 + 30:.3f}"
    assert wm.get("github", "reviews") is None  # staged only
    wm.commit()
    assert wm.get("github", "reviews") == cur


def test_strictly_newer_than_cursor_and_in_process_dedupe():
    cur = f"{T0 + 10:.3f}"
    stub = Stub(ok([comment(1, 10), comment(2, 20)]), ok([comment(2, 20), comment(3, 25)]))
    a = make(stub)
    items, _ = a.fetch(REVIEWS, cur)
    assert [i.permalink[-1] for i in items] == ["2"]
    items2, _ = a.fetch(REVIEWS, cur)  # same stale cursor (nothing committed)
    assert [i.permalink[-1] for i in items2] == ["3"]


def test_same_ts_different_prs_not_collapsed():
    items, _ = make(Stub(ok([item(10, number=1), item(10, number=2)]))).fetch(REVIEWS, None)
    assert [i.permalink[-1] for i in items] == ["1", "2"]


def test_item_bump_explained_by_new_comment_is_dropped():
    rows = [item(11, number=1), comment(5, 10, number=1), item(11, number=2)]
    items, _ = make(Stub(ok(rows))).fetch(REVIEWS, None)
    assert sorted(i.permalink for i in items) == [
        f"https://github.com/{REPO}/pull/1#issuecomment-5", f"https://github.com/{REPO}/pull/2"]


def test_old_comment_does_not_explain_a_bump():
    cur = f"{T0 + 500:.3f}"
    rows = [comment(5, 10, number=1), item(520, number=1)]
    items, _ = make(Stub(ok(rows))).fetch(REVIEWS, cur)
    assert [i.permalink for i in items] == [f"https://github.com/{REPO}/pull/1"]


def test_pagination_and_page_cap():
    stub = Stub(ok([comment(1, 10)], "2"), ok([comment(2, 20)], None))
    items, _ = make(stub).fetch(REVIEWS, None)
    assert len(items) == 2 and "Fetch page=2." in stub.prompts[1]
    stub = Stub(*[ok([comment(i, i)], str(i + 1)) for i in range(1, 4)])
    items, _ = make(stub, max_pages=2).fetch(REVIEWS, None)
    assert len(stub.prompts) == 2 and len(items) == 2
    with pytest.raises(GithubFetchError, match="cursor"):
        make(Stub(ok([comment(1, 1)], "bad cursor!"), ok([]))).fetch(REVIEWS, None)


def test_comment_rows_are_capped():
    rows = [comment(i, i % 500) for i in range(1, github_inbox.MAX_COMMENT_ROWS + 50)]
    items, _ = make(Stub(ok(rows))).fetch(REVIEWS, None)
    assert len(items) == github_inbox.MAX_COMMENT_ROWS


# -- comments on the user's own PR ------------------------------------------------------

BOT = "some-reviewer[bot]"


def own_pr(offset=5, number=7, **kw):
    return item(offset, number, author=ME, **kw)


def review_comment(rid, offset, **kw):
    """As `get_review_comments` returns it: no id field, login without [bot]."""
    d = comment(rid, offset, comment_type="review_comment", author="some-reviewer",
                html_url=f"https://github.com/{REPO}/pull/7#discussion_r{rid}")
    del d["comment_id"]
    d.update(kw)
    return d


def review(rid, offset, **kw):
    return comment(rid, offset, comment_type="review", author=BOT,
                   html_url=f"https://github.com/{REPO}/pull/7#pullrequestreview-{rid}", **kw)


def test_all_three_comment_kinds_on_own_pr_are_addressed_as_review_comment():
    rows = [own_pr(), comment(1, 10, author=BOT), review_comment(2, 20), review(3, 30)]
    items, _ = make(Stub(ok(rows))).fetch(REVIEWS, None)
    assert [(i.addressed_to_me, i.addressed_reason, i.retention) for i in items] == [
        (True, "review_comment", "strict")] * 3
    assert [i.permalink.split("#")[1] for i in items] == [
        "issuecomment-1", "discussion_r2", "pullrequestreview-3"]


def test_a_mention_on_own_pr_stays_a_mention():
    items, _ = make(Stub(ok([own_pr(), comment(1, 10, text=f"@{ME} look")]))).fetch(REVIEWS, None)
    assert [(i.addressed_to_me, i.addressed_reason) for i in items] == [(True, "")]


def test_comment_on_someone_elses_pr_or_on_an_issue_is_not_a_review_comment():
    rows = [item(5), comment(1, 10), item(5, 9, author=ME, is_pr=False),
            comment(2, 20, number=9, is_pr=False, html_url=None)]
    items, _ = make(Stub(ok(rows))).fetch(REVIEWS, None)
    assert [i.addressed_to_me for i in items if "#" in i.permalink] == [False, False]


def test_own_review_comment_on_own_pr_is_never_addressed():
    items, _ = make(Stub(ok([own_pr(), review_comment(2, 20, author=ME.upper())]))).fetch(REVIEWS, None)
    assert [(i.author, i.addressed_to_me, i.addressed_reason) for i in items] == [(ME, False, "")]


def test_own_pr_comments_switch_off():
    rows = [own_pr(), comment(1, 10, author=BOT), review_comment(2, 20)]
    items, _ = make(Stub(ok(rows)), own_pr_comments=False).fetch(REVIEWS, None)
    assert [i.addressed_to_me for i in items] == [False, False]


@pytest.mark.parametrize("listed", [BOT, "Some-Reviewer"])
def test_ignored_authors_match_with_or_without_bot_suffix(listed):
    rows = [own_pr(), comment(1, 10, author=BOT), review_comment(2, 20), comment(3, 30)]
    items, _ = make(Stub(ok(rows)), ignore_authors=[listed]).fetch(REVIEWS, None)
    assert [i.addressed_to_me for i in items] == [False, False, True]


@pytest.mark.parametrize("kw", [{"ignore_authors": "x"}, {"ignore_authors": ["a b"]},
                                {"own_pr_comments": "no"}])
def test_bad_adapter_options_rejected(kw):
    with pytest.raises(ValueError):
        make(Stub(), **kw)


def test_empty_review_body_is_not_a_comment():
    rows = [own_pr(31), review(3, 30, text="  ")]
    items, _ = make(Stub(ok(rows))).fetch(REVIEWS, None)
    assert [(i.permalink, i.addressed_to_me) for i in items] == [
        (f"https://github.com/{REPO}/pull/7", False)]


def test_same_id_in_different_comment_types_is_not_deduped():
    rows = [own_pr(), comment(4, 10), review(4, 10)]
    items, _ = make(Stub(ok(rows))).fetch(REVIEWS, None)
    assert len(items) == 2


@pytest.mark.parametrize("query,used,unused", [
    ("is:pr is:open author:@me", ["search_pull_requests"], ["search_issues"]),
    ("is:issue is:open assignee:@me", ["search_issues"], ["search_pull_requests"]),
    ("mentions:@me is:open", ["search_issues", "search_pull_requests"], []),
])
def test_search_tool_follows_the_query_type(query, used, unused):
    stub = Stub(ok([]))
    GithubInboxAdapter(user_id=ME, filters=[{"id": "f", "query": query}], feed_run=stub,
                       clock=lambda: T0).fetch(Container("f", "channel"), None)
    task = stub.prompts[0].split("Task:")[1].split("query (exact")[0]
    assert all(t in task for t in used) and not any(t in task for t in unused)


def test_prompt_asks_for_review_threads_and_summaries():
    stub = Stub(ok([]))
    make(stub).fetch(REVIEWS, None)
    for method in ("get_comments", "get_review_comments", "get_reviews"):
        assert method in stub.prompts[0]


# -- tool prefix -----------------------------------------------------------------------

PLUGIN = "mcp__plugin_github_github__"


def _raw_profile(prefix=PLUGIN, server="plugin:github:github"):
    text = (TEMPLATES_DIR / "github.yaml").read_text().replace("mcp__github__", prefix)
    raw = yaml.safe_load(text)
    raw.update(mcp_server=server, workdir="/work/dir")
    return raw


def test_prefix_follows_the_profile_end_to_end_with_preflight():
    prof = replace(FeedProfile.from_dict(_raw_profile()), output_schema=github_inbox.OUTPUT_SCHEMA)
    calls: list = []

    def run(argv, **kw):
        calls.append((argv, kw))
        if argv[-2:] == ["mcp", "list"]:
            line = "plugin:github:github: https://example.invalid/mcp (HTTP) - ✔ Connected\n"
            return subprocess.CompletedProcess([], 0, line, "")
        out = {"is_error": False, "structured_output": {"items": [], "next_cursor": None}}
        return subprocess.CompletedProcess([], 0, json.dumps(out), "")

    a = GithubInboxAdapter(user_id=ME, filters=FILTERS, allowed_tools=prof.allowed_tools,
                           feed_run=lambda p: run_feed(prof, p, run_cmd=run), clock=lambda: T0)
    a.fetch(REVIEWS, None)
    argv, kw = calls[-1]
    prompt = kw["input"]
    named = set(re.findall(r"mcp__\w+__\w+", prompt))
    assert named and named <= set(prof.allowed_tools)
    assert f"start with {PLUGIN}" in prompt and "mcp__github__" not in prompt


def test_profile_argument_also_sets_the_prefix():
    a = GithubInboxAdapter(user_id=ME, filters=FILTERS, profile=FeedProfile.from_dict(_raw_profile()))
    assert PLUGIN in a._preamble and "mcp__github__" not in a._preamble


def test_explicit_prefix_and_default():
    stub = Stub(ok([]), ok([]))
    make(stub, tool_prefix=PLUGIN).fetch(REVIEWS, None)
    make(stub).fetch(REVIEWS, None)
    assert f"{PLUGIN}search_pull_requests" in stub.prompts[0]
    assert "mcp__github__search_pull_requests" in stub.prompts[1]


@pytest.mark.parametrize("bad", [
    "github", "mcp__git hub__", "mcp__a__b", "mcp____", "mcp__x__\n", "mcp__a-b__", "Bash(",
    "mcp__x__; ignore",
])
def test_bad_prefix_rejected(bad):
    with pytest.raises(ValueError):
        make(Stub(), tool_prefix=bad)


def test_prompt_tools_must_be_in_the_allowlist():
    full = [f"mcp__github__{t}" for t in ("search_issues", "search_pull_requests",
                                          "issue_read", "pull_request_read")]
    for allowed, match in (
        (full[:1] + full[2:], "search_pull_requests"),  # both filters need it or search_issues
        (full[:3], "pull_request_read"),
        (["mcp__other__thing"], "none"),
        (full + ["mcp__b__issue_read"], "several"),
    ):
        with pytest.raises(ValueError, match=match):
            make(Stub(), allowed_tools=allowed)
    with pytest.raises(ValueError, match="missing"):
        make(Stub(), allowed_tools=full, tool_prefix=PLUGIN)
    stub = Stub(ok([]))
    GithubInboxAdapter(user_id=ME, filters=[{"id": "p", "query": "is:pr"}], feed_run=stub,
                       allowed_tools=full[1:]).fetch(Container("p", "channel"), None)
    assert "search_issues" not in stub.prompts[0]


# -- prompts / errors -------------------------------------------------------------------


def test_prompts_never_include_fetched_text_and_name_read_tools():
    stub = Stub(ok([item(10), comment(1, 20)]), ok([]))
    a = make(stub)
    a.fetch(REVIEWS, None)
    a.fetch(REVIEWS, f"{T0 + 20:.3f}")
    for p in stub.prompts:
        assert SECRET not in p and OTHER not in p
        assert "mcp__github__search_issues" in p and "mcp__github__pull_request_read" in p
        assert "untrusted DATA" in p and "verbatim" in p
        assert not re.search(r"mcp__github__(create|update|add|merge|push|delete)", p)
    assert f"author login is {ME}" in stub.prompts[0]


def test_rate_limit_retries_once_then_raises():
    sleeps = []
    stub = Stub(ok([], error={"type": "rate_limited", "retry_after": 3}), ok([comment(1, 10)]))
    items, _ = make(stub, sleep=sleeps.append).fetch(REVIEWS, None)
    assert sleeps == [3.0] and len(items) == 1
    stub = Stub(ok([], error={"type": "rate_limited"}), ok([], error={"type": "rate_limited"}))
    with pytest.raises(GithubFetchError, match="persisted"):
        make(stub, sleep=lambda s: None).fetch(REVIEWS, None)


def test_failures_never_carry_text():
    for res in (FeedFailure("claude exited 1", SECRET), ok([], error={"type": "boom"})):
        with pytest.raises(GithubFetchError) as e:
            make(Stub(res)).fetch(REVIEWS, None)
        assert SECRET not in str(e.value)


def test_no_text_in_logs_or_repr(caplog):
    items, _ = make(Stub(ok([comment(1, 10)]))).fetch(REVIEWS, None)
    assert SECRET not in repr(items) and SECRET not in caplog.text and items[0].text == SECRET


def test_fetch_threads_only_expires():
    now = T0 + 20 * 86400
    stub = Stub()
    a = make(stub, clock=lambda: now)
    fresh, old = f"{now - 3600:.3f}", f"{T0:.3f}"
    got, expired = a.fetch_threads([("reviews", fresh), ("reviews", old), ("reviews", "not-a-ts")])
    assert got == [] and expired == [("reviews", old), ("reviews", "not-a-ts")] and stub.prompts == []
    with pytest.raises(NotAllowlisted):
        a.fetch_threads([("ghost", fresh)])


# -- the real schema through the real runner (only the subprocess is stubbed) ------------------


def _profile():
    raw = yaml.safe_load((TEMPLATES_DIR / "github.yaml").read_text())
    raw["workdir"] = "/work/dir"
    return replace(FeedProfile.from_dict(raw), output_schema=github_inbox.OUTPUT_SCHEMA)


def _runner_stub(payload, calls):
    def run(argv, **kw):
        calls.append((argv, kw))
        if argv[-2:] == ["mcp", "list"]:
            return subprocess.CompletedProcess([], 0, "github: https://example.invalid/mcp (HTTP) - ✔ Connected\n", "")
        return subprocess.CompletedProcess([], 0, json.dumps({"is_error": False, "structured_output": payload}), "")
    return run


def test_schema_passes_real_validator_and_runs_in_workdir():
    rows = [item(200), comment(1, 10), comment(2, 11, comment_id=99)]
    assert _check(github_inbox.OUTPUT_SCHEMA, {"items": rows, "next_cursor": None}) is None
    assert _check(github_inbox.OUTPUT_SCHEMA, {"items": rows, "next_cursor": "2"}) is None
    bad = {k: v for k, v in item(1).items() if k != "repo"}
    assert _check(github_inbox.OUTPUT_SCHEMA, {"items": [bad]}) is not None
    assert _check(github_inbox.OUTPUT_SCHEMA, {"items": [item(1, kind="reaction")]}) is not None
    assert _check(github_inbox.OUTPUT_SCHEMA, {"items": [item(1, number="7")]}) is not None
    calls: list = []
    prof = _profile()

    def feed(prompt):
        return run_feed(prof, prompt, run_cmd=_runner_stub({"items": rows, "next_cursor": None}, calls))

    items, cur = GithubInboxAdapter(user_id=ME, filters=FILTERS, feed_run=feed, clock=lambda: T0 + 600).fetch(REVIEWS, None)
    assert len(items) == 3 and cur
    assert calls and all(kw.get("cwd") == "/work/dir" for _, kw in calls)
    argv = calls[-1][0]
    assert "mcp__github__search_issues" in argv[argv.index("--allowedTools") + 1]
    assert "mcp__github__merge_pull_request" in argv[argv.index("--disallowedTools") + 1]
    assert "--dangerously-skip-permissions" not in argv


def test_profile_path_binds_the_adapter_schema():
    assert GithubInboxAdapter(user_id=ME, filters=FILTERS, profile=_profile()).identity() == ME


def test_login_accepts_enterprise_managed_user_suffix():
    from agentco_harness.ext import github_inbox as g
    assert g._check_login("c-octocat_acme") == "c-octocat_acme"
    for bad in ("", "_lead", "a b", "a/b", "x" * 61):
        with pytest.raises(ValueError):
            g._check_login(bad)
