import copy
from pathlib import Path

import pytest
import yaml

from agentco_harness.feeds import FeedProfile, ProfileError, load_profile
from agentco_harness.feeds.profile import TEMPLATES_DIR, WRITE_VERBS

P = "mcp__plugin_x_x__"


def base(**over):
    d = {
        "name": "t", "kind": "slack", "workdir": "/w", "mcp_server": "plugin:x:x",
        "allowed_tools": [P + "read_channel"], "denied_tools": [P + "send_message"],
        "output_schema": {"type": "object"},
    }
    d.update(over)
    return d


def test_slack_template_loads_and_validates():
    p = load_profile(TEMPLATES_DIR / "slack.yaml")
    assert p.kind == "slack" and p.data_class == "CONFIDENTIAL"
    assert len(p.allowed_tools) == 8 and len(p.denied_tools) == 15
    assert not set(p.allowed_tools) & set(p.denied_tools)


def test_wildcard_rejected():
    with pytest.raises(ProfileError, match="wildcard"):
        FeedProfile.from_dict(base(allowed_tools=[P + "*"]))
    with pytest.raises(ProfileError, match="wildcard"):
        FeedProfile.from_dict(base(denied_tools=["mcp__*"]))


@pytest.mark.parametrize("verb", [v for v in WRITE_VERBS])
def test_every_write_verb_rejected_without_ack(verb):
    tool = f"{P}slack_{verb}_thing"
    with pytest.raises(ProfileError, match="write-capable"):
        FeedProfile.from_dict(base(allowed_tools=[tool]))
    ok = FeedProfile.from_dict(base(allowed_tools=[tool],
                                    write_allowed_ack={tool: "reviewed, needed"}))
    assert tool in ok.allowed_tools


def test_camelcase_write_verb_rejected():
    with pytest.raises(ProfileError, match="write-capable"):
        FeedProfile.from_dict(base(allowed_tools=["mcp__j__j__getTransitionsForIssue"]))


def test_empty_ack_reason_not_enough():
    t = P + "send_message"
    with pytest.raises(ProfileError):
        FeedProfile.from_dict(base(allowed_tools=[t], write_allowed_ack={t: " "}))


@pytest.mark.parametrize("tool", ["Bash", "Write", "Edit", "Bash(rm:*)"])
def test_builtins_rejected(tool):
    with pytest.raises(ProfileError):
        FeedProfile.from_dict(base(allowed_tools=[tool]))


def test_dangerous_flag_rejected_anywhere():
    with pytest.raises(ProfileError, match="dangerously"):
        FeedProfile.from_dict(base(refresh_hint="run claude --dangerously-skip-permissions"))
    with pytest.raises(ProfileError, match="dangerously"):
        FeedProfile.from_dict(base(output_schema={"description": "--dangerously-skip-permissions"}))


def test_denied_required():
    with pytest.raises(ProfileError, match="denied_tools"):
        FeedProfile.from_dict(base(denied_tools=[]))


def test_allowed_denied_overlap_rejected():
    with pytest.raises(ProfileError, match="both"):
        FeedProfile.from_dict(base(denied_tools=[P + "read_channel"]))


@pytest.mark.parametrize("kind", ["jira", "teams", "ado"])
def test_placeholder_templates_refuse_until_filled_then_validate(kind):
    path = TEMPLATES_DIR / f"{kind}.yaml"
    assert "UNVERIFIED" in path.read_text()
    with pytest.raises(ProfileError):
        load_profile(path)
    raw = yaml.safe_load(path.read_text())
    raw["allowed_tools"] = [f"mcp__srv__get_{kind}_items"]
    raw["denied_tools"] = [f"mcp__srv__create_{kind}_item"]
    assert FeedProfile.from_dict(raw).kind == kind


def test_data_class_default_and_validation():
    assert FeedProfile.from_dict(base()).data_class == "CONFIDENTIAL"
    with pytest.raises(ProfileError):
        FeedProfile.from_dict(base(data_class="SECRET"))
