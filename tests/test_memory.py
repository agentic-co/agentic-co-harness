"""Revising and reading one shared memory item. Every name below is fabricated."""

from __future__ import annotations

import pytest

from agentco_harness import clean_room, memory
from agentco_harness.hub_client import HubClient, HubRefusal, HubUnreachable
from agentco_harness.outbox import CLASS_KNOWLEDGE, CLASS_WORK, OutboxRefused
from tests.test_memory_and_scope import ITEM, PROV, SECRET, box, make_plane, plane, store, written  # noqa: F401

CHANGE = {"item_id": "mem-1", "expected_version": 2}


def test_revise_pushes_knowledge_line_and_respects_gates(store):  # noqa: F811
    off = box(store, CLASS_WORK)
    with pytest.raises(OutboxRefused) as e:
        memory.revise(off, **CHANGE, body="new text")
    assert e.value.code == "outbox_class_disabled" and not off.path.exists()

    b = box(store, CLASS_WORK, CLASS_KNOWLEDGE)
    with pytest.raises(clean_room.CleanRoomRefused):
        memory.revise(b, **CHANGE, body="ask Orsolya Brannigan about it")
    assert not b.path.exists()

    with pytest.raises(memory.MemoryInvalid, match="20000"):
        memory.revise(b, **CHANGE, body="x" * 20_001)
    for bad in (dict(item_id="mem-1", expected_version=None, body="x"),
                dict(item_id="mem-1", expected_version=0, body="x"),
                dict(item_id="mem-1", expected_version=True, body="x"),
                dict(CHANGE),
                dict(CHANGE, title="t" * 201),
                dict(CHANGE, tags=["t"] * 21),
                dict(CHANGE, tags=["t" * 65]),
                dict(CHANGE, provenance={"kind": "run"}),
                dict(item_id="a/b", expected_version=1, body="x")):
        with pytest.raises(memory.MemoryInvalid):
            memory.revise(b, **bad)
    with pytest.raises(TypeError):
        memory.revise(b, item_id="mem-1", body="x")
    # The outbox holds the same line for a caller that skips `revise`.
    for bad_payload in ({"item_id": "mem-1", "body": "x"}, dict(CHANGE),
                        dict(CHANGE, body="x", author="someone"), dict(CHANGE, body="x", layer="public")):
        with pytest.raises(OutboxRefused):
            b.push("memory_revise", bad_payload)
    assert not b.path.exists()

    long_body = "x" * 9_000  # over the old 8 KiB cap
    memory.remember(b, **{**ITEM, "body": long_body})
    fields = {"title": "Retry twice", "body": long_body, "kind": "lesson", "tags": ["export"],
              "applies_to": {"asop_id": "s-1", "step": 1}, "provenance": PROV}
    memory.revise(b, **CHANGE, **fields)
    created, revised = written(b)
    assert created["payload"]["body"] == long_body
    assert revised["verb"] == "memory_revise"
    assert revised["payload"] == {**CHANGE, **fields}


def test_the_outbox_line_limit_is_named_when_bytes_exceed_it(store):  # noqa: F811
    b = box(store, CLASS_WORK, CLASS_KNOWLEDGE)
    with pytest.raises(OutboxRefused, match="outbox line limit"):
        memory.revise(b, **CHANGE, body="\u00e9" * 20_000)  # 20,000 characters, ~120,000 bytes
    assert not b.path.exists()


def test_memory_get_and_history_client(plane):  # noqa: F811
    p, client = plane
    assert memory.get(client, "mem-1")["version"] == 1
    assert memory.history(client, "mem-1")[0]["action"] == "create"
    assert [c[:2] for c in p.calls] == [("GET", "/memory/mem-1"), ("GET", "/memory/mem-1/history")]
    for read in (memory.get, memory.history):
        with pytest.raises(HubRefusal) as e:
            read(client, "mem-9")
        assert e.value.code == "not_found" and e.value.http_status == 404


def test_memory_reads_surface_an_unreachable_hub():
    _, url, srv = make_plane()
    srv.shutdown()
    srv.server_close()
    client = HubClient(url=url, actor="a", secret=SECRET)
    for read in (memory.get, memory.history):
        with pytest.raises(HubUnreachable):
            read(client, "mem-1")


def test_title_and_tag_limits_match_the_hubs(store):  # noqa: F811
    b = box(store, CLASS_WORK, CLASS_KNOWLEDGE)
    for over in (dict(title="t" * 201), dict(tags=["t"] * 21), dict(tags=["t" * 65])):
        with pytest.raises(memory.MemoryInvalid):
            memory.remember(b, **{**ITEM, **over})
        with pytest.raises(memory.MemoryInvalid):
            memory.revise(b, **CHANGE, **over)
    assert not b.path.exists()
    at_limit = dict(title="t" * 200, tags=["t" * 64] * 20)
    memory.remember(b, **{**ITEM, **at_limit})
    memory.revise(b, **CHANGE, **at_limit)
    assert [line["payload"]["title"] for line in written(b)] == ["t" * 200] * 2
