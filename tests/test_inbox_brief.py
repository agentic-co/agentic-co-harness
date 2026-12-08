from datetime import datetime, timezone

import pytest

from agentco_harness.inbox.brief import (
    BriefEntry,
    BriefWriter,
    VerbatimLeakError,
    shares_verbatim_span,
)

NOW = datetime(2026, 3, 4, 10, 30, tzinfo=timezone.utc)
TS = str(NOW.timestamp() - 7200)


def entry(key="k1", label="needs_reply", floor=False, retention="strict",
          summary="asks whether the report is ready", **kw):
    return BriefEntry(item_key=key, label=label, reason="r", floor=floor, source="src",
                      container="C1", container_kind="dm", author="alex", ts=TS,
                      permalink="https://example.test/p/1", retention=retention,
                      summary=summary, **kw)


def writer(tmp_path):
    return BriefWriter(tmp_path, clock=lambda: NOW)


def test_heartbeat_on_empty_run(tmp_path):
    p = writer(tmp_path).write_run([], containers_checked=4)
    text = p.read_text()
    assert p.name == "brief-2026-03-04.md"
    assert "Heartbeat: 10:30 UTC, 4 containers checked, 0 items" in text
    assert "Needs your reply" not in text


def test_sections_and_appending(tmp_path):
    w = writer(tmp_path)
    w.write_run([entry()], 2)
    p = w.write_run(
        [entry("k2", "fyi", floor=True, addressed=True), entry("k3", "knowledge"), entry("k4", "unclassified")], 3
    )
    text = p.read_text()
    assert text.count("Heartbeat:") == 2
    for h in ("### Needs your reply", "### Missed", "### Knowledge notes",
              "### Unclassified — check manually"):
        assert h in text
    assert "2h old" in text and "https://example.test/p/1" in text


def test_failure_notice_is_loud(tmp_path):
    p = writer(tmp_path).write_failure("auth expired", containers_checked=0)
    text = p.read_text()
    assert "FEED FAILED: auth expired" in text
    assert "NOT checked" in text
    assert "FAILED" in text.splitlines()[-2]


def test_verbatim_summary_rejected_and_nothing_written(tmp_path):
    src = "please send me the quarterly numbers before the board meeting tomorrow morning thanks"
    bad = "he says: send me the quarterly numbers before the board meeting tomorrow"
    w = writer(tmp_path)
    with pytest.raises(VerbatimLeakError):
        w.write_run([entry(summary=bad)], 1, source_texts={"k1": src})
    assert not list(tmp_path.glob("*.md"))


def test_paraphrase_accepted_and_seven_word_overlap_ok():
    src = "one two three four five six seven eight nine"
    assert shares_verbatim_span("one two three four five six seven eight", src)
    assert not shares_verbatim_span("one two three four five six seven nope", src)


def test_strict_entries_never_contain_quotes(tmp_path):
    p = writer(tmp_path).write_run([entry(summary='says "ship it" now')], 1)
    assert '"' not in p.read_text().split("### Needs")[1].split("Heartbeat")[0]


def test_sentinel_source_text_never_written(tmp_path):
    sentinel = "ZZSENTINELZZ alpha bravo charlie delta echo foxtrot golf hotel india"
    w = writer(tmp_path)
    w.write_run([entry(summary="wants a status update")], 1, source_texts={"k1": sentinel})
    w.write_failure("boom")
    for f in tmp_path.rglob("*"):
        if f.is_file():
            assert "ZZSENTINELZZ" not in f.read_text()
            assert "alpha bravo" not in f.read_text()
