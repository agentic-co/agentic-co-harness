"""Inbox core: watermark durability, text confidentiality, registry."""

import dataclasses
import json
import logging

import pytest

from agentco_harness.inbox import (
    Container,
    InboxItem,
    WatermarkStore,
    get_inbox_adapter,
    register_inbox_adapter,
)
from agentco_harness.inbox import registry as reg

SENTINEL = "SENTINEL-7f3a9c-do-not-persist"


class FakeAdapter:
    def __init__(self, n=5):
        self.msgs = [str(i) for i in range(1, n + 1)]

    def identity(self):
        return "me"

    def containers(self, allowlist):
        return [Container(id=c, kind="channel") for c in allowlist]

    def fetch(self, container, cursor):
        new = [m for m in self.msgs if cursor is None or int(m) > int(cursor)]
        items = [
            InboxItem(source="fake", container_id=container.id, container_kind=container.kind,
                      author="a", ts=m, text=f"{SENTINEL} {m}")
            for m in new
        ]
        return items, (new[-1] if new else cursor)


def poll(store, ad, thread=None):
    c = ad.containers(["c1"])[0]
    items, nxt = ad.fetch(c, store.get("fake", "c1", thread))
    store.stage("fake", "c1", nxt, thread)
    return [i.ts for i in items]


def test_crash_before_commit_rereads_then_commit_advances(tmp_path):
    path = tmp_path / "wm.json"
    ad = FakeAdapter()
    first = poll(WatermarkStore(path), ad)  # staged, never committed (crash)
    again = poll(WatermarkStore(path), ad)  # fresh process
    assert first == again == ["1", "2", "3", "4", "5"]
    s = WatermarkStore(path)
    poll(s, ad)
    s.commit()
    ad.msgs.append("6")
    assert poll(WatermarkStore(path), ad) == ["6"]


def test_staged_not_visible_until_commit(tmp_path):
    s = WatermarkStore(tmp_path / "wm.json")
    s.stage("fake", "c1", "9")
    assert s.get("fake", "c1") is None
    s.commit()
    assert s.get("fake", "c1") == "9"


def test_thread_cursors_independent(tmp_path):
    s = WatermarkStore(tmp_path / "wm.json")
    s.stage("fake", "c1", "10")
    s.stage("fake", "c1", "3", thread="t1")
    s.stage("fake", "c1", "7", thread="t2")
    s.commit()
    s = WatermarkStore(tmp_path / "wm.json")
    assert (s.get("fake", "c1"), s.get("fake", "c1", "t1"), s.get("fake", "c1", "t2")) == ("10", "3", "7")
    s.stage("fake", "c1", "11")
    s.commit()
    assert s.get("fake", "c1", "t1") == "3"
    assert s.get("fake", "other") is None


def test_text_never_reaches_disk_or_logs(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    store_dir = tmp_path / "store"
    store = WatermarkStore(store_dir / "wm.json")
    ad = FakeAdapter()
    items, nxt = ad.fetch(ad.containers(["c1"])[0], None)
    assert items[0].text.startswith(SENTINEL)  # in memory, readable
    for it in items:
        logging.getLogger("t").info("item %r %s", it, it)
        blob = [repr(it), str(it), json.dumps(it.to_record()),
                json.dumps(dataclasses.asdict(it)), str(hash(it))]
        (store_dir).mkdir(exist_ok=True)
        (store_dir / "records.jsonl").open("a").write(json.dumps(it.to_record()) + "\n")
        assert not any(SENTINEL in b for b in blob)
    store.stage("fake", "c1", nxt)
    store.commit()
    for f in store_dir.rglob("*"):
        if f.is_file():
            assert SENTINEL not in f.read_text()
    assert SENTINEL not in caplog.text
    assert "text" not in items[0].to_record()


def test_items_equal_ignoring_text():
    kw = dict(source="s", container_id="c", container_kind="dm", author="a", ts="1")
    assert InboxItem(**kw, text="x") == InboxItem(**kw, text="y")


def test_duplicate_adapter_registration_errors(monkeypatch):
    monkeypatch.setattr(reg, "_ADAPTERS", {})
    register_inbox_adapter("x", FakeAdapter)
    assert get_inbox_adapter("x") is FakeAdapter
    with pytest.raises(ValueError, match="already registered"):
        register_inbox_adapter("x", FakeAdapter)
    with pytest.raises(KeyError):
        get_inbox_adapter("nope")
