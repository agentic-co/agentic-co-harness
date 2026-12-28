import json
import subprocess

import pytest

from agentco_harness.feeds import (FeedFailure, FeedResult, PreflightFailure,
                                   PreflightOk, build_command, load_profile,
                                   preflight, run_feed)
from agentco_harness.feeds.profile import TEMPLATES_DIR


@pytest.fixture
def profile():
    return load_profile(TEMPLATES_DIR / "slack.yaml")


def cp(out="", rc=0, err=""):
    return subprocess.CompletedProcess([], rc, out, err)


GOOD = {"items": [{"source": "a", "summary": "b"}]}
CONNECTED = "plugin:slack:slack: https://x - ✓ Connected\n"


def stub(list_out=CONNECTED, run_out=None, calls=None):
    def run(argv, **kw):
        if calls is not None:
            calls.append((argv, kw))
        assert isinstance(argv, list)
        if argv[-2:] == ["mcp", "list"]:
            return cp(list_out)
        return cp(run_out if run_out is not None else json.dumps({"result": json.dumps(GOOD)}))
    return run


def test_command_shape(profile, tmp_path):
    import dataclasses
    bound = tmp_path / "bound"
    bound.mkdir()
    (bound / ".envrc").write_text("")
    profile = dataclasses.replace(profile, workdir=str(bound))
    cmd = build_command(profile)
    assert cmd[:4] == ["direnv", "exec", profile.workdir, "claude"]
    assert cmd[cmd.index("--allowedTools") + 1] == ",".join(profile.allowed_tools)
    assert cmd[cmd.index("--disallowedTools") + 1] == ",".join(profile.denied_tools)
    assert "--output-format" in cmd and "--max-turns" in cmd
    assert "--dangerously-skip-permissions" not in cmd
    assert "--strict-mcp-config" not in cmd  # no --mcp-config => would drop all MCP
    assert "--mcp-config" not in cmd
    blob = " ".join(cmd)
    for banned in ("Bash", "Write", "Edit"):
        assert banned not in cmd and f"{banned}," not in blob


def test_hostile_prompt_goes_to_stdin_not_argv(profile):
    hostile = "$(touch /tmp/pwn); `id` | rm -rf / && echo \"x\"\n"
    calls = []
    res = run_feed(profile, hostile, run_cmd=stub(calls=calls))
    assert isinstance(res, FeedResult) and res.data == GOOD
    run_call = [c for c in calls if c[0][-2:] != ["mcp", "list"]][0]
    assert hostile not in " ".join(run_call[0])
    assert run_call[1]["input"] == hostile
    assert all(isinstance(a, str) for c in calls for a in c[0])
    assert all("shell" not in c[1] for c in calls)


def test_no_shell_in_default_runner():
    import inspect
    import importlib
    pf = importlib.import_module("agentco_harness.feeds.preflight")
    src = inspect.getsource(pf.default_run)
    assert "shell=False" in src and "shell=True" not in src


@pytest.mark.parametrize("line,reason", [
    ("plugin:slack:slack: - ⚠ Needs authentication\n", "needs auth"),
    ("plugin:slack:slack: - ✗ Failed to connect\n", "not connected"),
    ("plugin:slack:slack: - session expired, SSO\n", "SSO expired"),
    ("other: - ✓ Connected\n", "not listed"),
    ("", "not listed"),
])
def test_preflight_failure_not_exception(profile, line, reason):
    r = preflight(profile, stub(list_out=line))
    assert isinstance(r, PreflightFailure) and not r.ok
    assert reason.lower() in r.reason.lower()
    assert profile.refresh_hint in r.notice() or reason == "not listed"


def test_preflight_ok(profile):
    assert isinstance(preflight(profile, stub()), PreflightOk)


def test_preflight_command_failure_and_timeout(profile):
    r = preflight(profile, lambda a, **k: cp("", rc=1, err="boom"))
    assert isinstance(r, PreflightFailure)

    def to(a, **k):
        raise subprocess.TimeoutExpired(a, 1)
    assert isinstance(preflight(profile, to), PreflightFailure)

    def nf(a, **k):
        raise FileNotFoundError("direnv")
    assert isinstance(preflight(profile, nf), PreflightFailure)


def test_run_stops_at_preflight_failure_without_running_claude(profile):
    calls = []
    r = run_feed(profile, "p", run_cmd=stub(list_out="", calls=calls))
    assert isinstance(r, PreflightFailure)
    assert all(c[0][-2:] == ["mcp", "list"] for c in calls)


@pytest.mark.parametrize("out", [
    "not json at all",
    "",
    json.dumps([1, 2]),
    json.dumps({"result": "plain prose, no json"}),
    json.dumps({"result": ""}),
    json.dumps({"is_error": True, "result": "auth"}),
    json.dumps({"result": json.dumps({"items": "nope"})}),
    json.dumps({"result": json.dumps({"nothing": []})}),
    json.dumps({"structured_output": {"items": [{"source": "a"}]}}),
])
def test_bad_output_is_failure_not_pass(profile, out):
    r = run_feed(profile, "p", run_cmd=stub(run_out=out))
    assert isinstance(r, FeedFailure) and not r.ok


def test_nonzero_exit_and_timeout_are_failures(profile):
    def run(argv, **kw):
        return cp(CONNECTED) if argv[-2:] == ["mcp", "list"] else cp("", rc=2, err="x")
    assert isinstance(run_feed(profile, "p", run_cmd=run), FeedFailure)

    def run2(argv, **kw):
        if argv[-2:] == ["mcp", "list"]:
            return cp(CONNECTED)
        raise subprocess.TimeoutExpired(argv, 1)
    assert isinstance(run_feed(profile, "p", run_cmd=run2), FeedFailure)


def test_structured_output_and_fenced_json_accepted(profile):
    r = run_feed(profile, "p", run_cmd=stub(run_out=json.dumps({"structured_output": GOOD})))
    assert isinstance(r, FeedResult)
    fenced = "```json\n" + json.dumps(GOOD) + "\n```"
    r = run_feed(profile, "p", run_cmd=stub(run_out=json.dumps({"result": fenced})))
    assert isinstance(r, FeedResult) and r.data == GOOD


def test_no_envrc_means_no_direnv(profile, tmp_path):
    """A workdir with no .envrc above it has no account to load: run claude directly."""
    import dataclasses
    from agentco_harness.feeds.profile import account_launcher
    plain = tmp_path / "plain"
    plain.mkdir()
    assert account_launcher(str(plain)) == []
    assert build_command(dataclasses.replace(profile, workdir=str(plain)))[0] == "claude"
    (tmp_path / ".envrc").write_text("")          # a parent's .envrc binds it too
    assert account_launcher(str(plain)) == ["direnv", "exec", str(plain)]


def test_a_run_announces_its_start_and_end_without_content(profile, capsys):
    run_feed(profile, "SECRET-PROMPT", what="inbox read",
             run_cmd=stub(run_out=json.dumps({"is_error": True, "result": "SECRET-DETAIL"})))
    err = capsys.readouterr().err.splitlines()
    assert err[0] == f"[feed] {profile.name}: inbox read\u2026"
    assert err[1].startswith(f"[feed] {profile.name}: inbox read failed: claude reported an error in ")
    assert len(err) == 2 and "SECRET" not in "".join(err)


def test_a_good_run_ends_ok(profile, capsys):
    assert run_feed(profile, "p", run_cmd=stub(run_out=json.dumps({"structured_output": GOOD}))).ok
    assert " ok in " in capsys.readouterr().err.splitlines()[-1]
