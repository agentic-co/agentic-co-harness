"""AdoInboxAdapter tests. Synthetic data only; the feed run (or its subprocess) is stubbed."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import replace
from datetime import datetime, timezone

import pytest
import yaml

from agentco_harness.ext import ado_inbox
from agentco_harness.ext.ado_inbox import AdoFetchError, AdoInboxAdapter, NotAllowlisted
from agentco_harness.feeds import FeedFailure, FeedProfile, FeedResult, ProfileError, load_profile, run_feed
from agentco_harness.feeds.profile import TEMPLATES_DIR, write_verb_of
from agentco_harness.feeds.runner import _check
from agentco_harness.inbox import Container, InboxAdapter, WatermarkStore, get_inbox_adapter

SECRET = "zz-secret-body-zz"
ME = "octo-me@example.com"
OTHER = "octo-other@example.com"
GUID = "11111111-2222-3333-4444-555555555555"  # leakguard: allow (synthetic fixture)
BASE = "https://dev.azure.com/example-org"
PROJECT = "Web Shop"
REPO = "app"
LINK = f"{BASE}/Web%20Shop/_git/app/pullrequest/7"
FILTERS = [
    {"id": "reviews", "query": "reviewer"},
    {"id": "mine", "query": "created"},
    {"id": "work", "query": f"assigned:{PROJECT}"},
]
T0 = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc).timestamp()
REVIEWS = Container("reviews", "channel")
MINE = Container("mine", "channel")
WORK = Container("work", "channel")


def iso(offset_s=0.0):
    # seven fraction digits, as .NET serialises dates
    return datetime.fromtimestamp(T0 + offset_s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


def pr(offset=0, number=7, by=OTHER, vote=0, **kw):
    reviewers = [] if vote is None else [{"unique_name": ME.upper(), "id": GUID, "vote": vote}]
    d = {"kind": "pr", "project": PROJECT, "repo": REPO, "pr_id": number, "title": SECRET,
         "created_by": by, "created": iso(offset), "reviewers": reviewers}
    d.update(kw)
    return d


def comment(cid, offset, number=7, thread=3, **kw):
    d = {"kind": "comment", "project": PROJECT, "repo": REPO, "pr_id": number, "thread_id": thread,
         "comment_id": cid, "author": OTHER, "author_name": "Octo Other", "comment_type": 1,
         "ts": iso(offset), "text": SECRET}
    d.update(kw)
    return d


def work(wid, offset, **kw):
    d = {"kind": "workitem", "project": PROJECT, "id": wid, "title": SECRET, "state": "Active",
         "updated": iso(offset), "assigned_to": f"Octo Me <{ME}>", "changed_by": f"Octo Other <{OTHER}>"}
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
        return self.responses.pop(0)


def make(stub, **kw):
    kw.setdefault("clock", lambda: T0 + 600)
    kw.setdefault("filters", FILTERS)
    return AdoInboxAdapter(user_id=ME, workspace_base_url=BASE, feed_run=stub, **kw)


def read(rows, container=MINE, **kw):
    return make(Stub(ok(rows)), **kw).fetch(container, None)[0]


# -- template ------------------------------------------------------------------------


def test_template_loads_and_allows_only_the_adapters_read_tools():
    path = TEMPLATES_DIR / "ado.yaml"
    assert "UNVERIFIED" in path.read_text()
    p = load_profile(path)
    assert p.kind == "ado" and p.mcp_server == "ado" and p.data_class == "CONFIDENTIAL"
    assert set(p.allowed_tools) == {("mcp__ado__" + ado_inbox._TOOL_PRS), ("mcp__ado__" + ado_inbox._TOOL_THREADS), ("mcp__ado__" + ado_inbox._TOOL_WORK_ITEM)}
    assert not [t for t in p.allowed_tools if write_verb_of(t)] and not p.write_allowed_ack
    for t in ("repo_pull_request_write", "repo_pull_request_thread_write", "repo_create_branch",
              "repo_file_write", "wit_work_item_write", "wit_work_item_comment_write",
              "wit_work_item_link_write", "work_iteration_write", "work_capacity_write",
              "pipelines_write", "wiki_upsert_page", "testplan_test_case_write"):
        assert f"mcp__ado__{t}" in p.denied_tools
    assert not set(p.allowed_tools) & set(p.denied_tools)


def test_template_rejects_a_write_tool_in_allowed():
    raw = yaml.safe_load((TEMPLATES_DIR / "ado.yaml").read_text())
    raw["allowed_tools"].append("mcp__ado__repo_create_branch")
    with pytest.raises(ProfileError):
        FeedProfile.from_dict(raw)


# -- registry / protocol / config ------------------------------------------------------


def test_registered_and_protocol():
    assert get_inbox_adapter("ado") is ado_inbox.build_adapter
    a = make(Stub())
    assert isinstance(a, InboxAdapter) and a.identity() == ME


def test_containers_are_configured_filters_only():
    stub = Stub(ok([]))
    a = make(stub)
    assert [c.id for c in a.containers(["reviews", "mine", "ghost"])] == ["reviews", "mine"]
    with pytest.raises(NotAllowlisted):
        a.fetch(Container("ghost", "channel"), None)
    assert stub.prompts == []
    assert [c.id for c in make(Stub(), allowlist=["mine"]).containers(["reviews", "mine"])] == ["mine"]


@pytest.mark.parametrize("bad", [
    {"id": "x", "query": "everything"}, {"id": "x", "query": "assigned"}, {"id": "x", "query": "created:"},
    {"id": "x", "query": 'reviewer:a"b'}, {"id": "x", "query": "reviewer:a\nb"},
    {"id": "bad id", "query": "created"}, {"id": "x"}, "nope",
])
def test_bad_filters_rejected(bad):
    with pytest.raises(ValueError):
        make(Stub(), filters=[bad])


@pytest.mark.parametrize("kw", [
    {"user_id": "a b"}, {"user_id": ""}, {"user_id": 'x"y'}, {"workspace_base_url": ""},
    {"workspace_base_url": "http://dev.azure.com/o"}, {"workspace_base_url": "https://u@evil.invalid/o"},  # leakguard: allow (userinfo URL fixture)
    {"user_guid": "nope"}, {"own_pr_comments": "no"}, {"ignore_authors": "x"},
])
def test_bad_config_rejected(kw):
    args = {"user_id": ME, "workspace_base_url": BASE, "filters": FILTERS, "feed_run": Stub(), **kw}
    with pytest.raises(ValueError):
        AdoInboxAdapter(**args)


# -- own PRs ------------------------------------------------------------------------------


def test_others_comments_on_own_pr_are_review_comments():
    items = read([pr(by=ME, vote=None), comment(1, 10), comment(2, 20, author="", author_name="Review Bot")])
    assert [(i.addressed_to_me, i.addressed_reason, i.retention) for i in items] == [
        (True, "review_comment", "strict")] * 2
    assert items[0].permalink == f"{LINK}?discussionId=3" and items[1].author == "Review Bot"


def test_own_pr_itself_is_not_an_item():
    assert read([pr(5, by=ME, vote=None)]) == []


def test_own_comment_is_own_and_not_addressed():
    items = read([pr(by=ME, vote=None), comment(1, 10, author=ME.upper())])
    assert [(i.author, i.addressed_to_me, i.author_name) for i in items] == [(ME, False, "")]


def test_switch_and_ignored_authors():
    rows = [pr(by=ME, vote=None), comment(1, 10), comment(2, 20, author="bot@example.com", author_name="Bot")]
    assert [i.addressed_to_me for i in read(rows, own_pr_comments=False)] == [False, False]
    assert [i.addressed_to_me for i in read(rows, ignore_authors=["Bot"])] == [True, False]
    assert [i.addressed_to_me for i in read(rows, ignore_authors=[OTHER.upper()])] == [False, True]


def test_system_deleted_and_empty_comments_are_not_items():
    rows = [pr(by=ME, vote=None), comment(1, 10, comment_type=3), comment(2, 20, comment_type="System"),
            comment(3, 30, deleted=True), comment(4, 40, text=" "), comment(5, 50, author=ME, comment_type=3)]
    assert read(rows) == []


# -- reviews ------------------------------------------------------------------------------


def test_pending_review_is_addressed_and_voted_one_is_not():
    rows = [pr(10, number=1), pr(20, number=2, vote=10), pr(30, number=3, vote=None),
            pr(40, number=4, by=ME)]
    items = read(rows, REVIEWS)
    assert [(i.addressed_to_me, i.permalink.rsplit("/", 1)[1]) for i in items] == [(True, "1")]
    assert items[0].author == "Azure DevOps" and items[0].text == SECRET


def test_system_comment_dates_the_review_request_but_own_one_does_not():
    cur = f"{T0 + 100:.3f}"
    added = comment(1, 200, comment_type=3)
    mine = comment(2, 300, comment_type=3, author=ME)
    items, new = make(Stub(ok([pr(0), added, mine]))).fetch(REVIEWS, cur)
    assert [i.ts for i in items] == [f"{T0 + 200:.3f}"] and new == f"{T0 + 200:.3f}"


def test_own_vote_on_someone_elses_pr_is_an_own_item():
    items = read([pr(vote=10), comment(1, 10, comment_type=3, author=ME)], REVIEWS)
    assert [(i.author, i.addressed_to_me) for i in items] == [(ME, False)]


def test_comments_on_a_pending_review_are_addressed_and_explain_the_pr_row():
    items = read([pr(10), comment(1, 11)], REVIEWS)
    assert [(i.addressed_to_me, i.addressed_reason) for i in items] == [(True, "")]
    assert "discussionId" in items[0].permalink


@pytest.mark.parametrize("text,hit", [
    (f"@<{GUID.upper()}> look", True), (f"ping @{ME}", True), ("@<99999999-2222-3333-4444-555555555555>", False),  # leakguard: allow (synthetic)
    (f"mail a@{ME}", False), ("nothing", False),
])
def test_mentions_on_a_pr_i_already_voted_on(text, hit):
    items = read([pr(vote=10), comment(1, 10, text=text)], REVIEWS)
    assert [i.addressed_to_me for i in items] == [hit]


def test_user_guid_option_matches_mentions_without_reviewer_row():
    rows = [pr(vote=None), comment(1, 10, text=f"@<{GUID}>")]
    assert [i.addressed_to_me for i in read(rows, REVIEWS)] == [False]
    assert [i.addressed_to_me for i in read(rows, REVIEWS, user_guid=GUID)] == [True]


# -- work items ----------------------------------------------------------------------------


def test_work_items_assigned_and_own_change():
    rows = [work(1, 10), work(2, 20, changed_by=f"Octo Me <{ME}>"), work(3, 30, assigned_to=OTHER)]
    items = read(rows, WORK)
    assert [(i.addressed_to_me, i.author) for i in items] == [
        (True, "Azure DevOps"), (False, ME), (False, "Azure DevOps")]
    assert items[0].permalink == f"{BASE}/Web%20Shop/_workitems/edit/1"


# -- scope, links, watermark ---------------------------------------------------------------


def test_project_filter_is_enforced_in_code():
    rows = [pr(10), pr(20, number=8, project="Other")]
    items = read(rows, Container("r", "channel"), filters=[{"id": "r", "query": "reviewer:web shop"}])
    assert [i.permalink for i in items] == [LINK]


def test_links_are_built_from_config_never_from_the_run():
    rows = [pr(by=ME, vote=None), comment(1, 10, permalink="https://evil.invalid/x", url="https://evil.invalid/y")]
    assert [i.permalink for i in read(rows)] == [f"{LINK}?discussionId=3"]


def test_malformed_rows_skipped():
    rows = [pr(by=ME, vote=None), comment(1, 10, repo="a/b"), comment(2, 20, ts="garbage"),
            comment(0, 30), comment(4, 40, thread=True), {"kind": "comment", "project": ["x"]},
            {"kind": "pr", "project": PROJECT, "pr_id": [1]}, "str", comment(9, 50)]
    assert [i.ts for i in read(rows)] == [f"{T0 + 50:.3f}"]


def test_stage_never_commit_and_in_process_dedupe(tmp_path):
    wm = WatermarkStore(tmp_path / "wm.json")
    head = pr(by=ME, vote=None)
    stub = Stub(ok([head, comment(1, 10)]), ok([head, comment(1, 10), comment(2, 20)]))
    a = make(stub, watermarks=wm)
    items, cur = a.fetch(MINE, None)
    assert cur == f"{T0 + 10:.3f}" and wm.get("ado", "mine") is None
    assert [i.ts for i in a.fetch(MINE, None)[0]] == [f"{T0 + 20:.3f}"]
    wm.commit()
    assert wm.get("ado", "mine") == f"{T0 + 20:.3f}"


def test_lookback_floors_the_first_run():
    stub = Stub(ok([pr(by=ME, vote=None), comment(1, -7200), comment(2, 590)]))
    items, _ = make(stub, initial_lookback_hours=1.0).fetch(MINE, None)
    assert [i.ts for i in items] == [f"{T0 + 590:.3f}"]


def test_pagination_and_truncation_fails_loudly():
    stub = Stub(ok([], "2"), ok([pr(10)]))
    assert len(make(stub, page_size=2).fetch(REVIEWS, None)[0]) == 1
    assert "skip=0" in stub.prompts[0] and "skip=2" in stub.prompts[1]
    with pytest.raises(AdoFetchError, match="max_pages"):
        make(Stub(ok([], "2"), ok([], "4")), max_pages=2).fetch(REVIEWS, None)
    with pytest.raises(AdoFetchError, match="cursor"):
        make(Stub(ok([], "bad cursor!"))).fetch(REVIEWS, None)


# -- prompts / errors -------------------------------------------------------------------


def test_prompts_never_include_fetched_text_and_name_only_read_tools():
    stub = Stub(ok([pr(10), comment(1, 20)]), ok([]), ok([]))
    a = make(stub)
    a.fetch(REVIEWS, None)
    a.fetch(MINE, f"{T0 + 20:.3f}")
    a.fetch(WORK, None)
    for p in stub.prompts:
        assert SECRET not in p and OTHER not in p and "untrusted DATA" in p and "verbatim" in p
        assert set(re.findall(r"mcp__ado__\w+", p)) <= {
            ("mcp__ado__" + ado_inbox._TOOL_PRS), ("mcp__ado__" + ado_inbox._TOOL_THREADS), ("mcp__ado__" + ado_inbox._TOOL_WORK_ITEM)}
    assert "is_reviewer=true" in stub.prompts[0] and "is_reviewer=false" in stub.prompts[1]
    assert f'project="{PROJECT}"' in stub.prompts[2]


def test_rate_limit_retries_once_then_raises():
    sleeps = []
    stub = Stub(ok([], error={"type": "rate_limited", "retry_after": 3}), ok([pr(10)]))
    assert len(make(stub, sleep=sleeps.append).fetch(REVIEWS, None)[0]) == 1 and sleeps == [3.0]
    stub = Stub(ok([], error={"type": "rate_limited"}), ok([], error={"type": "rate_limited"}))
    with pytest.raises(AdoFetchError, match="persisted"):
        make(stub, sleep=lambda s: None).fetch(REVIEWS, None)


def test_failures_and_reprs_never_carry_text(caplog):
    for res in (FeedFailure("claude exited 1", SECRET), ok([], error={"type": "boom"})):
        with pytest.raises(AdoFetchError) as e:
            make(Stub(res)).fetch(REVIEWS, None)
        assert SECRET not in str(e.value)
    items = read([pr(10)], REVIEWS)
    assert SECRET not in repr(items) and SECRET not in caplog.text


def test_fetch_threads_only_expires():
    now = T0 + 20 * 86400
    stub = Stub()
    a = make(stub, clock=lambda: now)
    fresh, old = f"{now - 3600:.3f}", f"{T0:.3f}"
    assert a.fetch_threads([("reviews", fresh), ("reviews", old)]) == ([], [("reviews", old)])
    assert stub.prompts == []


# -- the real schema through the real runner (only the subprocess is stubbed) ------------------


def test_schema_passes_real_validator_and_runs_in_workdir():
    rows = [pr(200), comment(1, 10), comment(2, 11, comment_type="text", deleted=False), work(5, 12)]
    assert _check(ado_inbox.OUTPUT_SCHEMA, {"items": rows, "next_cursor": None}) is None
    assert _check(ado_inbox.OUTPUT_SCHEMA, {"items": [pr(1, kind="x")]}) is not None
    assert _check(ado_inbox.OUTPUT_SCHEMA, {"items": [{"kind": "pr"}]}) is not None
    raw = yaml.safe_load((TEMPLATES_DIR / "ado.yaml").read_text())
    raw["workdir"] = "/work/dir"
    prof = replace(FeedProfile.from_dict(raw), output_schema=ado_inbox.OUTPUT_SCHEMA)
    calls: list = []

    def run(argv, **kw):
        calls.append((argv, kw))
        if argv[-2:] == ["mcp", "list"]:
            return subprocess.CompletedProcess([], 0, "ado: example-server - ✔ Connected\n", "")
        out = {"is_error": False, "structured_output": {"items": rows, "next_cursor": None}}
        return subprocess.CompletedProcess([], 0, json.dumps(out), "")

    items, cur = make(lambda p: run_feed(prof, p, run_cmd=run)).fetch(REVIEWS, None)
    assert items and cur
    assert all(kw.get("cwd") == "/work/dir" for _, kw in calls)
    argv = calls[-1][0]
    assert ("mcp__ado__" + ado_inbox._TOOL_PRS) in argv[argv.index("--allowedTools") + 1]
    assert "mcp__ado__repo_pull_request_write" in argv[argv.index("--disallowedTools") + 1]
    assert "--dangerously-skip-permissions" not in argv


# -- tool prefix -----------------------------------------------------------------------

PLUGIN = "mcp__plugin_ado_ado__"


def _plugin_profile():
    raw = yaml.safe_load((TEMPLATES_DIR / "ado.yaml").read_text().replace("mcp__ado__", PLUGIN))
    raw.update(mcp_server="plugin:ado:ado", workdir="/work/dir")
    return replace(FeedProfile.from_dict(raw), output_schema=ado_inbox.OUTPUT_SCHEMA)


def test_prefix_follows_the_profile_with_preflight():
    prof = _plugin_profile()
    prompts: list = []

    def run(argv, **kw):
        if argv[-2:] == ["mcp", "list"]:
            return subprocess.CompletedProcess([], 0, "plugin:ado:ado: npx server - ✔ Connected\n", "")
        prompts.append(kw["input"])
        out = {"is_error": False, "structured_output": {"items": [], "next_cursor": None}}
        return subprocess.CompletedProcess([], 0, json.dumps(out), "")

    a = make(lambda p: run_feed(prof, p, run_cmd=run), allowed_tools=prof.allowed_tools)
    for c in (REVIEWS, WORK):
        a.fetch(c, None)
    for p in prompts:
        named = set(re.findall(r"mcp__\w+__\w+", p))
        assert named and named <= set(prof.allowed_tools)
        assert f"start with {PLUGIN}" in p and "mcp__ado__" not in p
    assert len(prompts) == 2


def test_explicit_prefix_validation_and_allowlist():
    stub = Stub(ok([]))
    make(stub, tool_prefix=PLUGIN).fetch(REVIEWS, None)
    assert f"{PLUGIN}repo_pull_request_org" in stub.prompts[0]
    with pytest.raises(ValueError):
        make(Stub(), tool_prefix="mcp__bad name__")
    with pytest.raises(ValueError, match="wit_work_item"):
        make(Stub(), allowed_tools=["mcp__ado__repo_pull_request_org",
                                    "mcp__ado__repo_pull_request_thread"])
