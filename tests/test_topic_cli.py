"""`agentic-co topic list|show|update|check`. Every name is fabricated."""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

from agentco_harness.cli import main
from agentco_harness.ext import topic_memory
from tests.test_memory_and_scope import SECRET, make_plane
from tests.topic_fixtures import Node


def run(node, *args):
    return CliRunner().invoke(main, ["-c", str(node.config_path), "topic", *args])


def test_topic_list_show_update_cli(tmp_path, monkeypatch):
    _, url, srv = make_plane()
    try:
        monkeypatch.setenv("AGENTCO_HUB_SECRET", SECRET)
        node = Node(tmp_path, hub_url=url)
        monkeypatch.setattr(topic_memory, "default_sweeper", lambda *a: [])
        r = run(node, "list")
        assert r.exit_code == 0 and "vendor-alpha  mem-1  Vendor Alpha" in r.output
        r = run(node, "show", "vendor-alpha")
        assert r.exit_code == 0 and "Retry once." in r.output, r.output
        assert json.loads(run(node, "show", "vendor-alpha", "--json").output)["version"] == 1
        for command in ("show", "update"):
            r = run(node, command, "vendor-beta")
            assert r.exit_code != 0 and "unknown topic" in r.output
        assert run(node, "update").exit_code != 0
        assert run(node, "check").exit_code == 1  # never updated
        r = run(node, "update", "--all")
        assert r.exit_code == 0 and "vendor-alpha: nothing_new" in r.output, r.output
        assert run(node, "check").exit_code == 0

        called = []
        monkeypatch.setattr(topic_memory, "update", lambda config, slug=None: called.append(slug) or [
            topic_memory.Result(slug, "pushed", inputs=1)])
        r = run(node, "show", "vendor-alpha", "--refresh")
        assert r.exit_code == 0 and called == ["vendor-alpha"], r.output
    finally:
        srv.shutdown()
        srv.server_close()
        monkeypatch.undo()
    monkeypatch.setenv("AGENTCO_HUB_SECRET", SECRET)
    r = run(node, "show", "vendor-alpha")
    assert r.exit_code != 0 and "unreachable" in r.output
    node.entry(1)
    r = run(node, "update", "vendor-alpha")
    assert r.exit_code == 1 and "hub_unreachable" in r.output


def test_a_bad_topics_file_refuses_to_run(tmp_path):
    node = Node(tmp_path)
    (tmp_path / "topics.yaml").write_text("topics: nope")
    for args in (("list",), ("update", "--all")):
        r = run(node, *args)
        assert r.exit_code != 0 and "topics" in r.output


def test_the_asop_loads(tmp_path):
    node = Node(tmp_path)
    path = Path(__file__).resolve().parent.parent / "asops" / "topic-records" / "topic-record-update.yaml"
    cfg = str(node.config_path)
    out = CliRunner().invoke(main, ["-c", cfg, "sop", "create", str(path), "--author", "t",
                                    "--id", "topic-record-update"])
    assert out.exit_code == 0, out.output
    out = CliRunner().invoke(main, ["-c", cfg, "sop", "activate", "topic-record-update", "1"])
    assert out.exit_code == 0, out.output
