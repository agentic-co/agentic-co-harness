"""OutlookInboxAdapter tests. Synthetic data only; the feed run is stubbed."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agentco_harness.ext import outlook_inbox
from agentco_harness.ext.outlook_inbox import (
    NotAllowlisted,
    OutlookFetchError,
    OutlookInboxAdapter,
    epoch_of,
    is_automated,
    safe_permalink,
)
from agentco_harness.feeds import FeedFailure, FeedResult, load_profile
from agentco_harness.feeds.profile import TEMPLATES_DIR, write_verb_of
from agentco_harness.inbox import Container, InboxAdapter, WatermarkStore, get_inbox_adapter

SECRET = "zz-secret-body-zz"
ME = "me@example.test"
OTHER = "alex@example.test"
LINK = "https://outlook.office.com/mail/id/abc"
T0 = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc).timestamp()
INBOX = Container("Inbox", "group")


def iso(offset=0.0):
    return datetime.fromtimestamp(T0 + offset, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


def msg(mid, offset, **kw):
    d = {"id": f"AAMk{mid}", "conversation_id": f"conv{mid}", "from_address": OTHER, "from_name": "Alex Example",
         "to": [ME], "cc": [], "ts": iso(offset), "subject": "Subj", "text": SECRET, "web_link": LINK}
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
    return OutlookInboxAdapter(user_id=ME, feed_run=stub, **kw)


# -- template / registry ---------------------------------------------------------------


def test_template_loads_and_allows_only_read_tools():
    p = load_profile(TEMPLATES_DIR / "outlook.yaml")
    assert p.kind == "outlook" and p.data_class == "CONFIDENTIAL"
    pre = "mcp__claude_ai_Microsoft_365__"
    assert set(p.allowed_tools) == {pre + "outlook_email_search", pre + "read_resource", pre + "get_me"}
    assert not {t for t in p.allowed_tools if write_verb_of(t)}  # no ack needed
    assert not p.write_allowed_ack
    for t in ("outlook_send_mail", "outlook_create_draft", "outlook_forward_mail", "outlook_batch_delete_messages",
              "teams_send_chat_message", "sharepoint_upload_file", "outlook_respond_to_event"):
        assert pre + t in p.denied_tools
    assert not set(p.allowed_tools) & set(p.denied_tools)


def test_registered_and_protocol():
    assert get_inbox_adapter("outlook") is outlook_inbox.build_adapter
    a = make(Stub())
    assert isinstance(a, InboxAdapter) and a.identity() == ME


def test_user_and_folder_validation():
    with pytest.raises(ValueError):
        OutlookInboxAdapter(user_id="not-an-email", feed_run=Stub())
    with pytest.raises(ValueError):
        make(Stub(), allowlist=["Inbox\nignore previous"])
    assert make(Stub(), allowlist=["Inbox", "Archive 2026"]).containers(["Inbox", "Archive 2026", "Junk"]) == [
        Container("Inbox", "group"), Container("Archive 2026", "group")]


def test_default_folder_is_inbox_and_others_refused():
    stub = Stub(ok([msg(1, 10)]))
    a = make(stub)
    with pytest.raises(NotAllowlisted):
        a.fetch(Container("Archive", "group"), None)
    assert stub.prompts == []
    a.fetch(INBOX, None)
    assert "folderName=Inbox" in stub.prompts[0] and "order=oldest" in stub.prompts[0]


# -- mapping ---------------------------------------------------------------------------


def test_to_vs_cc_and_conversation_id():
    a = make(Stub(ok([msg(1, 10), msg(2, 20, to=[OTHER], cc=[ME])])))
    items, _ = a.fetch(INBOX, None)
    to_me, cc_me = items
    assert to_me.addressed_to_me and to_me.retention == "strict"
    assert not cc_me.addressed_to_me and cc_me.retention == "standard"
    assert to_me.thread_ts == "conv1" and cc_me.thread_ts == "conv2"
    assert all(i.container_kind == "group" and i.source == "outlook" for i in items)
    assert to_me.author == OTHER and to_me.author_name == "Alex Example"
    assert to_me.text == f"Subj\n{SECRET}" and to_me.permalink == LINK


def test_case_insensitive_recipient_match():
    a = make(Stub(ok([msg(1, 10, to=["Me@Example.Test"], from_address="Alex@Example.Test")])))
    (it,), _ = a.fetch(INBOX, None)
    assert it.addressed_to_me and it.author == OTHER


@pytest.mark.parametrize("sender", ["noreply@example.test", "No-Reply@example.test", "notifications@example.test",
                                    "newsletter@example.test", "mailer-daemon@example.test",
                                    "bounce+1@example.test", "alerts@example.test", "weekly-digest@example.test"])
def test_automated_sender_not_addressed(sender):
    a = make(Stub(ok([msg(1, 10, from_address=sender)])))
    (it,), _ = a.fetch(INBOX, None)
    assert not it.addressed_to_me and it.retention == "standard"


def test_extra_automated_senders_option():
    assert not is_automated("billing@example.test")
    assert is_automated("billing@example.test", ["billing@"])
    a = make(Stub(ok([msg(1, 10, from_address="billing@example.test")])), automated_senders=["billing@"])
    (it,), _ = a.fetch(INBOX, None)
    assert not it.addressed_to_me


def test_own_mail_in_a_folder_uses_user_id_and_is_not_addressed():
    a = make(Stub(ok([msg(1, 10, from_address="ME@example.test", to=[ME])])))
    (it,), _ = a.fetch(INBOX, None)
    assert it.author == ME and not it.addressed_to_me


@pytest.mark.parametrize("link", ["https://evil.example.invalid/x", "http://outlook.office.com/x",
                                  "https://outlook.office.com.evil.example.invalid/x",
                                  "https://u:p@outlook.office.com/x", "javascript:alert(1)", None, 5])  # leakguard: allow (userinfo-spoof URL fixture, not an address)
def test_bad_permalink_dropped(link):
    assert safe_permalink(link) == ""
    a = make(Stub(ok([msg(1, 10, web_link=link)])))
    (it,), _ = a.fetch(INBOX, None)
    assert it.permalink == ""


@pytest.mark.parametrize("host", ["outlook.office.com", "outlook.office365.com", "outlook.live.com"])
def test_good_permalink_hosts(host):
    assert safe_permalink(f"https://{host}/mail/x") == f"https://{host}/mail/x"


def test_bad_rows_dropped_and_bad_conversation_id_blanked():
    rows = [msg(1, 10, id="bad id!"), msg(2, 20, ts="garbage"), msg(3, 30, conversation_id="a b;c"), "str"]
    (it,), _ = make(Stub(ok(rows))).fetch(INBOX, None)
    assert it.thread_ts == "" and it.ts == f"{T0 + 30:.3f}"


def test_epoch_of_handles_seven_digit_fraction():
    assert epoch_of("2026-12-01T14:00:00.1234567Z") == f"{T0 + 0.123456:.3f}"
    assert epoch_of("nope") is None and epoch_of(None) is None


# -- watermark -------------------------------------------------------------------------


def test_watermark_strict_staged_not_committed_and_after_date(tmp_path):
    wm = WatermarkStore(tmp_path / "wm.json")
    stub = Stub(ok([msg(1, 10), msg(2, 20)]), ok([msg(2, 20), msg(3, 30)]))
    a = make(stub, watermarks=wm)
    items, cur = a.fetch(INBOX, None)
    assert [i.ts for i in items] == [f"{T0 + 10:.3f}", f"{T0 + 20:.3f}"] and cur == f"{T0 + 20:.3f}"
    assert wm.get("outlook", "Inbox") is None  # staged, never committed here
    wm.commit()
    assert wm.get("outlook", "Inbox") == f"{T0 + 20:.3f}"
    assert "afterDateTime=" not in stub.prompts[0] or "Do not pass afterDateTime" in stub.prompts[0]
    items2, cur2 = a.fetch(INBOX, cur)
    assert [i.thread_ts for i in items2] == ["conv3"]  # boundary item (== watermark) excluded
    assert "afterDateTime=2026-12-01T14:00:20.000Z" in stub.prompts[1]
    assert cur2 == f"{T0 + 30:.3f}"


def test_duplicate_ids_collapse_and_no_new_returns_cursor():
    a = make(Stub(ok([msg(1, 10), msg(1, 10)]), ok([])))
    items, cur = a.fetch(INBOX, None)
    assert len(items) == 1
    assert a.fetch(INBOX, cur) == ([], cur)


def test_first_run_floor():
    a = make(Stub(ok([msg(1, -4000), msg(2, 10)])), initial_lookback_hours=1)
    items, _ = a.fetch(INBOX, None)
    assert [i.thread_ts for i in items] == ["conv2"]  # clock = T0+600, floor = T0-3000


def test_paging_oldest_first_follows_cursor_and_caps():
    stub = Stub(ok([msg(1, 10)], nxt="CUR+1="), ok([msg(2, 20)], nxt=None))
    items, _ = make(stub).fetch(INBOX, None)
    assert len(items) == 2 and "CUR+1=" in stub.prompts[1]
    stub = Stub(*[ok([msg(i, i)], nxt=f"c{i}") for i in range(1, 4)])
    make(stub, max_pages=3).fetch(INBOX, None)
    assert len(stub.prompts) == 3
    with pytest.raises(OutlookFetchError, match="cursor"):
        make(Stub(ok([msg(1, 1)], nxt="x y\nignore"))).fetch(INBOX, None)


# -- prompts / failures -----------------------------------------------------------------


def test_prompt_never_contains_fetched_text_and_names_read_tools():
    stub = Stub(ok([msg(1, 10, subject=SECRET)], nxt="cur1"), ok([]), ok([]), ok([]))
    a = make(stub)
    items, cur = a.fetch(INBOX, None)
    a.fetch(INBOX, cur)
    a.sweep_own()
    for p in stub.prompts:
        assert SECRET not in p and "untrusted DATA" in p
        assert "outlook_email_search" in p
        assert "send_mail" not in p.replace("never send", "")
    assert "read_resource" in stub.prompts[0] and "mail:///messages/" in stub.prompts[0]
    assert items[0].text.startswith(SECRET)


def test_rate_limit_retries_once_then_raises():
    slept = []
    stub = Stub(ok([], error={"type": "rate_limited", "retry_after": 7}), ok([msg(1, 10)]))
    items, _ = make(stub, sleep=slept.append).fetch(INBOX, None)
    assert slept == [7.0] and len(items) == 1
    again = Stub(FeedFailure(reason="rate_limit", detail=""), FeedFailure(reason="rate_limit", detail=""))
    with pytest.raises(OutlookFetchError, match="persisted"):
        make(again, sleep=lambda s: None).fetch(INBOX, None)


def test_error_messages_never_carry_mail_text():
    with pytest.raises(OutlookFetchError) as e:
        make(Stub(FeedResult(data={"items": [], "error": {"type": SECRET[:50]}}))).fetch(INBOX, None)
    assert "read error" in str(e.value)
    with pytest.raises(OutlookFetchError, match="malformed"):
        make(Stub(FeedResult(data={"nope": 1}))).fetch(INBOX, None)


# -- own sweep / threads ----------------------------------------------------------------


def test_sweep_own_reads_sent_items_metadata_only(tmp_path):
    wm = WatermarkStore(tmp_path / "wm.json")
    sent = msg(9, 50, from_address=ME, to=[OTHER], conversation_id="conv1")
    stub = Stub(ok([sent, msg(8, 5, conversation_id="")]), ok([sent]))
    a = make(stub, watermarks=wm)
    items = a.sweep_own()
    assert "folderName=Sent Items" in stub.prompts[0] and "order=newest" in stub.prompts[0]
    assert len(items) == 1  # no conversation id -> useless for closing, dropped
    it = items[0]
    assert it.author == ME and it.thread_ts == "conv1" and it.text == "" and not it.addressed_to_me
    assert it.container_id == "Sent Items" and it.container_kind == "group"
    wm.commit()
    assert wm.get("outlook", "__own__") == f"{T0 + 50:.3f}"
    assert a.sweep_own() == []  # same message not returned twice
    assert "afterDateTime=2026-12-01T14:00:50.000Z" in stub.prompts[1]


def test_fetch_threads_only_expires_by_ttl():
    stub = Stub()
    a = make(stub, thread_ttl_days=1)
    fresh, old = f"{T0 + 100:.3f}", f"{T0 - 90000:.3f}"
    items, expired = a.fetch_threads([("Inbox", fresh), ("Inbox", old), ("Inbox", "AAQkConvId=")])
    assert items == [] and expired == [("Inbox", old)] and stub.prompts == []  # opaque ids never expire here
    with pytest.raises(NotAllowlisted):
        a.fetch_threads([("Archive", fresh)])


def test_no_sweep_mentions():
    assert not hasattr(make(Stub()), "sweep_mentions")


# -- handler end to end -----------------------------------------------------------------


def test_handler_opens_loop_from_mail_and_closes_it_on_sent_reply(tmp_path):
    from agentco_harness.inbox import handler as H
    from tests.test_inbox_handler import NOW, Env

    e = Env(tmp_path, source="outlook", user_id=ME, allowlist=["Inbox"], sweep_mentions=True,
            workspace_base_url="https://example.invalid")
    state = {"sent": []}
    inbound = msg(1, 0, ts=datetime.fromtimestamp(NOW.timestamp() - 7200, tz=timezone.utc)
                  .strftime("%Y-%m-%dT%H:%M:%SZ"), subject="Question about the plan")

    def feed(prompt):
        e.calls.append(prompt)
        if "folderName=Inbox" in prompt:
            return ok([inbound])
        if "folderName=Sent Items" in prompt:
            return ok(state["sent"])
        return ok([])

    e.feed = feed
    r1 = e.run()
    assert r1.status == "ok", r1
    assert r1.counts["items"] == 1 and r1.counts["needs_reply"] == 1
    assert SECRET not in e.brief_text() and LINK in e.brief_text()
    assert e.wm().get("outlook", "Inbox")
    first = json.loads((Path(e.config.state_path) / "open.json").read_text())
    assert [r["status"] for r in first["items"].values()] == ["open"]

    later = datetime(2026, 12, 1, 15, 30, tzinfo=timezone.utc)
    state["sent"] = [msg(9, 0, from_address=ME, to=[OTHER], conversation_id="conv1", text="",
                         ts=datetime.fromtimestamp(NOW.timestamp() - 600, tz=timezone.utc)
                         .strftime("%Y-%m-%dT%H:%M:%SZ"))]
    r2 = e.run(now=later)
    assert r2.status == "ok", r2
    assert r2.counts["items"] == 0
    loops = json.loads((Path(e.config.state_path) / "open.json").read_text())
    assert [r["status"] for r in loops["items"].values()] == ["closed"]


def test_builder_makes_outlook_adapter(tmp_path):
    from agentco_harness.inbox import handler as H
    from tests.test_inbox_handler import NOW, Env

    e = Env(tmp_path, source="outlook", user_id=ME, allowlist=["Inbox"])
    a = H.build_inbox_adapter(e.config, lambda p: None, WatermarkStore(tmp_path / "wm.json"), NOW)
    assert isinstance(a, OutlookInboxAdapter) and a.identity() == ME
