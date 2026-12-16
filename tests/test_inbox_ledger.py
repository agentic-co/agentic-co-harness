import json
from datetime import datetime, timedelta, timezone

from agentco_harness.inbox.brief import BriefEntry
from agentco_harness.inbox.ledger import OpenLoopLedger

T0 = datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


def entry(key="k1", label="needs_reply", ts="100.1"):
    return BriefEntry(key, label, "r", False, "src", "C1", "dm", "alex", ts, "https://x.test/1",
                      "strict", "asks for a status update")


def test_open_across_runs_and_age(tmp_path):
    c = Clock()
    OpenLoopLedger(tmp_path, c).add(entry())
    c.now = T0 + timedelta(hours=5)
    items = OpenLoopLedger(tmp_path, c).open_items()  # fresh instance: persisted
    assert [i.key for i in items] == ["k1"]
    assert items[0].age == timedelta(hours=5)


def test_readd_keeps_first_seen(tmp_path):
    c = Clock()
    led = OpenLoopLedger(tmp_path, c)
    led.add(entry())
    c.now = T0 + timedelta(days=2)
    led.add(entry())
    assert led.open_items()[0].first_seen == T0


def test_non_needs_reply_not_added(tmp_path):
    led = OpenLoopLedger(tmp_path, Clock())
    assert not led.add(entry(label="fyi"))
    assert led.open_items() == []


def test_clears_on_own_reply_only_matching_thread(tmp_path):
    led = OpenLoopLedger(tmp_path, Clock())
    led.add(entry("a", ts="1.0"))
    led.add(entry("b", ts="2.0"))
    assert led.observe_own_reply("C1", "1.0") == ["a"]
    assert [i.key for i in led.open_items()] == ["b"]
    assert led.observe_own_reply("C9", "2.0") == []


def test_dismiss_and_stays_closed_on_readd(tmp_path):
    led = OpenLoopLedger(tmp_path, Clock())
    led.add(entry())
    assert led.dismiss("k1")
    assert led.open_items() == []
    assert not led.dismiss("k1")
    led.add(entry())
    assert led.open_items() == []


def test_oldest_first(tmp_path):
    c = Clock()
    led = OpenLoopLedger(tmp_path, c)
    led.add(entry("new"))
    c.now = T0 - timedelta(days=1)
    led2 = OpenLoopLedger(tmp_path, c)
    led2.add(entry("old"))
    assert [i.key for i in led.open_items(T0 + timedelta(days=1))] == ["old", "new"]


def test_prunes_closed_after_retention_keeps_open(tmp_path):
    c = Clock()
    led = OpenLoopLedger(tmp_path, c, retention=timedelta(days=30))
    led.add(entry("gone"))
    led.add(entry("stay"))
    led.dismiss("gone")
    c.now = T0 + timedelta(days=31)
    led.add(entry("trigger"))  # any write prunes
    data = json.loads((tmp_path / "open.json").read_text())["items"]
    assert "gone" not in data and "stay" in data and "trigger" in data


def test_no_tmp_files_left_and_valid_json(tmp_path):
    led = OpenLoopLedger(tmp_path, Clock())
    led.add(entry())
    assert [p.name for p in tmp_path.iterdir()] == ["open.json"]
    json.loads((tmp_path / "open.json").read_text())
