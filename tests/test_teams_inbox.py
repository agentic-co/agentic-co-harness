"""TeamsInboxAdapter tests. Synthetic data only; the feed run is stubbed."""

from __future__ import annotations

import re
from datetime import datetime, timezone

import pytest

from agentco_harness.ext import teams_inbox
from agentco_harness.ext.teams_inbox import (
    NotAllowlisted,
    TeamsFetchError,
    TeamsInboxAdapter,
    chat_kind,
    epoch_of,
    mentions_name,
    parse_container,
    safe_permalink,
)
from agentco_harness.feeds import FeedFailure, FeedResult, load_profile
from agentco_harness.feeds.profile import TEMPLATES_DIR, write_verb_of
from agentco_harness.inbox import Container, InboxAdapter, WatermarkStore, get_inbox_adapter

SECRET = "zz-secret-body-zz"
ME = "me@example.test"
NAME = "Alex Example"
OTHER = "other@example.test"
TEAM = "00000000-0000-4000-8000-000000000001"  # leakguard: allow (synthetic all-zero team id)
CHAN = "19:abc123def456@thread.tacv2"
CH = f"team:{TEAM}/channel:{CHAN}"
DM = "19:aaaa_bbbb@unq.gbl.spaces"  # leakguard: allow (synthetic Teams 1:1 chat id shape)
GRP = "19:grp123@thread.v2"
T0 = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc).timestamp()
MESSAGES = "mcp__claude_ai_Microsoft_365__"


def iso(offset_s=0.0, frac="000"):
    return datetime.fromtimestamp(T0 + offset_s, tz=timezone.utc).strftime(f"%Y-%m-%dT%H:%M:%S.{frac}Z")


def chat_row(mid, offset, chat=DM, **kw):
    d = {"id": str(mid), "chat_id": chat, "author_id": OTHER, "author_name": "Sam Other",
         "ts": iso(offset), "text": SECRET, "web_url": "https://teams.microsoft.com/l/message/x"}
    d.update(kw)
    return d


def chan_row(mid, offset, **kw):
    d = {"id": str(mid), "team_id": TEAM, "channel_id": CHAN, "author_id": OTHER,
         "author_name": "Sam Other", "ts": iso(offset), "text": SECRET,
         "web_url": "https://teams.microsoft.com/l/message/y"}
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


def make(stub, allowlist=("chats", CH), **kw):
    kw.setdefault("clock", lambda: T0 + 600)
    kw.setdefault("user_name", NAME)
    return TeamsInboxAdapter(user_id=ME, allowlist=list(allowlist), feed_run=stub, **kw)


CHATS = Container("chats", "group")
CHANNEL = Container(CH, "channel")


# -- template / registry -----------------------------------------------------------------


def test_template_loads_and_allows_only_read_tools():
    p = load_profile(TEMPLATES_DIR / "teams.yaml")
    assert p.kind == "teams" and p.data_class == "CONFIDENTIAL"
    assert set(p.allowed_tools) == {MESSAGES + t for t in (
        "chat_message_search", "teams_list_channel_messages", "teams_list_chats",
        "teams_list_teams", "teams_list_channels", "read_resource", "get_me")}
    assert not [t for t in p.allowed_tools if write_verb_of(t)]
    for t in ("teams_send_chat_message", "teams_send_channel_message", "teams_reply_channel_message",
              "teams_create_chat", "outlook_send_mail", "outlook_send_draft", "outlook_create_draft",
              "outlook_forward_mail", "outlook_trash_thread", "outlook_batch_delete_messages",
              "sharepoint_upload_file", "sharepoint_update_file", "sharepoint_delete_item"):
        assert MESSAGES + t in p.denied_tools
    assert not set(p.allowed_tools) & set(p.denied_tools)


def test_registered_and_protocol():
    a = get_inbox_adapter("teams")(user_id=ME, user_name=NAME, allowlist=["chats"], feed_run=Stub())
    assert isinstance(a, TeamsInboxAdapter) and isinstance(a, InboxAdapter) and a.identity() == ME


# -- validation -------------------------------------------------------------------------


def test_container_validation():
    assert parse_container(CH) == (TEAM, CHAN)
    for bad in ("team:notaguid/channel:" + CHAN, f"team:{TEAM}/channel:19:x@evil", f"team:{TEAM}",
                f"team:{TEAM}/channel:{CHAN}/x\nrm", "chat", "", f"team:{TEAM}/channel:{CHAN} extra"):
        assert parse_container(bad) is None
    a = make(Stub())
    with pytest.raises(ValueError, match="container"):
        a.containers(["chats", "team:x/channel:y"])
    assert [c.kind for c in a.containers(["chats", CH])] == ["group", "channel"]


def test_channel_containers_need_user_name():
    with pytest.raises(ValueError, match="user_name"):
        TeamsInboxAdapter(user_id=ME, allowlist=[CH], feed_run=Stub())
    TeamsInboxAdapter(user_id=ME, allowlist=["chats"], feed_run=Stub())  # chats alone is fine
    with pytest.raises(ValueError, match="user id"):
        TeamsInboxAdapter(user_id="me@x y", feed_run=Stub())
    with pytest.raises(ValueError, match="user name"):
        TeamsInboxAdapter(user_id=ME, user_name='Al "x"', feed_run=Stub())


def test_not_allowlisted():
    a = make(Stub(), allowlist=["chats"], user_name="")
    other = f"team:{TEAM}/channel:19:other@thread.tacv2"
    with pytest.raises(NotAllowlisted):
        a.fetch(Container(other, "channel"), None)
    with pytest.raises(NotAllowlisted):
        a.fetch_threads([(other, "1700000000000")])


# -- mapping ---------------------------------------------------------------------------


def test_chat_dm_vs_group_kind_and_addressing():
    assert chat_kind(DM) == "dm" and chat_kind(GRP) == "group"
    assert chat_kind(GRP, "oneOnOne") == "dm" and chat_kind(DM, "group") == "dm"
    stub = Stub(ok([
        chat_row("1", 10, chat=DM),
        chat_row("2", 20, chat=GRP),
        chat_row("3", 30, chat=GRP, text=f"hey {NAME.upper()}, can you look?"),
        chat_row("4", 40, chat=GRP, chat_type="oneOnOne"),
    ]))
    items, _ = make(stub).fetch(CHATS, None)
    by = {i.ts: i for i in items}
    dm, grp, grp_named, grp_oneone = (by[f"{T0 + o:.3f}"] for o in (10, 20, 30, 40))
    assert (dm.container_id, dm.container_kind, dm.addressed_to_me, dm.retention) == (DM, "dm", True, "strict")
    assert (grp.container_id, grp.container_kind, grp.addressed_to_me, grp.retention) == (GRP, "group", False, "standard")
    assert grp_named.addressed_to_me and grp_named.retention == "strict"
    assert grp_oneone.container_kind == "dm"
    assert all(i.source == "teams" and i.thread_ts == "" and i.author == OTHER for i in items)
    assert dm.text == SECRET and SECRET not in repr(dm)


def test_name_mention_matching():
    assert mentions_name("hi <at>Alex Example</at> please", NAME)
    assert mentions_name("ping alex example!", NAME)
    assert not mentions_name("Alex Examples is someone else", NAME)
    assert not mentions_name("xAlex Example", NAME)
    assert not mentions_name("Alex   Example", NAME)
    assert not mentions_name("anything", "")
    assert not mentions_name(None, NAME)  # type: ignore[arg-type]


def test_channel_rows_use_configured_container_and_thread_anchor():
    stub = Stub(ok([
        chan_row("1700000000111", 10, team_id="ignored", channel_id="ignored"),
        chan_row("1700000000222", 20, text=f"cc {NAME}"),
    ]))
    items, _ = make(stub).fetch(CHANNEL, None)
    assert [i.container_id for i in items] == [CH, CH]
    assert [i.container_kind for i in items] == ["channel", "channel"]
    assert [i.addressed_to_me for i in items] == [False, True]
    # a top-level channel message is its own loop anchor: the message id, not the epoch ts
    assert [i.thread_ts for i in items] == ["1700000000111", "1700000000222"]
    assert items[0].ts == f"{T0 + 10:.3f}"


def test_own_messages_map_to_user_id():
    stub = Stub(ok([
        chat_row("1", 10, author_id=ME.upper()),
        chat_row("2", 20, author_id="guid-1234", author_name=NAME.lower()),
        chat_row("3", 30, author_id=OTHER, text=f"{NAME}?"),
    ]))
    items, _ = make(stub).fetch(CHATS, None)
    assert [i.author for i in items] == [ME, ME, OTHER]
    assert [i.addressed_to_me for i in items] == [False, False, True]  # own never addressed (even in a DM)


def test_own_item_in_channel_not_addressed_even_when_name_in_text():
    row = chan_row("9000000000001", 5, author_id=ME, author_name=NAME, text=f"note to {NAME}")
    it = make(Stub()).map_row(row, CH)
    assert it.author == ME and not it.addressed_to_me


def test_permalink_host_filter():
    good = ["https://teams.microsoft.com/l/message/1", "https://teams.cloud.microsoft/l/message/2"]
    for g in good:
        assert safe_permalink(g) == g
    for bad in ("http://teams.microsoft.com/l/m", "https://evil.example.test/l/m",
                "https://teams.microsoft.com.evil.test/l/m", "https://teams.microsoft.com@evil.test/l",  # leakguard: allow (userinfo-spoof URL fixture, not an address)
                "https://evil.test/teams.microsoft.com", "javascript:alert(1)", "", None,
                "https://teams.microsoft.com/l/ x", "https://teams.microsoft.com:8443/l/m"):
        assert safe_permalink(bad) == ""
    stub = Stub(ok([chat_row("1", 10, web_url="https://evil.example.test/x"), chat_row("2", 20)]))
    items, _ = make(stub).fetch(CHATS, None)
    assert [i.permalink for i in items] == ["", "https://teams.microsoft.com/l/message/x"]


def test_epoch_conversion():
    assert epoch_of("2026-12-01T14:00:00.123Z") == f"{T0 + 0.123:.3f}"
    assert epoch_of("2026-12-01T14:00:00.1234567Z") == f"{T0 + 0.123456:.3f}"
    assert epoch_of("2026-12-01T14:00:00Z") == f"{T0:.3f}"
    assert epoch_of("nonsense") is None and epoch_of(None) is None


def test_bad_rows_dropped():
    stub = Stub(ok([
        {"id": "1", "author_id": OTHER, "ts": iso(1), "text": "x"},  # no container
        chat_row("2", 2, chat="not-a-chat"),
        chat_row("3 bad id", 3),
        chat_row("4", 4, ts="garbage"),
        "not a row",
        chat_row("5", 5),
    ]))
    items, _ = make(stub).fetch(CHATS, None)
    assert [i.ts for i in items] == [f"{T0 + 5:.3f}"]


# -- fetch: watermark strictness / staging / paging -------------------------------------


def test_watermark_is_strict_staged_never_committed(tmp_path):
    wm = WatermarkStore(tmp_path / "wm.json")
    stub = Stub(ok([chat_row("1", -10), chat_row("2", 0), chat_row("3", 10)]),
                ok([chat_row("3", 10), chat_row("4", 20)]))
    a = make(stub, watermarks=wm)
    cursor = f"{T0:.3f}"
    items, new = a.fetch(CHATS, cursor)
    assert [i.ts for i in items] == [f"{T0 + 10:.3f}"] and new == f"{T0 + 10:.3f}"  # == cursor excluded
    assert wm.get("teams", "chats") is None  # staged, not committed
    wm.commit()
    assert wm.get("teams", "chats") == f"{T0 + 10:.3f}"
    # same process, uncommitted cursor reused: the high-water map stops a re-read
    items2, _ = a.fetch(CHATS, cursor)
    assert [i.ts for i in items2] == [f"{T0 + 20:.3f}"]


def test_no_items_returns_cursor_unchanged():
    items, new = make(Stub(ok([]))).fetch(CHATS, "123.000")
    assert items == [] and new == "123.000"


def test_dedupe_by_container_and_message_id_and_paging():
    stub = Stub(ok([chat_row("1", 10), chat_row("2", 20, chat=GRP)], nxt="25"),
                ok([chat_row("1", 10), chat_row("3", 30)]))
    items, _ = make(stub).fetch(CHATS, None)
    assert [i.ts for i in items] == [f"{T0 + o:.3f}" for o in (10, 20, 30)]
    assert "offset=0" in stub.prompts[0] and "offset=25 " in stub.prompts[1]


def test_first_run_floor_applies_lookback():
    stub = Stub(ok([chat_row("1", -7200), chat_row("2", 100)]))
    a = make(stub, initial_lookback_hours=1)
    items, _ = a.fetch(CHATS, None)
    assert [i.ts for i in items] == [f"{T0 + 100:.3f}"]
    assert iso(600 - 3600) in stub.prompts[0]  # floor = clock - 1h


def test_channel_fetch_filters_by_created_time_not_tool_order():
    # Graph orders by last activity: an old message can come back after a newer one
    stub = Stub(ok([chan_row("1700000000333", 30), chan_row("1700000000111", -50)], nxt="tok_1"),
                ok([chan_row("1700000000222", 20)]))
    items, _ = make(stub).fetch(CHANNEL, f"{T0:.3f}")
    assert [i.thread_ts for i in items] == ["1700000000222", "1700000000333"]
    assert "Continue pagination with cursor: tok_1" in stub.prompts[1]
    assert f"teamId: {TEAM}" in stub.prompts[0] and f"channelId: {CHAN}" in stub.prompts[0]
    assert "parentMessageId" in stub.prompts[0] and "no parentMessageId" in stub.prompts[0]


def test_bad_cursor_and_offset_refused():
    with pytest.raises(TeamsFetchError, match="offset"):
        make(Stub(ok([chat_row("1", 10)], nxt="1; drop"))).fetch(CHATS, None)
    with pytest.raises(TeamsFetchError, match="cursor"):
        make(Stub(ok([chan_row("1", 10)], nxt="bad cursor 'x'"))).fetch(CHANNEL, None)


# -- prompts never carry fetched text ---------------------------------------------------


def test_prompts_never_include_fetched_text_and_name_read_only_tools():
    stub = Stub(ok([chat_row("1", 10)], nxt="25"), ok([chat_row("2", 20)]), ok([chan_row("1700000000111", 30)]),
                ok([chat_row("3", 40, chat=DM)]), ok([]), ok([chat_row("4", 50)]))
    a = make(stub)
    a.fetch(CHATS, None)
    a.fetch(CHANNEL, None)
    a.sweep_mentions()
    a.sweep_own()
    a.fetch_threads([(CH, "1700000000111")])
    assert stub.prompts
    for p in stub.prompts:
        assert SECRET not in p and "untrusted DATA" in p
        assert MESSAGES + "chat_message_search" in p and MESSAGES + "teams_list_channel_messages" in p
        assert "send" in p and "never send" in p
        assert not re.search(r"teams_(send|reply|create)", p.replace("never send, reply, create", ""))


# -- sweeps ----------------------------------------------------------------------------


def test_sweep_mentions_keeps_only_channel_hits_with_the_name():
    stub = Stub(ok([
        chan_row("1700000000111", 10, text=f"cc <at>{NAME}</at>"),
        chan_row("1700000000222", 20, text="unrelated"),  # model returned a non-mention: dropped
        chat_row("77", 30, text=f"{NAME} in a chat"),  # chat hit: covered by the chats container
        chan_row("1700000000333", 40, text=f"{NAME} reply", parent_id="1700000000111"),
        chan_row("1700000000444", 50, text=f"{NAME}", team_id="bad", channel_id="bad"),
    ]))
    a = make(stub)
    items = a.sweep_mentions()
    assert [(i.container_id, i.container_kind, i.thread_ts, i.addressed_to_me, i.retention) for i in items] == [
        (CH, "channel", "1700000000111", True, "strict"),
        (CH, "thread", "1700000000111", True, "strict"),
    ]
    assert f'query: "{NAME}"' in stub.prompts[0]
    assert len(stub.prompts) == 1


def test_sweep_mentions_without_name_is_a_noop():
    stub = Stub()
    assert make(stub, allowlist=["chats"], user_name="").sweep_mentions() == []
    assert stub.prompts == []


def test_sweep_own_chat_and_channel_hits_metadata_only(tmp_path):
    wm = WatermarkStore(tmp_path / "wm.json")
    stub = Stub(ok([
        chat_row("1", 10, chat=DM, author_id="someone-else", text=SECRET),  # model said own: trusted by query, forced
        chat_row("2", 20, chat=GRP),
        chan_row("1700000000999", 30, parent_id="1700000000111"),
        chan_row("1700000000888", 40),
        chat_row("3", -4000),  # older than the floor
    ]))
    a = make(stub, watermarks=wm, initial_lookback_hours=1)
    items = a.sweep_own()
    assert [(i.container_id, i.container_kind, i.thread_ts) for i in items] == [
        (DM, "dm", ""), (GRP, "group", ""), (CH, "thread", "1700000000111"), (CH, "channel", "1700000000888")]
    assert all(i.author == ME and i.text == "" and not i.addressed_to_me for i in items)
    assert f"sender: {ME}" in stub.prompts[0] and "empty string" in stub.prompts[0]
    assert wm.get("teams", "__own__") is None
    wm.commit()
    assert wm.get("teams", "__own__") == f"{T0 + 40:.3f}"


# -- threads --------------------------------------------------------------------------


def test_fetch_threads_reads_replies_with_parent_message_id(tmp_path):
    wm = WatermarkStore(tmp_path / "wm.json")
    parent = str(int((T0 - 100) * 1000))  # Teams ids are creation-time milliseconds
    stub = Stub(ok([
        chan_row(parent, 0),  # the parent is not a reply
        chan_row("1700000000555", 15, parent_id=parent, author_id=ME, author_name=NAME),
        chan_row("1700000000666", 25, parent_id=parent, text=f"{NAME}?"),
    ]))
    a = make(stub, watermarks=wm, initial_lookback_hours=24)
    items, expired = a.fetch_threads([(CH, parent)])
    assert expired == []
    assert [(i.container_kind, i.thread_ts, i.author, i.addressed_to_me) for i in items] == [
        ("thread", parent, ME, False), ("thread", parent, OTHER, True)]
    assert f"parentMessageId: {parent}" in stub.prompts[0]
    assert wm.get("teams", CH, parent) is None
    wm.commit()
    assert wm.get("teams", CH, parent) == f"{T0 + 25:.3f}"


def test_fetch_threads_ttl_expiry_and_chat_loops_make_no_call():
    stub = Stub()
    a = make(stub, thread_ttl_days=1)
    old_anchor = f"{T0 - 3 * 86400:.3f}"
    fresh_chat = f"{T0 + 500:.3f}"
    old_channel_anchor = str(int((T0 - 3 * 86400) * 1000))  # ms id from three days ago
    items, expired = a.fetch_threads([(DM, old_anchor), (GRP, fresh_chat), (CH, old_channel_anchor)])
    assert items == [] and stub.prompts == []
    assert expired == [(DM, old_anchor), (CH, old_channel_anchor)]


def test_fetch_threads_rejects_bad_anchor():
    with pytest.raises(ValueError, match="anchor"):
        make(Stub()).fetch_threads([(CH, "bad anchor\n")])


# -- errors / rate limits -----------------------------------------------------------------


def test_rate_limit_retries_once_then_fails():
    slept = []
    stub = Stub(ok([], error={"type": "rate_limited", "retry_after": 3}), ok([chat_row("1", 10)]))
    items, _ = make(stub, sleep=slept.append).fetch(CHATS, None)
    assert len(items) == 1 and slept == [3.0]
    stub = Stub(*[ok([], error={"type": "rate_limited"})] * 2)
    with pytest.raises(TeamsFetchError, match="rate limit"):
        make(stub, sleep=lambda s: None).fetch(CHATS, None)


def test_failures_never_leak_text():
    with pytest.raises(TeamsFetchError) as e:
        make(Stub(FeedResult(data={"nope": SECRET}))).fetch(CHATS, None)
    assert SECRET not in str(e.value)
    with pytest.raises(TeamsFetchError, match="feed run failed"):
        make(Stub(FeedFailure("boom", detail="x"))).fetch(CHATS, None)
    with pytest.raises(TeamsFetchError, match="teams read error: other"):
        make(Stub(ok([chat_row("1", 1)], error={"type": "other"}))).fetch(CHATS, None)


# -- handler end to end ----------------------------------------------------------------


def test_handler_opens_dm_loop_then_own_message_closes_it_via_sweep_own(tmp_path):
    from agentco_harness.inbox.ledger import OpenLoopLedger
    from tests.test_inbox_handler import NOW, Env

    e = Env(tmp_path, source="teams", user_id=ME, user_name=NAME, allowlist=["chats"], sweep_mentions=True)
    now_ts = NOW.timestamp()

    def row(mid, offset, **kw):
        d = chat_row(mid, 0, **kw)
        d["ts"] = datetime.fromtimestamp(now_ts + offset, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        return d

    state = {"own": []}

    def feed(prompt):
        e.calls.append(prompt)
        if "sender:" in prompt:
            return ok(state["own"])
        if "recipient:" in prompt:
            return ok([row("m1", -600, text=f"can you review this? {SECRET}")])
        return ok([])

    e.feed = feed
    first = e.run()
    assert first.status == "ok", first
    assert first.counts["items"] == 1 and first.counts["needs_reply"] == 1
    assert SECRET not in e.brief_text()
    assert e.wm().get("teams", "chats") and e.wm().get("slack", "chats") is None
    loops = OpenLoopLedger(tmp_path / "state").open_items()
    assert [(l.container, l.source, l.container_kind) for l in loops] == [(DM, "teams", "dm")]

    # the user answers in the same chat later; only the own-message sweep sees it
    state["own"] = [row("m2", -300, author_id=ME, author_name=NAME, text="")]
    second = e.run(now=NOW.replace(hour=NOW.hour + 1))
    assert second.status == "ok", second
    assert second.counts["loops_closed"] == 1
    assert OpenLoopLedger(tmp_path / "state").open_items() == []
    assert any("sender:" in c for c in e.calls) and all(SECRET not in c for c in e.calls)
