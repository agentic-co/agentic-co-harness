"""A fabricated node for the topic-record tests."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import yaml

from agentco_harness import topics
from agentco_harness.config import Config
from agentco_harness.ext import topic_memory

NOW = datetime(2030, 1, 15, 12, 0, tzinfo=timezone.utc)
THREAD_TEXT = "we will send the signed order form to Vendor Alpha before the end of this week"
BASE = "https://chat.example.com/archives"
TOPIC = {"slug": "vendor-alpha", "title": "Vendor Alpha", "item_id": "mem-1",
         "match": {"containers": ["C0ALPHA"], "ticket_prefixes": ["ALPHA"], "terms": ["Vendor Alpha"]}}
BODY = ("## Owner notes\nRenewal is in March.  \n\n## Not a header we own\nkeep me\n\n"
        "## State\n- Old state.\n\n## Open actions\n\n## Open questions\n\n## People\n- Sam: buyer\n\n"
        "## Meetings\n\n## Threads\n\n## Tickets\n")


class Hub:
    def __init__(self, body=BODY, version=1):
        self.item = {"item_id": "mem-1", "version": version, "body": body}
        self.error = None

    def memory_get(self, item_id):
        if self.error:
            raise self.error
        return {"item": dict(self.item)}


class Model:
    def __init__(self):
        self.prompts = []
        self.answer = {"state": "An order form is due this week.",
                       "open_actions": [{"owner": "Sam", "what": "Send the form", "since": "2030-01-14"}],
                       "open_questions": ["Who signs?"]}

    def __call__(self, prompt):
        self.prompts.append(prompt)
        return json.dumps(self.answer)


class Reader:
    """Stands for the feed behind every connected source."""

    def __init__(self):
        self.calls = []
        self.error = False
        self.texts = [("U1", THREAD_TEXT), ("UOWNER", "ok, on it")]

    def __call__(self, source, ref, now):
        self.calls.append((source.label, ref))
        if self.error:
            raise RuntimeError("read failed")
        return [{"who": who, "ts": f"1894{n}.000100", "text": text}
                for n, (who, text) in enumerate(self.texts)]


class Node:
    def __init__(self, root, *, meetings=True, topic_rows=None, hub_url=None):
        self.root = root
        self.state = root / "inbox-state"
        self.meetings = root / "meetings"
        self.meetings.mkdir(exist_ok=True)
        self.state.mkdir(exist_ok=True)
        (self.state / "day-2030-01-15.json").write_text(json.dumps({"entries": {}}))
        inbox = root / "inbox.yaml"
        inbox.write_text(yaml.safe_dump({
            "source": "slack", "user_id": "UOWNER", "allowlist": ["C0ALPHA"], "feed_profile": "profile.yaml",
            "output_dir": str(root / "out"), "state_dir": str(self.state)}))
        settings = {"inboxes": [str(inbox)], "wait_s": 0}
        if meetings:
            settings["meetings_dir"] = str(self.meetings)
        cfg = {"tasks_path": str(root / "tasks.jsonl"),
               "outbox": {"enabled_classes": ["work", "knowledge"], "path": str(root / "outbox.jsonl")},
               "extension_settings": {"topic_memory": settings}}
        if hub_url:
            cfg["hub"] = {"url": hub_url, "actor": "tester"}
        self.config_path = root / "config.yaml"
        self.config_path.write_text(yaml.safe_dump(cfg))
        (root / "clean-room.json").write_text(json.dumps({
            "schemaVersion": 1, "internal_names": ["Quillfeather"], "never_leave": [],
            "people": [], "internal_domains": []}))
        (root / "topics.yaml").write_text(yaml.safe_dump({"topics": topic_rows or [TOPIC]}))
        self.hub, self.model, self.reader = Hub(), Model(), Reader()
        self.swept, self.sweeps = [], []

    @property
    def config(self):
        return Config.load(str(self.config_path))

    def entry(self, n, *, container="C0ALPHA", summary="Order form for Vendor Alpha is due", thread=""):
        ts = f"{int(NOW.timestamp()) - 3600 + n}.000100"
        path = self.state / "day-2030-01-15.json"
        data = json.loads(path.read_text()) if path.exists() else {"entries": {}}
        key = f"slack\x1f{container}\x1f{ts}"
        data["entries"][key] = {
            "item_key": key, "source": "slack", "container": container, "ts": ts, "thread_ts": thread,
            "permalink": f"{BASE}/{container}/p{ts.replace('.', '')}", "summary": summary,
            "author": "U1", "author_name": "Sam", "label": "fyi"}
        path.write_text(json.dumps(data))
        return key

    def meeting(self, name, *, title="Vendor Alpha review", summary=None):
        folder = self.meetings / name
        folder.mkdir()
        (folder / "meeting.json").write_text(json.dumps({"title": title, "start_time": "2030-01-10T10:00:00Z"}))
        if summary is not None:
            (folder / "summary.json").write_text(json.dumps(
                {"sections": [{"heading": "Notes", "content": summary}]}))
        return folder

    def ask(self, question, slug=None, **kw):
        return topic_memory.ask(self.config, question, slug, now=NOW, model=self.model,
                                client=self.hub, reader=self.reader, sweeper=self.sweeper, **kw)

    def sweeper(self, source, containers, since, now):
        self.sweeps.append((source.label, containers, since))
        return list(self.swept)

    def topic(self):
        return topics.load_topics(self.root / "topics.yaml")[0]

    def update(self, **kw):
        kw.setdefault("now", NOW)
        return topic_memory.update_topic(
            self.config, self.topic(), model=self.model, client=self.hub,
            reader=self.reader, sweeper=self.sweeper, **kw)

    def lines(self):
        p = self.root / "outbox.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def body(self):
        return self.lines()[-1]["payload"]["body"]

    def drain(self, state="published", code=None):
        """What the hub's drainer does: a receipt, then the line leaves unless retryable."""
        lines = self.lines()
        with open(self.root / "receipts.jsonl", "a") as fh:
            for line in lines:
                fh.write(json.dumps({"line_id": line["line_id"], "state": state,
                                     **({"code": code} if code else {})}) + "\n")
        if state in ("published", "refused"):
            if state == "published":
                self.hub.item.update(body=lines[-1]["payload"]["body"], version=self.hub.item["version"] + 1)
            (self.root / "outbox.jsonl").write_text("")

    def disk_text(self):
        """Every byte the node holds, apart from the inbox's and meeting tool's own files."""
        return "\n".join(
            p.read_text(errors="ignore") for p in self.root.rglob("*")
            if p.is_file() and not {"meetings", "inbox-state"} & set(p.relative_to(self.root).parts))
