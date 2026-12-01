"""The adapter's real output schema through the real runner path.

The live run that exposed this: B3's tests stubbed ``feed_run`` and so bypassed
the runner's schema validation entirely, while B2's tests never used a union
type. Neither suite alone could see that ``"type": ["string", "null"]`` crashed
the validator. Only the subprocess is stubbed here.
"""
import json
import subprocess
from dataclasses import replace

import pytest

from agentco_harness.ext.slack_inbox import OUTPUT_SCHEMA
from agentco_harness.feeds import FeedFailure, FeedResult, load_profile, run_feed
from agentco_harness.feeds.profile import TEMPLATES_DIR
from agentco_harness.feeds.runner import _check

CONNECTED = "plugin:slack:slack: https://x - ✓ Connected\n"
ROW = {"id": "1.1", "author": "U1", "ts": "1.1", "permalink": "", "text": "synthetic"}


def cp(out="", rc=0):
    return subprocess.CompletedProcess([], rc, out, "")


@pytest.fixture
def profile():
    p = load_profile(TEMPLATES_DIR / "slack.yaml")
    return replace(p, output_schema=OUTPUT_SCHEMA) if hasattr(p, "__dataclass_fields__") else p


def stub(run_out):
    def run(argv, **kw):
        return cp(CONNECTED) if argv[-2:] == ["mcp", "list"] else cp(run_out)
    return run


def envelope(**kw):
    return json.dumps({"is_error": False, **kw})


GOOD = {"items": [ROW], "next_cursor": None}


@pytest.mark.parametrize("value,ok", [(None, True), ("tok", True), (3, False), ([], False)])
def test_union_type_string_or_null(value, ok):
    schema = {"type": ["string", "null"]}
    assert (_check(schema, value) is None) is ok


def test_raw_row_schema_passes_real_validator():
    raw = {**ROW, "thread_ts": "1.0", "channel": "C1", "permalink": ""}
    assert _check(OUTPUT_SCHEMA, {"items": [raw], "next_cursor": None}) is None
    assert "mentions_me" not in OUTPUT_SCHEMA["properties"]["items"]["items"]["properties"]
    bad = {k: v for k, v in raw.items() if k != "text"}
    assert _check(OUTPUT_SCHEMA, {"items": [bad]}) is not None


def test_union_type_does_not_crash_on_nested_use():
    assert _check(OUTPUT_SCHEMA, GOOD) is None
    assert _check(OUTPUT_SCHEMA, {"items": [ROW], "next_cursor": "abc"}) is None
    assert _check(OUTPUT_SCHEMA, {"items": [ROW], "next_cursor": 5}) is not None


@pytest.mark.parametrize("out", [
    envelope(structured_output=GOOD),
    envelope(result="```json\n" + json.dumps(GOOD) + "\n```"),
    envelope(result="Here is the page.\n" + json.dumps(GOOD) + "\nDone."),
    envelope(result=json.dumps(GOOD)),
])
def test_every_extraction_rung_yields_a_result(profile, out):
    res = run_feed(profile, "p", run_cmd=stub(out))
    assert isinstance(res, FeedResult) and res.data["items"][0]["id"] == "1.1"


@pytest.mark.parametrize("out", [
    envelope(result="I cannot do that."),                     # prose, no JSON at all
    envelope(result='{"items": "not-a-list"}'),               # wrong shape
    envelope(structured_output={"next_cursor": None}),        # missing required items
])
def test_bad_output_is_a_failure_never_an_exception(profile, out):
    res = run_feed(profile, "p", run_cmd=stub(out))
    assert isinstance(res, FeedFailure)


def test_validator_crash_is_a_failure_not_an_exception(profile, monkeypatch):
    import agentco_harness.feeds.runner as r

    def boom(*a, **k):
        raise TypeError("unhashable type: 'list'")

    monkeypatch.setattr(r, "_check", boom)
    res = run_feed(profile, "p", run_cmd=stub(envelope(structured_output=GOOD)))
    assert isinstance(res, FeedFailure) and "crashed" in res.reason
