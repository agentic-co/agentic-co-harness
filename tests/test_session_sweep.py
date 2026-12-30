"""The session sweep: what it reads, what it files, and what it refuses. Every name is fabricated."""

from __future__ import annotations

import io
import json
import os
import time

import pytest
import yaml
from click.testing import CliRunner

from agentco_harness import usage
from agentco_harness.beads import Beads, TaskStatus
from agentco_harness.cli import main
from agentco_harness.config import Config
from agentco_harness.doctor import collect
from agentco_harness.ext import session_sweep as ss
from agentco_harness.ext import work_pickup
from agentco_harness.orchestrator import Orchestrator

ASK = "please write the onboarding guide for acme next week"
REPLY = "I will draft it later. Which audience do you want it for?"


def user(text, cwd, **extra):
    return {"type": "user", "cwd": str(cwd), "entrypoint": "cli", "origin": {"kind": "human"},
            "promptSource": "typed", "message": {"role": "user", "content": text}, **extra}


def assistant(*blocks, cwd):
    content = [{"type": "text", "text": b} if isinstance(b, str) else b for b in blocks]
    return {"type": "assistant", "cwd": str(cwd), "entrypoint": "cli",
            "message": {"role": "assistant", "content": content}}


def candidate(title="Write the onboarding guide", kind="agent_work", turn=0,
              quote="write the onboarding guide", body="Guide for new people."):
    return {"kind": kind, "title": title, "body": body, "turn_index": turn, "quote": quote}


class Model:
    def __init__(self, *found):
        self.found, self.prompts = list(found), []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        return json.dumps({"candidates": self.found})


class Node:
    def __init__(self, tmp_path):
        self.root = tmp_path / "node"
        self.projects = tmp_path / "account" / "projects"
        self.repo = tmp_path / "repo"
        for d in (self.root, self.projects, self.repo):
            d.mkdir(parents=True)
        self.path = self.root / "config.yaml"
        self.set()

    def set(self, **settings):
        self.path.write_text(yaml.safe_dump({
            "tasks_path": "tasks.jsonl", "hub": {"human": "alex"},
            "extension_settings": {"session_sweep": {
                "enabled": True, "projects_dir": str(self.projects), **settings}}}))

    @property
    def config(self):
        return Config.load(self.path)

    def session(self, sid="s1", records=None, age=3600, where=None):
        records = records or [user(ASK, self.repo), assistant(REPLY, cwd=self.repo)]
        path = (where or self.projects / "-repo") / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in records))
        then = time.time() - age
        os.utime(path, (then, then))
        return path

    def beads(self):
        return Beads(self.root / "tasks.jsonl").list()

    def sweep(self, model, **kw):
        return ss.sweep(self.config, model=model, **kw)


@pytest.fixture
def node(tmp_path):
    return Node(tmp_path)


def test_only_typed_text_and_final_reply_are_read_and_secrets_masked(node):
    cwd = node.repo
    tool = {"type": "tool_use", "name": "Bash", "input": {"command": "TOOLINPUT"}}
    result = {"type": "user", "cwd": str(cwd), "toolUseResult": {"out": "TOOLOUT"},
              "message": {"content": [{"type": "tool_result", "content": "TOOLOUT"}]}}
    path = node.session(records=[
        user("fix it <system-reminder>REMINDER</system-reminder> "
             '<pasted_content id="a1">PASTED</pasted_content id="a1"> password: hunter2hunter '
             "see https://example.com/x?sig=QUERYSECRET key ghp_" + "a1" * 20, cwd),
        assistant("PREAMBLE", tool, cwd=cwd),
        result,
        user("HOOKTEXT", cwd, isMeta=True, origin=None),
        assistant({"type": "thinking", "thinking": "THOUGHT"}, "Done, export API_TOKEN=abcd1234efgh", cwd=cwd),
        user("SIDE", cwd, isSidechain=True),
        user("<local-command-stdout>STDOUT</local-command-stdout>", cwd, origin=None),
        user("PEER", cwd, isMeta=True, origin={"kind": "peer"}),
        assistant("noted", cwd=cwd),
        user("SCHEDULED", cwd, origin=None, scheduledTaskId="t1"),
        user("LOOPPROMPT", cwd, origin=None, promptSource=None, rowSource="recorded"),
        {"type": "attachment", "cwd": str(cwd), "attachment": {
            "type": "queued_command", "origin": {"kind": "human"}, "prompt": "and add tests"}},
    ])
    t = ss.read_transcript(path)
    assert [turn.user for turn in t.turns][1:] == ["", "", "", "and add tests"]
    assert [turn.assistant for turn in t.turns][:2] == ["Done, export API_TOKEN=[redacted]", "noted"]
    prompt = ss.build_prompt(t)
    for absent in ("TOOLINPUT", "TOOLOUT", "REMINDER", "PASTED", "PREAMBLE", "HOOKTEXT", "THOUGHT",
                   "SIDE", "STDOUT", "PEER", "SCHEDULED", "LOOPPROMPT", "hunter2", "QUERYSECRET", "ghp_", "abcd1234"):
        assert absent not in prompt, absent
    assert "fix it" in prompt


def test_only_the_configured_directory_is_read(node, tmp_path):
    other = tmp_path / "other-account" / "projects" / "-repo"
    outside = node.session("theirs", where=other)
    (node.projects / "-linked").mkdir()
    (node.projects / "-linked" / "theirs.jsonl").symlink_to(outside)
    node.session("mine")
    model = Model()
    assert node.sweep(model).swept == 1 and len(model.prompts) == 1
    for ref in (str(outside), "theirs"):
        with pytest.raises(ss.SweepError):
            node.sweep(model, session=ref)
    ss.hook(node.config, json.dumps({"hook_event_name": "SessionEnd", "transcript_path": str(outside)}),
            spawn=lambda *a: pytest.fail("read another account's session"))


def test_headless_node_directory_and_cwd_filters(node, tmp_path):
    node.session("headless", [user(ASK, node.repo, entrypoint="sdk-cli", promptSource="sdk", origin=None),
                              assistant(REPLY, cwd=node.repo)])
    node.session("nobody", [assistant(REPLY, cwd=node.repo)])
    node.session("own", [user(ASK, node.root / "logs"), assistant(REPLY, cwd=node.root)])
    sibling = tmp_path / "nodes" / "other"
    sibling.mkdir(parents=True)
    (sibling / "config.yaml").write_text("tasks_path: tasks.jsonl\n")
    (sibling / "tasks.jsonl").write_text("")
    node.session("sibling", [user(ASK, sibling), assistant(REPLY, cwd=sibling)])
    node.session("excluded", [user(ASK, node.repo), assistant(REPLY, cwd=tmp_path / "secret" / "x")])
    node.session("elsewhere", [user(ASK, tmp_path / "repo-two"), assistant(REPLY, cwd=node.repo)])
    node.set(exclude_cwd_prefixes=[str(tmp_path / "secret")], cwd_prefixes=[str(node.repo)])
    report = node.sweep(Model(candidate()))
    assert report.swept == 0 and not node.beads()
    assert report.skipped == {"headless": 2, "node_directory": 2, "cwd_excluded": 1, "cwd_not_listed": 1}


def test_idle_rule_and_stop_hook(node):
    path = node.session(age=60)
    assert node.sweep(Model()).skipped == {"active": 1}
    assert node.sweep(Model(), session="s1").swept == 1
    old = time.time() - 3600
    os.utime(path, (old, old))
    ss.hook(node.config, json.dumps({"hook_event_name": "Stop", "transcript_path": str(path)}),
            spawn=lambda *a: pytest.fail("Stop must not sweep"))
    assert node.sweep(Model()).skipped == {"active": 1}


def test_invented_or_long_quote_is_dropped(node):
    node.session()
    report = node.sweep(Model(candidate(quote="rewrite the billing system"),
                              candidate(turn=7), candidate(quote="guide")))
    assert not report.proposed and report.dropped == {"quote_not_found": 3}


def test_filed_once_across_runs_even_when_the_session_grows(node):
    node.set(propose=False)
    path = node.session()
    node.sweep(Model(candidate()))
    assert node.sweep(Model(candidate())).skipped == {"unchanged": 1}
    node.session(records=[user(ASK, node.repo), assistant(REPLY, cwd=node.repo),
                          user("thanks", node.repo), assistant("ok", cwd=node.repo)])
    again = node.sweep(Model(candidate(title="Draft a welcome document")))
    assert again.dropped == {"turn_already_swept": 1}
    (node.root / "sessions" / "seen.json").write_text(json.dumps({"keys": {}, "sessions": {}}))
    assert node.sweep(Model(candidate())).dropped == {"already_filed": 1}
    assert len(node.beads()) == 1 and path.exists()


def test_a_title_the_node_already_has_is_skipped(node):
    beads = Beads(node.root / "tasks.jsonl")
    beads.create(title="Write the onboarding guide.", description="x")
    mine = beads.create(title="Onboarding guide", description="x")
    assert CliRunner().invoke(main, ["-c", str(node.path), "tasks", "complete", mine.id]).exit_code == 0
    node.session("s1")
    assert node.sweep(Model(candidate())).dropped == {"already_filed": 1}
    # The session filed it itself and said so: a looser title is enough, even once done.
    node.session("s2", [user(ASK, node.repo), assistant(f"Filed as {mine.id}.", cwd=node.repo)])
    report = node.sweep(Model(candidate(title="Write onboarding guide")), session="s2")
    assert not report.proposed
    assert not ss.similar("Plan release 3", "Plan release 4", 0.85)


def test_words_only_a_person_may_act_on(node):
    node.set(propose=False)
    node.session()
    node.sweep(Model(candidate("Deploy the guide"), candidate("Write the onboarding guide")))
    by_title = {b.title: b for b in node.beads()}
    held = by_title["Deploy the guide"]
    assert held.assigned_to == "human:alex" and "task_class" not in held.metadata
    agent = by_title["Write the onboarding guide"]
    assert agent.metadata["task_class"] == "agent" and agent.status == TaskStatus.PENDING
    assert "Session: s1" in agent.description and 'Quote: "write the onboarding guide"' in agent.description
    assert not work_pickup.own_item(held)  # an answer never starts a code bead from this text


def test_propose_then_accept_and_dismiss(node):
    node.session()
    node.sweep(Model(candidate(), candidate("Pick the audience", "owner_waiting",
                                            quote="Which audience do you want")))
    assert not node.beads() and len(ss.proposals(node.config)) == 2
    run = CliRunner()
    cfg = ["-c", str(node.path), "sessions"]
    assert "2. [owner_waiting] Pick the audience" in run.invoke(main, [*cfg, "proposals"]).output
    assert run.invoke(main, [*cfg, "dismiss", "2"]).exit_code == 0
    assert run.invoke(main, [*cfg, "accept"]).exit_code != 0
    assert run.invoke(main, [*cfg, "accept", "--all"]).exit_code == 0
    assert [b.title for b in node.beads()] == ["Write the onboarding guide"]
    assert not ss.proposals(node.config)


def test_dry_run_writes_nothing_even_when_off(node):
    node.set(enabled=False, propose=False)
    node.session()
    before = sorted(p.name for p in node.root.iterdir())
    report = node.sweep(Model(candidate()), dry_run=True)
    assert [c["title"] for c in report.filed] == ["Write the onboarding guide"]
    assert sorted(p.name for p in node.root.iterdir()) == before
    with pytest.raises(ss.SweepError):
        node.sweep(Model())


def test_caps(node):
    node.set(propose=False, max_per_session=2, max_per_run=3)
    titles = ["Alpha report", "Bravo checklist", "Charlie summary"]
    for n, sid in enumerate(("s1", "s2", "s3")):
        node.session(sid, [user(f"{ASK} {sid}", node.repo)], age=3600 - n)

    def model(prompt):
        sid = next(s for s in ("s1", "s2", "s3") if f"next week {s}" in prompt)
        return json.dumps({"candidates": [candidate(f"{t} for team {sid[1]}") for t in titles]})

    first = node.sweep(model)
    assert len(first.filed) == 2 and first.deferred == 2 and first.dropped["session_cap"] == 1
    assert len(node.sweep(model).filed) == 2 and len(node.beads()) == 4


def test_failure_leaves_the_session_for_the_next_run(node, monkeypatch):
    node.set(propose=False)
    node.session()

    def broken(prompt):
        raise RuntimeError("auth")

    assert node.sweep(broken).failed == ["s1: RuntimeError"]
    assert node.sweep(lambda p: "not json").failed == ["s1: ValueError"]
    with monkeypatch.context() as m:
        m.setattr(ss, "file_candidate", lambda *a: (_ for _ in ()).throw(OSError()))
        assert node.sweep(Model(candidate())).failed == ["s1: OSError"]
    assert len(node.sweep(Model(candidate())).filed) == 1


def test_the_model_run_has_no_tools_and_is_costed(node, monkeypatch):
    seen = {}

    def run(cmd, prompt, timeout, claude_bin, **kw):
        seen["cmd"], seen["lane"] = cmd, usage.current().lane
        from agentco_harness.executor import ExecResult
        return ExecResult(success=True, output=json.dumps({"result": '{"candidates": []}'}),
                          error=None, exit_code=0, duration_seconds=0.1)

    monkeypatch.setattr("agentco_harness.executor._run_proc", run)
    node.session()
    assert ss.sweep(node.config).swept == 1
    assert "--no-session-persistence" in seen["cmd"] and (node.root / "costs.jsonl").exists()
    assert seen["lane"] == "sessions" and "--tools" in seen["cmd"]


@pytest.mark.parametrize("payload", ["", "not json", "[1]", "{}", '{"hook_event_name": "SessionEnd"}',
                                     '{"hook_event_name": "Stop", "transcript_path": 5}'])
def test_hook_exits_zero_on_anything(node, payload):
    result = CliRunner().invoke(main, ["-c", str(node.path), "sessions", "hook"], input=payload)
    assert result.exit_code == 0 and result.stdout == ""


def test_hook_exits_zero_with_a_broken_config_or_extension(node, tmp_path):
    run = CliRunner()
    missing = run.invoke(main, ["-c", str(tmp_path / "none.yaml"), "sessions", "hook"], input="{}")
    node.path.write_text("tasks_path: [")
    broken = run.invoke(main, ["-c", str(node.path), "sessions", "hook"], input="{}")
    node.path.write_text("extensions: [no_such_module_here]\n")
    unloadable = run.invoke(main, ["-c", str(node.path), "sessions", "hook"], input="{}")
    assert [r.exit_code for r in (missing, broken, unloadable)] == [0, 0, 0]
    assert run.invoke(main, ["-c", str(node.path), "sessions", "proposals"]).exit_code != 0


def test_session_end_starts_a_sweep_of_that_session(node, monkeypatch):
    path = node.session(age=0)
    started = []
    monkeypatch.setattr(ss.subprocess, "Popen", lambda argv, **kw: started.append((argv, kw)))
    payload = json.dumps({"hook_event_name": "SessionEnd", "transcript_path": str(path)})
    ss.hook(node.config, payload)
    argv, kw = started[0]
    assert argv[-4:] == ["sessions", "sweep", "--session", str(path.resolve())] and kw["start_new_session"]


def test_cycle_handler_and_doctor(node):
    node.set(enabled=False)
    text = [f.message for f in collect(str(node.path)).findings if f.check == "sessions.sweep"]
    assert len(text) == 1 and "off" in text[0] and "exists" in text[0]
    node.set()
    beads = Beads(node.root / "tasks.jsonl")
    bead = beads.create(title="Session sweep", description="x", metadata={"type": "session_sweep"})
    orch = Orchestrator(node.config)
    assert ss.handle(orch, orch.beads.get(bead.id), None) is True
    assert orch.beads.get(bead.id).status == TaskStatus.DONE
