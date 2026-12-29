"""The retention filter works line by line: it drops what quotes a source, keeps the
rest, and never empties a section the record already had."""

from __future__ import annotations

import pytest

from agentco_harness.ext import topic_memory

from .topic_fixtures import NOW, THREAD_TEXT, Node  # noqa: F401

OLD = """## Owner notes

## State
- Terms are still being discussed with the supplier.

## Open actions
- Sam: Chase the countersignature

## Open questions
- Does the discount carry over?

## People

"""


@pytest.fixture
def node(tmp_path):
    node = Node(tmp_path)
    node.entry(1)
    node.reader.texts = [("U1", THREAD_TEXT)]
    node.hub.item["body"] = OLD
    return node


def _answer(state, actions=(), questions=()):
    return {"state": state, "open_questions": list(questions),
            "open_actions": [{"owner": "Sam", "what": w, "since": ""} for w in actions]}


def _section(body, name):
    return body.split(f"## {name}\n")[1].split("\n## ")[0].strip()


def test_only_the_quoting_sentence_and_bullets_are_dropped(node):
    node.model.answer = _answer(f"Talks moved on. Sam wrote that {THREAD_TEXT}. A price is open.",
                                actions=[THREAD_TEXT, "File the form"], questions=[THREAD_TEXT, "Who signs?"])
    result = node.update()
    body = node.body()
    assert _section(body, "State") == "- Talks moved on. A price is open."
    assert _section(body, "Open actions") == "- Sam: File the form"
    assert _section(body, "Open questions") == "- Who signs?"
    assert result.withheld == 3 and not result.state_kept_previous
    assert result.to_dict()["withheld"] == 3 and "state_kept_previous" not in result.to_dict()
    assert topic_memory.WITHHELD not in body


def test_a_copy_split_over_two_sentences_is_still_caught(node):
    words = THREAD_TEXT.split()
    node.model.answer = _answer(f"{' '.join(words[:5])}. {' '.join(words[5:10])}.")
    result = node.update()
    assert result.withheld == 1
    assert _section(node.body(), "State") == f"- {' '.join(words[:5])}."


def test_a_section_that_would_be_emptied_keeps_its_previous_text(node):
    node.model.answer = _answer(THREAD_TEXT, actions=[THREAD_TEXT], questions=[THREAD_TEXT])
    result = node.update()
    body = node.body()
    for name in ("State", "Open actions", "Open questions"):
        assert _section(body, name) == _section(OLD, name)
    assert result.to_dict()["state_kept_previous"] is True
    assert result.open_actions_kept_previous and result.open_questions_kept_previous


def test_resolved_actions_are_still_cleared(node):
    node.model.answer = _answer("All signed.")
    result = node.update()
    assert _section(node.body(), "Open actions") in ("", "-")
    assert not result.open_actions_kept_previous


def test_an_old_placeholder_is_not_carried(node):
    node.hub.item["body"] = OLD.replace("- Terms are still being discussed with the supplier.",
                                        f"- {topic_memory.WITHHELD}")
    node.model.answer = _answer(THREAD_TEXT)
    result = node.update()
    assert topic_memory.WITHHELD not in node.body() and not result.state_kept_previous


def test_the_records_own_words_are_not_treated_as_a_source(node):
    node.model.answer = _answer("Terms are still being discussed with the supplier.")
    result = node.update()
    assert result.withheld == 0
    assert _section(node.body(), "State") == "- Terms are still being discussed with the supplier."
