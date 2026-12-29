"""`agentic-co memory remember|search|get|history|revise`: thin CLI over agentco_harness.memory.
Every name below is fabricated."""

from __future__ import annotations

import json

import pytest
import yaml
from click.testing import CliRunner

from agentco_harness.cli import main
from tests.test_memory_and_scope import SECRET, make_plane


def write_config(tmp_path, *, classes=("work", "knowledge"), hub_url=None):
    cfg = {"tasks_path": str(tmp_path / "tasks.jsonl"),
           "outbox": {"enabled_classes": list(classes), "path": str(tmp_path / "outbox.jsonl")}}
    if hub_url:
        cfg["hub"] = {"url": hub_url, "actor": "tester"}
    (tmp_path / "clean-room.json").write_text(json.dumps({
        "schemaVersion": 1, "internal_names": ["Quillfeather"], "never_leave": [],
        "people": [], "internal_domains": []}))
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg))
    return str(path)


def run(cfg, *args, input=None):
    return CliRunner().invoke(main, ["-c", cfg, "memory", *args], input=input)


REMEMBER = ["remember", "--owner", "acme", "--level", "internal", "--layer", "shared",
            "--title", "Retry the export once", "--provenance-kind", "run",
            "--provenance-ref", "run:w-0001"]


def lines(tmp_path):
    p = tmp_path / "outbox.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_remember_queues_one_memory_create_line(tmp_path):
    cfg = write_config(tmp_path)
    r = run(cfg, *REMEMBER, "--body", "A stalled export resumes after one retry.", "--tag", "export", "--json")
    assert r.exit_code == 0, r.output
    (line,) = lines(tmp_path)
    assert line["verb"] == "memory_create"
    assert line["payload"]["label"] == {"owner": "acme", "level": "internal"}
    assert line["payload"]["provenance"] == {"kind": "run", "ref": "run:w-0001"}
    assert line["payload"]["tags"] == ["export"]
    assert json.loads(r.output)["written"] is True


def test_remember_reads_the_body_from_stdin(tmp_path):
    cfg = write_config(tmp_path)
    r = run(cfg, *REMEMBER, "--body-file", "-", input="body from stdin")
    assert r.exit_code == 0, r.output
    assert lines(tmp_path)[0]["payload"]["body"] == "body from stdin"


def test_remember_is_refused_while_the_knowledge_class_is_off(tmp_path):
    cfg = write_config(tmp_path, classes=("work",))
    r = run(cfg, *REMEMBER, "--body", "text")
    assert r.exit_code != 0 and "knowledge" in r.output and lines(tmp_path) == []


def test_remember_needs_exactly_one_body_source(tmp_path):
    cfg = write_config(tmp_path)
    assert run(cfg, *REMEMBER).exit_code != 0
    assert run(cfg, *REMEMBER, "--body", "x", "--body-file", "-", input="y").exit_code != 0
    assert lines(tmp_path) == []


def test_search_goes_to_the_hub_and_prints_items(tmp_path, monkeypatch):
    p, url, srv = make_plane()
    try:
        monkeypatch.setenv("AGENTCO_HUB_SECRET", SECRET)
        cfg = write_config(tmp_path, hub_url=url)
        r = run(cfg, "search", "export retry", "--json")
        assert r.exit_code == 0, r.output
        assert json.loads(r.output) == p.items
        assert [c for c in p.calls if c[1] == "/memory/search"][0][2] == "q=export+retry"
    finally:
        srv.shutdown()


def test_search_surfaces_memory_disabled(tmp_path, monkeypatch):
    p, url, srv = make_plane(memory_on=False)
    try:
        monkeypatch.setenv("AGENTCO_HUB_SECRET", SECRET)
        r = run(write_config(tmp_path, hub_url=url), "search", "anything")
        assert r.exit_code != 0 and "memory_disabled" in r.output
    finally:
        srv.shutdown()


def test_search_without_a_hub_says_so(tmp_path):
    r = run(write_config(tmp_path), "search", "anything")
    assert r.exit_code != 0 and "no plane configured" in r.output


def test_remember_surfaces_a_clean_room_refusal(tmp_path):
    cfg = write_config(tmp_path)
    r = run(cfg, *REMEMBER, "--body", "ask about Quillfeather")
    assert r.exit_code != 0 and "clean room" in r.output and lines(tmp_path) == []


def test_get_and_history_read_from_the_hub(tmp_path, monkeypatch):
    _, url, srv = make_plane()
    try:
        monkeypatch.setenv("AGENTCO_HUB_SECRET", SECRET)
        cfg = write_config(tmp_path, hub_url=url)
        r = run(cfg, "get", "mem-1")
        assert r.exit_code == 0, r.output
        assert "mem-1  v1  Retry the export once" in r.output and "Retry once." in r.output
        assert json.loads(run(cfg, "get", "mem-1", "--json").output)["version"] == 1
        r = run(cfg, "history", "mem-1")
        assert r.exit_code == 0 and "v1  create  tester" in r.output
        assert json.loads(run(cfg, "history", "mem-1", "--json").output)[0]["action"] == "create"
        for command in ("get", "history"):
            r = run(cfg, command, "mem-9")
            assert r.exit_code != 0 and "not_found" in r.output
    finally:
        srv.shutdown()


def test_revise_queues_one_memory_revise_line(tmp_path):
    cfg = write_config(tmp_path)
    r = run(cfg, "revise", "mem-1", "--expected-version", "3", "--body-file", "-",
            "--tag", "export", "--json", input="new text")
    assert r.exit_code == 0, r.output
    (line,) = lines(tmp_path)
    assert line["verb"] == "memory_revise"
    assert line["payload"] == {"item_id": "mem-1", "expected_version": 3, "body": "new text",
                               "tags": ["export"]}
    assert json.loads(r.output)["written"] is True


def test_revise_with_no_fields_is_refused(tmp_path):
    cfg = write_config(tmp_path)
    r = run(cfg, "revise", "mem-1", "--expected-version", "3")
    assert r.exit_code != 0 and "nothing to revise" in r.output and lines(tmp_path) == []
