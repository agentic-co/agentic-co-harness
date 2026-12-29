"""`topics.yaml` and matching. Every name is fabricated."""

from __future__ import annotations

import pytest
import yaml

from agentco_harness import topics
from tests.topic_fixtures import TOPIC


def load(tmp_path, doc):
    path = tmp_path / "topics.yaml"
    path.write_text(yaml.safe_dump(doc))
    return topics.load_topics(path)


def test_topics_file_validation_and_matching(tmp_path):
    bad = [
        [], {"topics": "x"}, {"topics": [], "other": 1},
        {"topics": [{**TOPIC, "slug": "Vendor Alpha"}]},
        {"topics": [{**TOPIC, "item_id": "../x"}]},
        {"topics": [{**TOPIC, "match": {}}]},
        {"topics": [{**TOPIC, "match": {"channels": ["C1"]}}]},
        {"topics": [{**TOPIC, "match": {"terms": [""]}}]},
        {"topics": [{**TOPIC, "owner_notes": "x"}]},
        {"topics": [TOPIC, TOPIC]},
    ]
    for doc in bad:
        with pytest.raises(topics.TopicError):
            load(tmp_path, doc)
    with pytest.raises(topics.TopicError, match="does not exist"):
        topics.load_topics(tmp_path / "missing.yaml")

    (topic,) = load(tmp_path, {"topics": [{**TOPIC, "match": {
        "containers": ["C0ALPHA"], "ticket_keys": ["EXM-12"], "ticket_prefixes": ["ALPHA"],
        "terms": ["Vendor Alpha"]}}]})
    assert topic.matches_entry({"container": "C0ALPHA", "summary": "lunch"})
    assert topic.matches_entry({"container": "C9", "summary": "see exm-12 today"})
    assert topic.matches_entry({"container": "C9", "summary": "x", "permalink": "https://t.example/browse/ALPHA-7"})
    assert topic.matches_entry({"container": "C9", "summary": "vendor alpha called"})
    assert not topic.matches_entry({"container": "C9", "summary": "EXM-123 and Vendor Alphabet"})
    assert topic.tickets_in("alpha-3 then EXM-12, ALPHA-3") == ["ALPHA-3", "EXM-12"]
