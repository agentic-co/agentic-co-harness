"""An owner's answer on an owed reply becomes its draft. Fabricated data, fake feed and model."""

from __future__ import annotations

import json

import pytest

from agentco_harness import owed
from agentco_harness.ext import work_pickup

from .test_owed import DRAFT_TOOL, DRAFTING, Node, _ok, _placing, _backend, fake  # noqa: F401

PICKUP = "  work_pickup: {enabled: true}\n"
ASK = "ask them to include me in the meeting, and send it"


def _never(prompt):
    raise AssertionError("an owed-reply answer is not sorted by the model")


def _setup(tmp_path, *, placing=True, drafting=DRAFTING):
    node = _placing(tmp_path, drafting=drafting) if placing else Node(tmp_path, drafting=drafting)
    node.cfg.write_text(node.cfg.read_text() + PICKUP)
    node.loop()
    _ok(node.run("owed", "run"))
    return node, node.items()[0].id


def _answer(node, ref, text):
    _ok(node.run("work", "answer", ref, text))


def _pickup(node, **kw):
    return work_pickup.run(node.config, model=kw.pop("model", _never), **kw)[0]


def _agent_answers(node, ref):
    return [a["text"] for a in node.beads.get(ref).metadata["work_answers"]
            if a["text"].startswith(work_pickup.AGENT_ANSWER)]


def _draft_runs(node):
    return [t for t in node.beads.list() if t.parent_id is None and t.title.startswith(owed.DRAFT_TITLE)]


def test_the_answer_is_the_instruction_and_the_placed_draft_is_written_back(tmp_path, fake):
    node, ref = _setup(tmp_path)
    fake.placement = {"placed": True, "link": "https://acme.example/drafts/7", "detail": "saved"}
    fake.answer["draft"] = "Could you add me to the meeting?"
    _answer(node, ref, ASK)
    said = _pickup(node)
    assert said[-1] == f"{ref}: draft placed"
    prompt = fake.prompts[-1]
    instruction, material = prompt.split("## Material")
    assert "## What the person told you to write" in instruction and ASK in instruction
    assert ASK not in material
    assert len(fake.placements) == 1
    (result,) = _agent_answers(node, ref)
    assert result == ("[agent result] Draft saved unsent in chat draft: https://acme.example/drafts/7"
                      "\n\nCould you add me to the meeting?")
    state = node.beads.get(ref).metadata["work_pickup"]
    assert state["class"] == "draft" and state["at"] and state["seen"]
    assert (state["draft"]["status"], state["draft"]["link"]) == ("placed", "https://acme.example/drafts/7")
    assert not [t for t in node.beads.list() if t.assigned_agent not in (None, owed.BACKEND)]
    assert not node.beads.get(ref).status.value == "done"


def test_a_draft_that_is_not_placed_is_written_on_the_item(tmp_path, fake):
    node, ref = _setup(tmp_path, placing=False)
    _answer(node, ref, ASK)
    _pickup(node)
    (result,) = _agent_answers(node, ref)
    assert "Draft written, not placed (placement is not enabled on this node). Nothing was sent." in result
    assert result.endswith("It ships Friday.") and not fake.placements
    assert node.beads.get(ref).metadata["work_pickup"]["draft"]["status"] == "not_placed"


def test_a_rerun_does_nothing_and_a_new_answer_drafts_again(tmp_path, fake):
    node, ref = _setup(tmp_path)
    _answer(node, ref, "say yes")
    _pickup(node)
    before = len(fake.prompts)
    assert _pickup(node) == [] and len(fake.prompts) == before and len(_draft_runs(node)) == 1
    fake.answer["draft"] = "Yes. Monday works."
    _answer(node, ref, "shorter, and offer Monday")
    _pickup(node)
    assert len(_draft_runs(node)) == 2 and len(_agent_answers(node, ref)) == 2
    prompt = fake.prompts[-1]
    assert prompt.index("say yes") < prompt.index("shorter, and offer Monday")
    assert '"previous_draft": "It ships Friday."' in prompt and "[agent result]" not in prompt


def test_an_answer_replaces_a_run_still_open(tmp_path, fake):
    node, ref = _setup(tmp_path)
    stale = owed.request_draft(node.config, ref)
    _answer(node, ref, ASK)
    _pickup(node)
    assert node.beads.get(stale.id).status.value == "cancelled"
    assert ASK in fake.prompts[-1] and len(fake.prompts) == 1


@pytest.mark.parametrize("how,expect", [("needs_human", "only you know this. Missing: the date"),
                                        ("unreadable", "No draft:")])
def test_no_draft_is_said_so(tmp_path, fake, how, expect):
    node, ref = _setup(tmp_path)
    if how == "unreadable":
        fake.read_error = "claude run timed out"
    else:
        fake.answer = {"ask": "fact", "needs_human": True, "missing": "the date", "draft": "",
                       "evidence": [], "unverified": []}
    _answer(node, ref, ASK)
    _pickup(node)
    (result,) = _agent_answers(node, ref)
    assert expect in result and not fake.placements


def test_a_run_that_cannot_be_filed_is_tried_again(tmp_path, fake, monkeypatch):
    node, ref = _setup(tmp_path)
    _answer(node, ref, ASK)
    with monkeypatch.context() as m:
        m.setattr(owed, "file_run", lambda *a, **k: (_ for _ in ()).throw(owed.OwedError("no active ASOP")))
        assert _pickup(node) == [f"{ref}: draft, but not filed: no active ASOP"]
    assert node.beads.get(ref).metadata["work_pickup"]["draft"]["status"] == "not_filed"
    assert _pickup(node)[-1] == f"{ref}: draft placed"


def test_a_long_draft_fits_the_hubs_limit_and_the_clean_room_list_holds(tmp_path, fake):
    node, ref = _setup(tmp_path)
    fake.answer["draft"] = "word " * 700
    _answer(node, ref, "long one")
    _pickup(node)
    (result,) = _agent_answers(node, ref)
    assert len(result) == work_pickup.ANSWER_MAX and "cut; whole draft" in result

    (tmp_path / "clean-room.json").write_text(
        json.dumps({"schemaVersion": 1, "internal_names": ["Zephyrine"]}))
    fake.answer["draft"] = "The Zephyrine plan ships."
    _answer(node, ref, "again")
    _pickup(node)
    assert "Zephyrine" not in _agent_answers(node, ref)[-1]
    assert "Draft text kept on the node" in _agent_answers(node, ref)[-1]


def test_a_dry_run_drafts_nothing(tmp_path, fake):
    node, ref = _setup(tmp_path)
    _answer(node, ref, ASK)
    assert _pickup(node, dry_run=True) == [f"{ref}: draft, would draft the reply from your answer"]
    assert not fake.prompts and not _draft_runs(node) and "work_pickup" not in node.beads.get(ref).metadata


def test_with_drafting_off_the_answer_is_sorted_as_before(tmp_path, fake):
    node, ref = _setup(tmp_path, drafting="")
    _answer(node, ref, "Look into it")
    assert _pickup(node, model=lambda p: '{"class": "noted"}') == [f"{ref}: noted, nothing filed"]
    assert not fake.prompts and not _draft_runs(node)


def test_another_item_is_sorted_as_before(tmp_path, fake):
    node, _ = _setup(tmp_path)
    other = node.beads.create(title="Vendor Alpha renewal", description="Which plan?",
                              assigned_to="human:dana", source="work-cli").id
    _answer(node, other, ASK)
    assert _pickup(node) == [f"{other}: owner_only, nothing filed"]
    assert not fake.prompts and not _draft_runs(node)


@pytest.mark.parametrize("tool", ["mcp__mail__send_draft", "mcp__mail__draft_publish", "mcp__chat__schedule_draft"])
def test_a_tool_that_sends_a_draft_is_not_a_draft_tool(tmp_path, tool):
    with pytest.raises(owed.OwedError, match="sends a draft"):
        owed.check_placement_profile(str(tmp_path / "none.yaml"), tool)
    with pytest.raises(owed.OwedError, match="refused"):      # the real draft tool gets past the name check
        owed.check_placement_profile(str(tmp_path / "none.yaml"), DRAFT_TOOL)
