"""Meeting input, and what may be written. Every name is fabricated."""

from __future__ import annotations

import builtins
import json
from pathlib import Path

from agentco_harness import topics
from agentco_harness.ext import topic_memory
from agentco_harness.inbox.brief import shares_verbatim_span
from tests.topic_fixtures import THREAD_TEXT, Node

MEETING_TEXT = "the supplier will raise the seat price by nine percent at the next renewal date"
SHORT = "keep this strictly between us"


def test_only_the_node_folder_is_read_and_late_summary_retried(tmp_path, monkeypatch):
    node = Node(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "meeting.json").write_text(json.dumps({"title": "Vendor Alpha elsewhere"}))
    (outside / "summary.json").write_text(json.dumps({"summary": "Vendor Alpha secret"}))
    (node.meetings / "linked-folder").symlink_to(outside, target_is_directory=True)
    half = node.meeting("linked-file")
    (half / "summary.json").symlink_to(outside / "summary.json")
    late = node.meeting("late")
    node.meeting("other", title="Staff lunch", summary="sandwiches")

    opened: list[Path] = []
    real_read, real_open = Path.read_text, builtins.open

    def read_text(self, *a, **kw):
        opened.append(self.resolve())
        return real_read(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", read_text)
    assert [m.title for m in topics.read_meetings(node.meetings)] == ["Staff lunch"]
    assert not [p for p in opened if outside.resolve() in p.parents]
    monkeypatch.setattr(Path, "read_text", real_read)
    assert builtins.open is real_open

    assert node.update().status == "nothing_new"
    (late / "summary.json").write_text(json.dumps({"sections": {"notes": MEETING_TEXT + ", Vendor Alpha"}}))
    result = node.update()
    assert (result.status, result.inputs) == ("pushed", 1)
    assert "meeting:late" in node.body() and "secret" not in node.body()


def test_no_verbatim_span_or_strict_text_in_the_record_or_on_disk(tmp_path):
    node = Node(tmp_path)
    node.entry(1)
    node.meeting("review", summary=MEETING_TEXT)
    node.reader.texts = [("U1", THREAD_TEXT), ("U2", SHORT)]
    node.model.answer = {
        "state": f"Sam said {THREAD_TEXT}",
        "open_actions": [{"owner": "Sam", "what": MEETING_TEXT, "since": ""}],
        "open_questions": [f"Is it true: {SHORT}?"]}
    result = node.update()
    assert (result.status, result.withheld) == ("pushed", 3)
    for text in (node.body(), node.disk_text()):
        assert not shares_verbatim_span(text, THREAD_TEXT)
        assert not shares_verbatim_span(text, MEETING_TEXT)
        assert SHORT not in text
    assert topic_memory.WITHHELD not in node.body()
