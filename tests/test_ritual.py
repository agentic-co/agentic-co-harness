"""Company rituals (`agentic-co ritual`, `asops/company-rituals/`).

What would fail if this were dishonest: a window that opens at the wrong time; a source that
cannot be read being reported as "nothing to report"; a decision that gives the person no real
choice getting filed; a re-run filing the same item twice; a decision reaching the hub without
its summary and options (the ritual view would list it with nothing to decide on); a generic
procedure that names a company or reaches outside its own node.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from click.testing import CliRunner

from agentco_harness import ritual
from agentco_harness.cli import main
from agentco_harness.config import Config
from tests.test_hub_sync import SECRET, hub  # noqa: F401  (the fake hub fixture)

SP = ZoneInfo("America/Sao_Paulo")
ASOP_DIR = Path(__file__).resolve().parent.parent / "asops" / "company-rituals"


def _utc(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc)


# ------------------------------------------------------------------ the window

def test_each_ritual_covers_its_own_window():
    assert ritual.window_since("standup", "2026-12-15", SP) == _utc(2026, 12, 14, 22, 30)   # 19:30 -03
    assert ritual.window_since("standdown", "2026-12-15", SP) == _utc(2026, 12, 15, 7, 0)   # 04:00 -03
    # Friday 2026-12-18 16:30 -03 = 19:30Z, minus seven days
    assert ritual.window_since("weekly-retro", "2026-W51", SP) == _utc(2026, 12, 11, 19, 30)


@pytest.mark.parametrize("ritual_name,period", [("standup", "yesterday"), ("weekly-retro", "2026-12-15"),
                                                ("weekly-retro", "2026-W99")])
def test_a_period_that_does_not_fit_the_ritual_is_refused(ritual_name, period):
    with pytest.raises(ritual.RitualError):
        ritual.window_since(ritual_name, period, SP)


def test_the_default_period_is_the_local_day_or_iso_week():
    now = _utc(2026, 12, 15, 2, 0)   # 23:00 on the 14th in Sao Paulo
    assert ritual.default_period("standup", SP, now) == "2026-12-14"
    assert ritual.default_period("weekly-retro", SP, now) == "2026-W51"


# ------------------------------------------------------------------- gathering

def _config(tmp_path, extra=""):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"tasks_path: {tmp_path}/tasks.jsonl\n{extra}")
    return cfg


def test_gather_reports_every_source_and_never_drops_a_failed_one(tmp_path):
    (tmp_path / "brief").mkdir()
    (tmp_path / "brief" / "daily-1.md").write_text("two tickets are stuck")
    cfg = _config(tmp_path, """extension_settings:
  ritual:
    timezone: America/Sao_Paulo
    sources:
      - {name: work, kind: work}
      - {name: brief, kind: file, path: "brief/daily-*.md"}
      - {name: gone, kind: file, path: "nope/*.md"}
      - {name: tool, kind: command, argv: ["definitely-not-a-command-xyz"]}
      - {name: odd, kind: carrier-pigeon}
""")
    doc = ritual.gather(Config.load(str(cfg)), "standup", "2026-12-15")
    by = {s["name"]: s for s in doc["sources"]}
    assert set(by) == {"work", "brief", "gone", "tool", "odd"}
    assert by["work"]["status"] == "ok" and by["brief"]["status"] == "ok"
    assert "two tickets are stuck" in by["brief"]["text"]
    assert [by[n]["status"] for n in ("gone", "tool", "odd")] == ["unverified"] * 3
    assert ritual.check_context(doc) == []


def test_a_command_source_runs_without_a_shell(tmp_path):
    cfg = _config(tmp_path, """extension_settings:
  ritual:
    sources:
      - {name: echo, kind: command, argv: ["echo", "since={since}", ";", "touch", "pwned"]}
""")
    doc = ritual.gather(Config.load(str(cfg)), "standdown", "2026-12-15")
    assert doc["sources"][0]["status"] == "ok" and "pwned" in doc["sources"][0]["text"]
    assert not Path("pwned").exists()


def test_work_source_counts_open_done_and_stuck(tmp_path):
    from agentco_harness.beads import Beads, TaskStatus
    beads = Beads(tmp_path / "tasks.jsonl")
    beads.create(title="open for dana", description="d", assigned_to="human:dana", metadata={"work_kind": "decision"})
    t = beads.create(title="finished", description="d", assigned_to="human:dana")
    beads.report_result(t.id, t.lease_attempt, TaskStatus.DONE, result="ok")
    doc = ritual.gather(Config.load(str(_config(tmp_path))), "standdown", "2000-01-01")
    counts = doc["sources"][0]["counts"]
    assert counts["open"] == 1 and counts["done"] == 1


# ---------------------------------------------------------------- the proposals

def _decision(**kw):
    return {"title": "Renew the vendor?", "summary": "Contract ends Friday.",
            "options": [{"label": "Renew", "pros": ["no gap"], "cons": ["12 months"]},
                        {"label": "Let it lapse", "pros": ["saves money"], "cons": ["a gap"]}], **kw}


def _ctx(status="ok"):
    return {"ritual": "standup", "period": "2026-12-15",
            "sources": [{"name": "work", "kind": "work", "status": status, "detail": "x"}]}


def _doc(**kw):
    return {"ritual": "standup", "period": "2026-12-15", "decisions": [_decision()], "followups": [], **kw}


def test_a_sound_proposal_passes():
    assert ritual.check_proposals(_doc(), _ctx()) == []


def test_an_empty_proposal_is_a_valid_answer():
    assert ritual.check_proposals(_doc(decisions=[]), _ctx()) == []


@pytest.mark.parametrize("mutate,needle", [
    (lambda d: d["decisions"][0].pop("summary"), "no summary"),
    (lambda d: d["decisions"][0].update(options=d["decisions"][0]["options"][:1]), "at least two options"),
    (lambda d: d["decisions"][0]["options"][0].update(cons=[]), "pro and one con"),
    (lambda d: d["decisions"].append(_decision()), "repeats the title"),
    (lambda d: d["decisions"][0].update(summary="x" * 501), "over 500"),
    (lambda d: d.update(decisions=[_decision(title=f"d{i}") for i in range(8)]), "at most 7"),
    (lambda d: d.update(period="2026-12-14"), "same ritual and period"),
    (lambda d: d.update(followups=[{"body": "no title"}]), "no title"),
])
def test_a_decision_without_a_real_choice_is_refused(mutate, needle):
    doc = _doc()
    mutate(doc)
    assert any(needle in p for p in ritual.check_proposals(doc, _ctx())), needle


def test_a_source_that_was_not_read_must_be_named():
    assert any("source_notes" in p for p in ritual.check_proposals(_doc(), _ctx("unverified")))
    assert ritual.check_proposals(_doc(source_notes="work queue unreadable"), _ctx("unverified")) == []


# --------------------------------------------------------------------- filing

def _run_dir(tmp_path, doc=None, ctx=None):
    d = tmp_path / "ritual"
    d.mkdir(exist_ok=True)
    (d / "context.json").write_text(json.dumps(ctx or _ctx()))
    (d / "proposals.json").write_text(json.dumps(doc or _doc(followups=[{"title": "Send the invoice"}])))
    return d


def _invoke(cfg, *args):
    return CliRunner().invoke(main, ["--config", str(cfg), *args], catch_exceptions=False)


def test_dry_run_validates_and_writes_nothing(tmp_path):
    cfg = _config(tmp_path, "hub:\n  human: dana\n")
    d = _run_dir(tmp_path)
    out = _invoke(cfg, "ritual", "file", "--dir", str(d), "--dry-run")
    assert out.exit_code == 0 and "would file [decision] Renew the vendor?" in out.output
    assert "nothing written" in out.output
    assert not (d / "filed.json").exists() and not (tmp_path / "tasks.jsonl").exists()


def test_filing_twice_files_once(tmp_path):
    cfg = _config(tmp_path, "hub:\n  human: dana\n")
    d = _run_dir(tmp_path)
    for _ in range(2):
        assert _invoke(cfg, "ritual", "file", "--dir", str(d)).exit_code == 0
    from agentco_harness.beads import Beads
    items = [t for t in Beads(tmp_path / "tasks.jsonl").list() if t.assigned_to == "human:dana"]
    assert sorted(t.title for t in items) == ["Renew the vendor?", "Send the invoice"]
    dec = next(t for t in items if t.title.startswith("Renew"))
    assert dec.metadata["work_kind"] == "decision" and len(dec.metadata["work_options"]) == 2
    assert _invoke(cfg, "ritual", "check", "filed", "--dir", str(d)).exit_code == 0


def test_an_invalid_proposal_files_nothing(tmp_path):
    cfg = _config(tmp_path, "hub:\n  human: dana\n")
    bad = _doc()
    bad["decisions"][0]["options"] = bad["decisions"][0]["options"][:1]
    d = _run_dir(tmp_path, bad)
    out = CliRunner().invoke(main, ["--config", str(cfg), "ritual", "file", "--dir", str(d)])
    assert out.exit_code == 1 and not (tmp_path / "tasks.jsonl").exists()


def test_a_decision_reaches_the_hub_with_its_summary_options_and_kind(hub, tmp_path, monkeypatch):  # noqa: F811
    state, url = hub
    monkeypatch.setenv("AGENTCO_HUB_SECRET", SECRET)
    cfg = _config(tmp_path, f"hub:\n  url: {url}\n  actor: rt\n  human: dana\n")
    d = _run_dir(tmp_path)
    out = _invoke(cfg, "ritual", "file", "--dir", str(d), "--title-prefix", "[test] ")
    assert out.exit_code == 0, out.output
    by = {i["title"]: i for i in state.items.values()}
    dec = by["[test] Renew the vendor?"]
    assert dec["assigned_agent"] == "dana"
    assert dec["metadata"]["kind"] == "decision" and dec["metadata"]["work_kind"] == "decision"
    assert dec["metadata"]["summary"] == "Contract ends Friday."
    assert [o["label"] for o in dec["metadata"]["options"]] == ["Renew", "Let it lapse"]
    assert by["[test] Send the invoice"]["metadata"]["work_kind"] == "task"
    filed = json.loads((d / "filed.json").read_text())
    assert all(r["hub_item"] for r in filed["items"])
    # a re-run is a no-op on the hub too
    _invoke(cfg, "ritual", "file", "--dir", str(d), "--title-prefix", "[test] ")
    assert len(state.items) == 2


def test_work_new_carries_summary_and_options(hub, tmp_path, monkeypatch):  # noqa: F811
    state, url = hub
    monkeypatch.setenv("AGENTCO_HUB_SECRET", SECRET)
    cfg = _config(tmp_path, f"hub:\n  url: {url}\n  actor: rt\n  human: dana\n")
    out = _invoke(cfg, "work", "new", "Pick one", "--kind", "decision", "--summary", "two bids",
                  "--option", "A|cheap;fast|rough", "--option", "B|solid|dear", "--key", "k1")
    assert out.exit_code == 0, out.output
    (item,) = state.items.values()
    assert item["metadata"]["options"] == [{"label": "A", "pros": ["cheap", "fast"], "cons": ["rough"]},
                                           {"label": "B", "pros": ["solid"], "cons": ["dear"]}]
    _invoke(cfg, "work", "new", "Pick one", "--kind", "decision", "--key", "k1")
    assert len(state.items) == 1


# ----------------------------------------------------------- the ASOP files

@pytest.mark.parametrize("name", ["standup", "standdown", "weekly-retro"])
def test_the_asops_load_and_stay_generic(name, tmp_path):
    path = ASOP_DIR / f"company-{name}.yaml"
    cfg = _config(tmp_path)
    out = _invoke(cfg, "sop", "create", str(path), "--author", "t", "--id", f"company-{name}")
    assert out.exit_code == 0, out.output
    assert _invoke(cfg, "sop", "activate", f"company-{name}", "1").exit_code == 0
    text = path.read_text()
    # no machine path is baked into a generic definition; per-company names are
    # caught by leakguard's private denylist, which is the one place they may live
    assert not re.search(r"/Users/|/home/|\.local|[A-Za-z]:\\\\", text)
    # every gate is a deterministic check of this node's own run directory
    gates = re.findall(r"check: >-\n\s+(.*)", text)
    assert gates and all(g.startswith("agentic-co ritual check ") and "--dir ritual" in g for g in gates)


def test_the_proposals_gate_is_what_stops_a_stale_file_from_a_previous_run(tmp_path):
    cfg = _config(tmp_path)
    d = _run_dir(tmp_path, _doc(period="2026-12-14"))
    out = CliRunner().invoke(main, ["--config", str(cfg), "ritual", "check", "proposals", "--dir", str(d)])
    assert out.exit_code == 1 and "same ritual and period" in out.output


def test_ritual_run_files_the_period_once(tmp_path):
    cfg = _config(tmp_path)
    for name in ("standup", "weekly-retro"):
        path = ASOP_DIR / f"company-{name}.yaml"
        assert _invoke(cfg, "sop", "create", str(path), "--author", "t", "--id", f"company-{name}").exit_code == 0
        assert _invoke(cfg, "sop", "activate", f"company-{name}", "1").exit_code == 0
    first = _invoke(cfg, "ritual", "run", "standup", "--period", "2026-12-15")
    assert first.exit_code == 0 and "filed run" in first.output
    again = _invoke(cfg, "ritual", "run", "standup", "--period", "2026-12-15")
    assert "already filed" in again.output
    from agentco_harness.beads import Beads
    tasks = Beads(tmp_path / "tasks.jsonl").list()
    assert sum(t.title == "company-standup 2026-12-15" for t in tasks) == 1
    assert sum(t.parent_id is not None for t in tasks) == 3        # one bead per step
    wk = _invoke(cfg, "ritual", "run", "weekly-retro", "--period", "2026-W51")
    assert wk.exit_code == 0, wk.output
