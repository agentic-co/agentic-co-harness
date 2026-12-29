"""Shared memory on the runtime side (docs/v1-scope.md B4) and scope claims for
a hub-pulled item (A6). Every name below is fabricated."""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
import threading
import types
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from agentco_harness import clean_room, hub_scope, memory, outbox
from agentco_harness.beads import Beads
from agentco_harness.config import Config
from agentco_harness.hub_client import HUB_KEY, HubClient, HubRefusal
from agentco_harness.orchestrator import Orchestrator
from agentco_harness.outbox import CLASS_KNOWLEDGE, CLASS_WORK, Outbox, OutboxConfig, OutboxRefused

SECRET = "s3cret"
LABEL = {"owner": "acme", "level": "internal"}
PROV = {"kind": "run", "ref": "run:w-0001"}


def make_plane(*, memory_on=True, conflicts=()):
    """A plane that checks signatures and records every call. `conflicts` is
    what a scope claim reveals."""

    class Plane(BaseHTTPRequestHandler):
        calls: list = []
        claim_conflicts = list(conflicts)
        items = [{"item_id": "mem-1", "title": "Retry the export once"}]

        def log_message(self, *a):
            pass

        def _send(self, status, payload):
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _handle(self, method, body):
            target = urllib.parse.urlsplit(self.path)
            ts = self.headers.get("x-agentco-timestamp")
            query = "&".join(f"{urllib.parse.quote(k, safe='')}={urllib.parse.quote(v, safe='')}"
                             for k, v in sorted(urllib.parse.parse_qsl(target.query, keep_blank_values=True)))
            signed = f"{method}\n{target.path}\n{ts}\n{hashlib.sha256(body).hexdigest()}"
            if query:
                signed += f"\n{query}"
            good = hmac.new(SECRET.encode(), signed.encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(good, self.headers.get("x-agentco-signature") or ""):
                return self._send(401, {"state": "refused", "code": "unauthenticated", "message": "x"})
            payload = json.loads(body or b"{}")
            Plane.calls.append((method, target.path, target.query, payload))
            if target.path == "/hub":
                return self._send(200, {"state": "accepted", "hubId": "hub-aaa", "label": "t"})
            if target.path.startswith("/memory"):
                if not memory_on:
                    return self._send(404, {"state": "refused", "code": "memory_disabled",
                                            "message": "shared memory is off on this hub"})
                if target.path != "/memory/search" and target.path.startswith("/memory/"):
                    item_id, _, tail = target.path[len("/memory/"):].partition("/")
                    if item_id != "mem-1":
                        return self._send(404, {"state": "refused", "code": "not_found",
                                                "message": "no such memory item"})
                    if tail == "history":
                        return self._send(200, {"state": "accepted", "history": [
                            {"item_id": item_id, "version": 1, "action": "create",
                             "actor": "tester", "at": "2030-01-01T00:00:00+00:00"}]})
                    return self._send(200, {"state": "accepted", "item": {
                        **Plane.items[0], "version": 1, "body": "Retry once.", "kind": "lesson"}})
                return self._send(200, {"state": "accepted", "items": Plane.items, "count": len(Plane.items)})
            if target.path == "/scope-claims":
                return self._send(200, {"state": "accepted", "leaseUid": "lease_1",
                                        "conflicts": Plane.claim_conflicts, "enforcement": "advisory"})
            if target.path.endswith("/release"):
                return self._send(200, {"state": "accepted"})
            self._send(200, {"state": "accepted"})

        def do_GET(self):
            self._handle("GET", b"")

        def do_POST(self):
            self._handle("POST", self.rfile.read(int(self.headers.get("content-length") or 0)))

    server = HTTPServer(("127.0.0.1", 0), Plane)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return Plane, f"http://127.0.0.1:{server.server_port}", server


@pytest.fixture()
def plane():
    p, url, srv = make_plane()
    yield p, HubClient(url=url, actor="a", secret=SECRET)
    srv.shutdown()


# ---------------------------------------------------------------- B4: write


@pytest.fixture
def store(tmp_path):
    (tmp_path / clean_room.LISTS_NAME).write_text(json.dumps({
        "schemaVersion": 1, "internal_names": ["Quillfeather"], "never_leave": ["tangerine-ledger"],
        "people": ["Orsolya Brannigan"], "internal_domains": ["intra.quillfeather.example"],
    }))
    return tmp_path


def box(store, *classes) -> Outbox:
    return Outbox(OutboxConfig(path=str(store / "outbox.jsonl"), enabled_classes=list(classes)),
                  store_dir=store)


def written(b: Outbox) -> list[dict]:
    return [json.loads(l) for l in b.path.read_text().splitlines()] if b.path.exists() else []


ITEM = dict(label=LABEL, layer="shared", title="Retry the export once",
            body="A stalled export resumes after one retry.", provenance=PROV)


def test_memory_create_is_a_knowledge_verb_in_the_hubs_push_set():
    assert "memory_create" in outbox.PUSH_VERBS
    assert outbox.VERB_CLASS["memory_create"] == CLASS_KNOWLEDGE
    # The hub's MEMORY_CREATE_KEYS (agentco/outbox.py, main), spelled out.
    assert outbox.MEMORY_CREATE_KEYS == (
        "label", "layer", "space", "title", "body", "kind", "tags", "applies_to", "provenance")


def test_remember_writes_one_line_in_the_hubs_shape(store):
    b = box(store, CLASS_WORK, CLASS_KNOWLEDGE)
    res = memory.remember(b, kind="lesson", tags=["export"], agent_label="cursor", **ITEM)
    assert res.written
    (line,) = written(b)
    assert line["verb"] == "memory_create" and line["agent_label"] == "cursor"
    assert line["payload"]["provenance"] == PROV and line["payload"]["label"] == LABEL
    assert line["line_id"].startswith("ob_")
    # Same content, same line: a replay is a no-op here and the hub's idempotency key.
    assert not memory.remember(b, kind="lesson", tags=["export"], agent_label="cursor", **ITEM).written
    assert len(written(b)) == 1


def test_remember_is_off_until_the_owner_enables_knowledge(store):
    b = box(store, CLASS_WORK)
    with pytest.raises(OutboxRefused) as e:
        memory.remember(b, **ITEM)
    assert e.value.code == outbox.CODE_CLASS_DISABLED and written(b) == []


@pytest.mark.parametrize("bad", [
    {"provenance": None}, {"provenance": {"kind": "run"}}, {"provenance": {"kind": "run", "ref": ""}},
    {"label": {}}, {"title": " "}, {"body": ""},
])
def test_remember_refuses_a_malformed_item_before_anything_is_written(store, bad):
    b = box(store, CLASS_WORK, CLASS_KNOWLEDGE)
    with pytest.raises(memory.MemoryInvalid) as e:
        memory.remember(b, **{**ITEM, **bad})
    assert e.value.code == memory.CODE_MEMORY_INVALID and written(b) == []


def test_the_outbox_itself_refuses_what_the_hubs_drainer_would_drop(store):
    b = box(store, CLASS_WORK, CLASS_KNOWLEDGE)
    base = {**{k: v for k, v in ITEM.items()}}
    for extra in ({"author": "someone"}, {"created_by": "x"}, {"colour": "red"}):
        with pytest.raises(OutboxRefused) as e:
            b.push("memory_create", {**base, **extra})
        assert e.value.code == outbox.CODE_INVALID
    with pytest.raises(OutboxRefused):
        b.push("memory_create", {k: v for k, v in base.items() if k != "provenance"})
    assert written(b) == []


def test_the_clean_room_still_judges_a_memory_body(store):
    b = box(store, CLASS_WORK, CLASS_KNOWLEDGE)
    with pytest.raises(clean_room.CleanRoomRefused):
        memory.remember(b, **{**ITEM, "body": "ask Orsolya Brannigan about it"})
    assert written(b) == []


# ----------------------------------------------------------------- B4: read


def test_search_reads_the_hubs_signed_endpoint(plane):
    p, client = plane
    assert memory.search(client, "  export retry ") == p.items
    (method, path, query, _), = [c for c in p.calls if c[1] == "/memory/search"]
    assert (method, path, query) == ("GET", "/memory/search", "q=export+retry")
    memory.search(client, "x", cold=True)
    assert p.calls[-1][2] == "q=x&cold=1"


def test_search_surfaces_memory_disabled_and_never_falls_back():
    p, url, srv = make_plane(memory_on=False)
    try:
        with pytest.raises(HubRefusal) as e:
            memory.search(HubClient(url=url, actor="a", secret=SECRET), "anything")
        assert e.value.code == "memory_disabled" and e.value.http_status == 404
    finally:
        srv.shutdown()
    with pytest.raises(memory.MemoryInvalid):
        memory.search(None, "  ")


# ------------------------------------------------------- A6: derive a scope


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "checkout"
    (root / "src" / "billing" / "invoices").mkdir(parents=True)
    git("init", "-q", cwd=root)
    git("remote", "add", "origin", "https://git.example/acme/web-platform.git", cwd=root)
    return root


@pytest.mark.parametrize("url,expected", [
    ("https://git.example/acme/web-platform.git", "acme/web-platform"),
    ("git@host.example.com:acme/web-platform.git", "acme/web-platform"),  # leakguard: allow (a git remote form, not an address)
    ("ssh://git@host.example.com/acme/web-platform", "acme/web-platform"),  # leakguard: allow (a git remote form, not an address)
    ("https://git.example/org/proj/_git/web-platform", "org/proj/_git/web-platform"),
    ("", None), ("https://git.example/", None),
])
def test_remote_reduces_to_a_host_less_name(url, expected):
    assert hub_scope.repo_name_from_remote(url) == expected


def test_scope_is_repo_from_origin_and_prefix_from_workdir(repo):
    s = hub_scope.derive_scope(str(repo / "src" / "billing" / "invoices"))
    assert s == hub_scope.DerivedScope("acme/web-platform", ("src/billing/invoices",))
    assert hub_scope.derive_scope(str(repo / "src" / "billing")).prefixes == ("src/billing",)


def test_no_scope_when_there_is_nothing_to_name(repo, tmp_path):
    assert hub_scope.derive_scope(str(repo)) is None                     # the repo root: too broad
    assert hub_scope.derive_scope(str(repo / "src")) is None             # one segment: too broad
    assert hub_scope.derive_scope(None) is None
    assert hub_scope.derive_scope(str(tmp_path / "missing")) is None
    plain = tmp_path / "plain" / "a" / "b"
    plain.mkdir(parents=True)
    assert hub_scope.derive_scope(str(plain)) is None                    # not a repository
    git("remote", "remove", "origin", cwd=repo)
    assert hub_scope.derive_scope(str(repo / "src" / "billing")) is None  # no origin to name it by


# ------------------------------------------------- A6: claim around a run


def pulled(tmp_path, client, workdir, **extra):
    beads = Beads(tmp_path / "tasks.jsonl")
    leased = {"attempt": 1, "item": {
        "id": "w-1", "title": "t", "description": "d", "lease_attempt": 1,
        "verify": {"kind": "deterministic", "check": "true", "cwd": str(workdir), "schema_version": 1},
        "metadata": {}}}
    return beads, client.mirror(beads, leased)


def claims(p):
    return [c for c in p.calls if c[1] == "/scope-claims"]


def releases(p):
    return [c for c in p.calls if c[1].endswith("/release")]


def test_a_clear_claim_is_made_before_work_and_released_after(plane, repo, tmp_path):
    p, client = plane
    _, task = pulled(tmp_path, client, repo / "src" / "billing")
    seen = []
    with hub_scope.scope_claim(client, task, on_conflict=lambda *a: seen.append(a)) as go:
        assert go is True
        assert len(claims(p)) == 1 and releases(p) == []        # claimed, still held while work runs
    assert claims(p)[0][3] == {"repo": "acme/web-platform", "prefixes": ["src/billing"],
                               "intent": "implement"}
    assert [r[1:2] + (r[3],) for r in releases(p)] == [("/scope-claims/lease_1/release", {"action": "released"})]
    assert seen == []


def test_a_conflict_is_a_coded_refusal_not_a_run(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCO_HUB_SECRET", SECRET)
    p, url, srv = make_plane(conflicts=[{"withHolder": "other-node", "intent": "implement"}])
    try:
        client = HubClient(url=url, actor="a", secret=SECRET)
        beads, task = pulled(tmp_path, client, repo / "src" / "billing")
        ran = []
        fake = types.SimpleNamespace(config=_cfg(tmp_path, url), beads=beads)
        with Orchestrator._hub_scope(fake, task) as go:
            if go:
                ran.append(1)
        assert go is False and ran == []
        refusal = beads.get(task.id).metadata["dispatch_refusal"]
        assert refusal["code"] == hub_scope.CODE_CONFLICT and "other-node" in refusal["message"]
        assert [r[3] for r in releases(p)] == [{"action": "released_due_to_conflict"}]
        assert task.id not in [t.id for t in beads.ready()]       # and it is not offered again
    finally:
        srv.shutdown()


def test_a_release_happens_even_when_the_run_raises(plane, repo, tmp_path):
    p, client = plane
    _, task = pulled(tmp_path, client, repo / "src" / "billing")
    with pytest.raises(RuntimeError):
        with hub_scope.scope_claim(client, task, on_conflict=lambda *a: None):
            raise RuntimeError("executor blew up")
    assert len(releases(p)) == 1


def test_an_item_with_no_derivable_scope_is_run_unclaimed(plane, tmp_path):
    p, client = plane
    plain = tmp_path / "plain" / "a" / "b"
    plain.mkdir(parents=True)
    _, task = pulled(tmp_path, client, plain)
    with hub_scope.scope_claim(client, task, on_conflict=lambda *a: None) as go:
        assert go is True
    assert claims(p) == [] and releases(p) == []


def test_only_the_planes_items_are_claimed(plane, repo, tmp_path):
    p, client = plane
    local = Beads(tmp_path / "t.jsonl").create("local", "d", metadata={"workdir": str(repo / "src" / "billing")})
    with hub_scope.scope_claim(client, local, on_conflict=lambda *a: None) as go:
        assert go is True
    assert claims(p) == []


def test_a_bead_from_another_hub_is_not_claimed_here(plane, repo, tmp_path):
    p, client = plane
    beads, task = pulled(tmp_path, client, repo / "src" / "billing")
    beads.annotate(task.id, {HUB_KEY: {**task.metadata[HUB_KEY], "hub_id": "hub-zzz"}})
    with hub_scope.scope_claim(client, beads.get(task.id), on_conflict=lambda *a: None) as go:
        assert go is True
    assert claims(p) == []


def test_a_hub_that_cannot_answer_does_not_stop_the_work(repo, tmp_path, capsys):
    p, url, srv = make_plane()
    client = HubClient(url=url, actor="a", secret=SECRET)
    beads, task = pulled(tmp_path, client, repo / "src" / "billing")
    srv.shutdown()
    srv.server_close()
    with hub_scope.scope_claim(client, task, on_conflict=lambda *a: None) as go:
        assert go is True
    assert "scope claim" in capsys.readouterr().out


def test_no_claim_is_made_for_work_the_node_already_refuses(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCO_HUB_SECRET", SECRET)
    p, url, srv = make_plane()
    try:
        client = HubClient(url=url, actor="a", secret=SECRET)
        beads, task = pulled(tmp_path, client, repo / "src" / "billing")
        cfg = _cfg(tmp_path, url)
        cfg.hub.workdir_roots = [str(tmp_path / "elsewhere")]
        fake = types.SimpleNamespace(config=cfg, beads=beads)
        with Orchestrator._hub_scope(fake, task) as go:
            assert go is True        # the dispatch guard refuses it; this layer stays out of the way
        assert claims(p) == []
    finally:
        srv.shutdown()


def _cfg(tmp_path, url):
    c = Config()
    c.tasks_path = str(tmp_path / "tasks.jsonl")
    c.hub.url, c.hub.actor = url, "a"
    return c
