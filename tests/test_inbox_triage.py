"""Inbox triage: recall floor, labeller hardening, egress, and no-text results."""

from __future__ import annotations

import json
import random
from dataclasses import asdict
from pathlib import Path

import pytest

from agentco_harness.egress import EgressDenied, Route
from agentco_harness.inbox.model import InboxItem
from agentco_harness.inbox.triage import (
    LABELLER_FAILED,
    TriageConfig,
    TriageResult,
    floor_reason,
    item_key,
    sample_noise,
    triage,
)

FIXTURE = Path(__file__).parent / "fixtures" / "inbox_triage" / "labelled_set.json"
ROUTES = {
    "NATIVE": Route("NATIVE", "anthropic", "m", "RESTRICTED", "RESTRICTED", True),
    "TEMPER": Route("TEMPER", "zai", "m", "PUBLIC", "PUBLIC", True),
}


def _load():
    data = json.loads(FIXTURE.read_text())
    cfg = TriageConfig(
        me=data["config"]["me"],
        keywords=tuple(data["config"]["keywords"]),
        tracked_threads=frozenset(data["config"]["tracked_threads"]),
        batch_size=7,
    )
    items, truth = [], {}
    for r in data["items"]:
        it = InboxItem(
            source="src", container_id=r["container_id"], container_kind=r["container_kind"],
            author=r["author"], ts=f"{r['id']}.0", permalink=f"https://x.test/p/{r['id']}",
            addressed_to_me=r["addressed_to_me"], text=r["text"],
        )
        items.append(it)
        truth[item_key(it)] = r["truth"]
    return items, cfg, truth


def mediocre(batch):
    """Deliberately weak: only '?' means reply, so statements become noise."""
    out = []
    for b in batch:
        t = b["text"]
        if "?" in t:
            label = "needs_reply"
        elif "FYI" in t:
            label = "fyi"
        elif t.startswith("TIL") or "doc" in t.lower() or "write-up" in t.lower():
            label = "knowledge"
        else:
            label = "noise"
        out.append({"key": b["key"], "label": label, "reason": "r"})
    return out


def run(labeller, items=None, cfg=None):
    i, c, _ = _load()
    return triage(items or i, cfg or c, labeller, agent="claude", routes=ROUTES)


def test_fixture_size_and_recall():
    items, cfg, truth = _load()
    assert len(items) >= 40
    res = triage(items, cfg, mediocre, agent="claude", routes=ROUTES)
    need = [k for k, v in truth.items() if v == "needs_reply"]
    got = sum(1 for r in res if truth[r.item_key] == "needs_reply" and r.label == "needs_reply")
    recall = got / len(need)
    print(f"needs_reply recall={recall:.3f} ({got}/{len(need)})")
    assert recall >= 0.95


def test_mediocre_labeller_alone_would_fail_recall():
    items, cfg, truth = _load()
    lab = {b["key"]: b["label"] for b in mediocre(
        [{"key": item_key(i), "text": i.text} for i in items])}
    need = [k for k, v in truth.items() if v == "needs_reply"]
    assert sum(lab[k] == "needs_reply" for k in need) / len(need) < 0.95


def _floor_keys(items, cfg):
    return {item_key(i) for i in items if floor_reason(i, cfg)}


@pytest.mark.parametrize("mode", ["garbage", "raise", "all_noise", "not_list", "unknown_label"])
def test_floor_survives_bad_labeller(mode):
    items, cfg, _ = _load()

    def bad(batch):
        if mode == "raise":
            raise RuntimeError("boom")
        if mode == "garbage":
            return [{"nope": 1}, "x", None]
        if mode == "not_list":
            return "noise"
        label = "noise" if mode == "all_noise" else "urgent!!"
        return [{"key": b["key"], "label": label, "reason": ""} for b in batch]

    res = run(bad, items, cfg)
    floors = _floor_keys(items, cfg)
    assert len(res) == len(items)
    for r in res:
        assert r.floor == (r.item_key in floors)
        if r.floor:
            assert r.label != "noise"
        if mode in ("garbage", "raise", "not_list"):
            assert r.label == "unclassified" and r.reason == LABELLER_FAILED
        if mode == "all_noise" and r.floor:
            assert r.label == "needs_reply"
        if mode == "unknown_label" and r.floor:
            assert r.label in ("needs_reply", "unclassified")
        if not r.floor:
            assert r.label != "noise" or mode == "all_noise"


def test_missing_verdict_falls_back_by_floor_kind():
    items, cfg, _ = _load()

    def first_only(batch):  # verdict for one item per batch; the rest are missing
        return [{"key": batch[0]["key"], "label": "fyi", "reason": ""}]

    res = {r.item_key: r for r in run(first_only, items, cfg)}
    for idx, i in enumerate(items):
        if idx % cfg.batch_size == 0:
            continue
        r, fr = res[item_key(i)], floor_reason(i, cfg)
        if fr in ("dm", "mention"):
            assert r.label == "needs_reply"
        else:
            assert r.label == "unclassified"


def test_no_floor_item_is_ever_noise_with_mediocre():
    items, cfg, _ = _load()
    for r in run(mediocre, items, cfg):
        assert not (r.floor and r.label == "noise")


def test_floor_rules():
    cfg = TriageConfig(me="ME", keywords=("Approve",), tracked_threads=frozenset({"T"}))

    def mk(**kw):
        base = dict(source="s", container_id="c", container_kind="channel",
                    author="O", ts="1", text="hello")
        base.update(kw)
        return InboxItem(**base)

    assert floor_reason(mk(container_kind="dm"), cfg) == "dm"
    assert floor_reason(mk(container_kind="dm", author="ME"), cfg) is None
    assert floor_reason(mk(addressed_to_me=True), cfg) == "mention"
    assert floor_reason(mk(container_kind="thread", container_id="T"), cfg) == "tracked_thread"
    assert floor_reason(mk(container_kind="thread", container_id="U"), cfg) is None
    assert floor_reason(mk(text="please APPROVE it"), cfg) == "keyword"
    assert floor_reason(mk(text="approvals pending"), cfg) is None  # whole word only
    assert floor_reason(mk(text="disapprove"), cfg) is None


def test_egress_refuses_non_claude_route_and_does_not_call_labeller():
    items, cfg, _ = _load()
    called = []
    with pytest.raises(EgressDenied):
        triage(items, cfg, lambda b: called.append(1) or [], agent="zai", routes=ROUTES)
    assert not called
    with pytest.raises(EgressDenied):  # undeclared agent also refused
        triage(items, cfg, mediocre, agent="nobody", routes=ROUTES)


def test_egress_uses_confidential_class():
    items, cfg, _ = _load()
    routes = dict(ROUTES)
    routes["NATIVE"] = Route("NATIVE", "a", "m", "CONFIDENTIAL", "CONFIDENTIAL", True)
    assert triage(items[:2], cfg, mediocre, agent="claude", routes=routes)
    routes["NATIVE"] = Route("NATIVE", "a", "m", "INTERNAL", "INTERNAL", True)
    with pytest.raises(EgressDenied):
        triage(items[:2], cfg, mediocre, agent="claude", routes=routes)


def test_results_never_contain_item_text():
    sentinel = "ZXQ-SENTINEL-9917"
    items = [
        InboxItem(source="s", container_id="c1", container_kind="dm", author="O", ts="1",
                  permalink="https://x.test/1", text=f"please reply {sentinel}"),
        InboxItem(source="s", container_id="c2", container_kind="channel", author="O", ts="2",
                  permalink="https://x.test/2", text=f"chatter {sentinel}"),
    ]
    cfg = TriageConfig(me="ME")
    res = triage(items, cfg, mediocre, agent="claude", routes=ROUTES)
    blob = json.dumps([asdict(r) for r in res]) + repr(res) + "".join(r.item_key for r in res)
    assert sentinel not in blob


def test_batching_splits_large_input():
    items, cfg, _ = _load()
    sizes = []

    def spy(batch):
        sizes.append(len(batch))
        return mediocre(batch)

    res = triage(items, TriageConfig(me=cfg.me, keywords=cfg.keywords,
                 tracked_threads=cfg.tracked_threads, batch_size=10), spy,
                 agent="claude", routes=ROUTES)
    assert len(res) == len(items)
    assert max(sizes) == 10 and len(sizes) == -(-len(items) // 10)


def test_one_failed_batch_does_not_poison_others():
    items, cfg, _ = _load()
    n = {"c": 0}

    def flaky(batch):
        n["c"] += 1
        if n["c"] == 1:
            raise RuntimeError("x")
        return mediocre(batch)

    res = run(flaky, items, cfg)
    assert all(r.reason == LABELLER_FAILED for r in res[:7])
    assert any(r.reason != LABELLER_FAILED for r in res[7:])


def test_sample_noise_permalink_and_verdict_only():
    res = [TriageResult(f"k{i}", "noise", "r", False, f"https://x.test/{i}") for i in range(30)]
    res.append(TriageResult("kx", "fyi", "r", False, "https://x.test/fyi"))
    s = sample_noise(res, n=10, rng=random.Random(1))
    assert len(s) == 10 and len({d["permalink"] for d in s}) == 10
    assert all(set(d) == {"permalink", "verdict"} and d["verdict"] == "noise" for d in s)
    assert sample_noise(res[:3], n=10) and len(sample_noise(res[:3], n=10)) == 3


def test_item_key_from_metadata_only():
    a = InboxItem(source="s", container_id="c", container_kind="dm", author="o", ts="1", text="A")
    b = InboxItem(source="s", container_id="c", container_kind="dm", author="o", ts="1", text="B")
    assert item_key(a) == item_key(b)
