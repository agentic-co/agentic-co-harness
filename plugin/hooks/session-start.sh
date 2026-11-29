#!/bin/sh
# SessionStart hook. FAIL OPEN: prints nothing and exits 0 whenever anything is
# missing or broken. A briefing is a convenience; it must never block a session.
#
# Two sources, first one that yields output wins:
#   1. the hub's own session hook (`python -m agentco.hook`), when AGENTCO_ACTOR
#      is set and `agentco` is on PATH. It prints the SessionStart JSON itself.
#   2. `agentic-co me --limit 5`, when AGENTIC_CO_CONFIG is set and
#      `agentic-co` is on PATH, wrapped as SessionStart additionalContext.
#
# The Python that runs each is the interpreter named in that command's own
# shebang, so this works for any venv without knowing where it lives.

trap 'exit 0' EXIT

interpreter_of() {
  bin=$(command -v "$1" 2>/dev/null) || return 1
  [ -n "$bin" ] || return 1
  first=$(head -n 1 "$bin" 2>/dev/null) || return 1
  case "$first" in
    '#!'*) py=${first#\#!}; py=${py%% *} ;;
    *) return 1 ;;
  esac
  [ -x "$py" ] || return 1
  case "$py" in */sh|*/bash|*/env) return 1 ;; esac
  printf '%s' "$py"
}

if [ -n "${AGENTCO_ACTOR:-}" ]; then
  if py=$(interpreter_of agentco); then
    out=$("$py" -m agentco.hook 2>/dev/null) && [ -n "$out" ] && {
      printf '%s\n' "$out"
      exit 0
    }
  fi
fi

if [ -n "${AGENTIC_CO_CONFIG:-}" ]; then
  if py=$(interpreter_of agentic-co); then
    out=$(agentic-co me --limit 5 2>/dev/null) || exit 0
    case "$out" in ''|*"Nothing depends on you"*) exit 0 ;; esac
    printf '%s' "$out" | "$py" -c '
import json, sys
text = sys.stdin.read().strip()
if text:
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
          "additionalContext": "agentic-co: your queue\n" + text}}))
' 2>/dev/null
  fi
fi
exit 0
