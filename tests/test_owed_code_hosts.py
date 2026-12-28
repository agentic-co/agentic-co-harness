"""Code-host inbox items (GitHub, Azure DevOps) end to end: triage run -> ledger -> owed item.

The feed, the labeller and the model are fakes; every name is made up.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from agentco_harness import owed
from agentco_harness.feeds import FeedProfile, FeedResult
from agentco_harness.inbox.handler import load_inbox_config, run_inbox_triage
from agentco_harness.inbox.ledger import OpenLoopLedger
from agentco_harness.owed_sources import ContextUnavailable, ItemRef, get_owed_source
from tests.test_owed import Node, _backend, _ok, fake  # noqa: F401  (fixtures)

ME, BOT, REPO = "octocat", "review-bot[bot]", "acme/widgets"
PR = f"https://github.com/{REPO}/pull/7"
NOW = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc)
TITLE = "Add retry to the widget export"
PLUGIN = "mcp__plugin_github_github__"


def row(minute=0, **kw):
    base = {"kind": "item", "repo": REPO, "number": 7, "is_pr": True, "title": TITLE, "author": "hubot",
            "updated": f"2026-12-01T13:{minute:02d}:00Z", "html_url": PR, "assignees": [],
            "requested_reviewers": [], "checks_state": None}
    base.update(kw)
    return base


def comment(cid, minute, author=BOT, second=0, ctype="review_comment", **kw):
    anchor = {"review_comment": "discussion_r", "review": "pullrequestreview-", "issue": "issuecomment-"}[ctype]
    base = {"kind": "comment", "repo": REPO, "number": 7, "is_pr": True, "comment_id": str(cid),
            "comment_type": ctype, "author": author, "ts": f"2026-12-01T13:{minute:02d}:{second:02d}Z",
            "text": f"please change line {cid}", "html_url": f"{PR}#{anchor}{cid}"}
    base.update(kw)
    return base


def profile(prefix=PLUGIN, leaves=("search_issues", "search_pull_requests", "issue_read", "pull_request_read")):
    return FeedProfile.from_dict({
        "name": "github-example", "kind": "github", "workdir": "/tmp", "mcp_server": "plugin:github:github",
        "data_class": "CONFIDENTIAL", "allowed_tools": [prefix + leaf for leaf in leaves],
        "denied_tools": [prefix + "create_issue"], "refresh_hint": "x", "output_schema": {"type": "object"},
        "write_allowed_ack": {prefix + leaf: "read-only" for leaf in leaves if "Comment" in leaf}})


class Inbox:
    """One node whose inbox is a GitHub one, run through the real triage handler."""

    def __init__(self, tmp_path, monkeypatch, filters=("reviews",)):
        self.node = Node(tmp_path)
        rows = ", ".join(f"{{id: {f}, query: 'is:pr is:open {f}:@me'}}" for f in filters)
        self.node.inbox.write_text(
            f"source: github\nuser_id: {ME}\nfilters: [{rows}]\nfeed_profile: {tmp_path}/p.yaml\n"
            f"output_dir: {tmp_path}/out\nstate_dir: {self.node.state}\nworking_hours: {{always: true}}\n")
        monkeypatch.setattr("agentco_harness.inbox.handler.load_profile", lambda p: profile())
        self.label, self.hour, self.prompts = "fyi", 0, []
        self.tmp = tmp_path

    def triage(self, *per_filter):
        pages = list(per_filter)

        def feed(prompt):
            self.prompts.append(prompt)
            return FeedResult({"items": pages.pop(0), "next_cursor": None})

        def labeller(payload):
            return [{"key": p["key"], "label": self.label, "reason": "wants a change"} for p in payload]

        self.hour += 1
        out = run_inbox_triage(
            "bead", load_inbox_config(self.node.inbox), tasks_path=self.tmp / "tasks.jsonl",
            now=NOW.replace(hour=13 + self.hour), feed_run=feed, labeller=labeller,
            preflight_fn=lambda p: None, triage_kwargs={"supervised": True})
        assert out.status == "ok", out.payload()
        return out

    def owed(self):
        _ok(self.node.run("owed", "run"))
        return self.node.items()


@pytest.mark.parametrize("facts,why,who", [
    ({"requested_reviewers": [ME]}, "your review was requested", "hubot"),
    ({"assignees": [ME]}, "it is assigned to you", "hubot"),
    ({"author": ME, "checks_state": "failure"}, "checks are failing", "checks"),
])
def test_an_item_addressed_to_you_is_owed_whatever_the_labeller_says(tmp_path, monkeypatch, facts, why, who):
    box = Inbox(tmp_path, monkeypatch)
    box.triage([row(**facts)])
    (item,) = box.owed()
    assert item.title == f"{REPO}#7: {TITLE}" and item.assigned_to == "human:dana"
    for part in (f"PR: {PR}", f"Repository: {REPO}  PR #7: {TITLE}", f"Why: {why}", f"From: {who}",
                 "Asked: wants a change"):
        assert part in item.description, item.description
    assert not OpenLoopLedger(box.node.state).open_items()[0].urgent   # owed, not paged


@pytest.mark.parametrize("text,why", [(f"@{ME} can you look", "you were mentioned"),
                                      ("rename this", "review comment on your pull request")])
def test_a_mention_and_a_review_comment_are_owed(tmp_path, monkeypatch, text, why):
    box = Inbox(tmp_path, monkeypatch)
    box.triage([row(author=ME), comment(1, 5, text=text)])
    (item,) = box.owed()
    assert f"Why: {why}" in item.description and f"From: {BOT}" in item.description


def test_an_item_not_addressed_to_you_is_not_owed(tmp_path, monkeypatch):
    box = Inbox(tmp_path, monkeypatch)
    box.triage([row(), comment(1, 5)])
    assert box.owed() == []


def test_ado_items_have_the_same_shape():
    c = {"source": "ado", "loops": [{
        "who": "Sam", "summary": "asks for a test", "first_seen": "2026-12-01T13:00:00", "item_ts": "1",
        "permalink": "https://dev.azure.com/acme/Widgets/_git/api/pullrequest/12?discussionId=3",
        "code": {"repo": "Widgets/api", "number": 12, "kind": "pr", "reason": "review_comment",
                 "who": "Sam", "title": "Add export"}}], "assigned": None}
    title, body, _ = owed._describe(c)
    assert title == "Widgets/api!12: Add export"
    assert body.startswith("PR: https://dev.azure.com/acme/Widgets/_git/api/pullrequest/12\n")
    assert get_owed_source("ado").thread_id(ItemRef("ado", permalink=c["loops"][0]["permalink"])) \
        == "https://dev.azure.com/acme/Widgets/_git/api/pullrequest/12"


class Settings:
    user_id = ME
    feed_profile = "p.yaml"
    workspace_base_url = "https://dev.azure.com/acme"
    adapter_options: dict = {}


def _fetch(source, link, monkeypatch, prof):
    monkeypatch.setattr("agentco_harness.owed_sources.load_profile", lambda p: prof)
    seen = []

    def open_feed(schema):
        def run(prompt):
            seen.append(prompt)
            return FeedResult({"title": TITLE, "requester": "hubot", "description": "why",
                               "comments": [{"author": ME, "ts": "2", "text": "done"}]})
        return run

    return get_owed_source(source).fetch_context(ItemRef(source, permalink=link), Settings(), open_feed), seen


def test_the_github_fetcher_uses_the_profiles_tool_prefix(monkeypatch):
    ctx, seen = _fetch("github", PR + "#discussion_r1", monkeypatch, profile())
    assert PLUGIN + "pull_request_read" in seen[0] and "mcp__github__" not in seen[0]
    assert [m["mine"] for m in ctx.messages] == [False, True] and ctx.requester == "hubot"


def test_the_ado_fetcher_uses_the_profiles_tool_prefix(monkeypatch):
    prof = profile("mcp__plugin_ado_ado__", ("repo_pull_request_thread", "wit_work_item"))
    _ctx, seen = _fetch("ado", "https://dev.azure.com/acme/Widgets/_git/api/pullrequest/12?discussionId=3",
                        monkeypatch, prof)
    assert "mcp__plugin_ado_ado__repo_pull_request_thread" in seen[0]


@pytest.mark.parametrize("source,link", [("github", "https://github.com/acme"), ("ado", "https://evil.example/x")])
def test_a_link_that_is_not_an_item_is_never_read(monkeypatch, source, link):
    with pytest.raises(ContextUnavailable):
        _fetch(source, link, monkeypatch, profile())


def test_reviews_of_one_pull_request_are_one_item_that_a_later_run_updates(tmp_path, monkeypatch):
    box = Inbox(tmp_path, monkeypatch)
    box.triage([row(author=ME), comment(1, 1, ctype="review")])
    (item,) = box.owed()
    threads = [{"resolved": True, "urls": [PR + "#discussion_r2"]},
               {"resolved": False, "urls": [PR + "#discussion_r3"]}]
    box.triage([row(30, author=ME, review_threads=threads), comment(2, 20), comment(3, 21),
                comment(4, 25, ctype="review")])
    (again,) = box.owed()
    body = again.description
    assert again.id == item.id and again.title == item.title
    assert "Review threads: 1 open, 1 resolved" in body
    assert "#discussion_r3" in body and "#discussion_r2" not in body           # resolved
    assert "#pullrequestreview-4" in body and "#pullrequestreview-1" not in body  # latest review wins


def test_two_comments_in_one_second_are_two(tmp_path, monkeypatch):
    box = Inbox(tmp_path, monkeypatch)
    box.triage([row(author=ME), comment(1, 5), comment(2, 5)])
    assert len(OpenLoopLedger(box.node.state).open_items()) == 2
    (item,) = box.owed()
    assert "#discussion_r1" in item.description and "#discussion_r2" in item.description


@pytest.mark.parametrize("rows", [[row(requested_reviewers=[ME])], [row(author=ME), comment(1, 5)]])
def test_a_pull_request_matching_two_filters_appears_once(tmp_path, monkeypatch, rows):
    box = Inbox(tmp_path, monkeypatch, filters=("reviews", "mentions"))
    out = box.triage(rows, rows)
    assert out.counts["items"] == 1 and len(OpenLoopLedger(box.node.state).open_items()) == 1
    assert len(box.owed()) == 1


def test_ado_thread_status_is_counted():
    from agentco_harness.ext.ado_inbox import AdoInboxAdapter

    a = AdoInboxAdapter(user_id="octo@example.com", workspace_base_url="https://dev.azure.com/acme",
                        filters=[{"id": "mine", "query": "created"}], feed_run=lambda p: None)
    got = a._threads({"project": "Widgets", "repo": "api", "pr_id": 12, "threads": [
        {"thread_id": 1, "status": "active"}, {"thread_id": 2, "status": 2}, {"thread_id": 3, "status": None}]})
    assert (got["open"], got["resolved"]) == (1, 1) and got["closed"][0].endswith("discussionId=2")


JIRA_LEAVES = ("searchJiraIssuesUsingJql", "listJiraIssueComments", "getAccessibleAtlassianResources",
               "getJiraIssue")
JIRA_PLUGIN = "mcp__plugin_atlassian_atlassian__"


@pytest.mark.parametrize("prefix", [None, JIRA_PLUGIN])
def test_the_jira_adapter_uses_the_profiles_tool_prefix(prefix):
    from agentco_harness.ext.jira_inbox import JiraInboxAdapter
    from agentco_harness.inbox import Container

    seen = []

    def feed(prompt):
        seen.append(prompt)
        return FeedResult({"items": [], "next_cursor": None, "issues": []})

    a = JiraInboxAdapter(user_id="u1", filters=[{"id": "mine", "jql": "assignee = currentUser()"}],
                         feed_run=feed, assigned_run=feed, assigned_jql="assignee = currentUser()",
                         allowed_tools=[prefix + leaf for leaf in JIRA_LEAVES] if prefix else None)
    a.fetch(Container("mine", "channel"), None)
    a.fetch_assigned()
    want = prefix or "mcp__atlassian__"
    for prompt in seen:
        assert want + "searchJiraIssuesUsingJql" in prompt
        assert prefix is None or "mcp__atlassian__" not in prompt


def test_a_jira_profile_without_the_tools_is_refused():
    from agentco_harness.ext.jira_inbox import JiraInboxAdapter
    from agentco_harness.feeds.toolnames import ToolPrefixError

    with pytest.raises(ToolPrefixError):
        JiraInboxAdapter(user_id="u1", feed_run=lambda p: None, allowed_tools=["mcp__x__other"])


def test_the_jira_fetcher_uses_the_profiles_tool_prefix(monkeypatch):
    prof = profile(JIRA_PLUGIN, JIRA_LEAVES)
    _ctx, seen = _fetch("jira", "https://acme.example/browse/PROJ-1", monkeypatch, prof)
    assert JIRA_PLUGIN + "getJiraIssue" in seen[0] and "mcp__atlassian__" not in seen[0]


@pytest.mark.parametrize("facts,failing", [
    ({"check_runs": [{"status": "completed", "conclusion": "success"},
                     {"status": "completed", "conclusion": "failure"}], "checks_state": "pending"}, True),
    ({"check_runs": [{"status": "completed", "conclusion": "timed_out"}]}, True),
    ({"checks_state": "failure"}, True),                      # legacy status only
    ({"checks_state": "error", "check_runs": []}, True),
    ({"check_runs": [{"status": "completed", "conclusion": "cancelled"},
                     {"status": "in_progress", "conclusion": None}], "checks_state": "pending"}, False),
])
def test_failing_checks_come_from_check_runs_or_the_legacy_status(facts, failing):
    from agentco_harness.ext.github_inbox import OUTPUT_SCHEMA, GithubInboxAdapter
    from agentco_harness.feeds.runner import _check
    from agentco_harness.inbox import Container

    prompts = []
    data = {"items": [row(author=ME, **facts)], "next_cursor": None}
    assert _check(OUTPUT_SCHEMA, data) is None

    def feed(prompt):
        prompts.append(prompt)
        return FeedResult(data)

    a = GithubInboxAdapter(user_id=ME, filters=[{"id": "mine", "query": "is:pr author:@me"}], feed_run=feed,
                           clock=lambda: NOW.timestamp())
    (got,), _ = a.fetch(Container("mine", "channel"), None)
    assert got.addressed_to_me is failing
    assert "get_check_runs" in prompts[0] and "get_status" in prompts[0]
