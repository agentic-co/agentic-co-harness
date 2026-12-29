"""PreToolUse hook: let a tool call through only if its name is listed in argv.

Run by file path with `python -I` (no package imports). Exit 0 allows the call;
exit 2 blocks it, and so does anything going wrong here. Permission settings on
the machine can widen an allow list but cannot overrule a blocking hook.

`--saved-results` also allows `Read` of a saved result of a listed tool: the CLI
writes a result too large for the context to `<project>/<id>/tool-results/` and
the run reads it from there. That id is not the run's session id when sessions
are not persisted, so the rule is the project directory and the tool's name.
"""

import json
import os
import sys

SAVED = "--saved-results"


def _saved_result(call, argv):
    project = os.path.realpath(os.path.dirname(call["transcript_path"]))
    path = os.path.realpath(call["tool_input"]["file_path"])
    folder, name = os.path.split(path)
    session, kind = os.path.split(folder)
    return (kind == "tool-results" and os.path.dirname(session) == project
            and any(name.startswith(tool.replace("__", "-") + "-") for tool in argv if tool.startswith("mcp__")))


def main(argv):
    try:
        call = json.load(sys.stdin)
        name = call["tool_name"]
        if name != SAVED and name in argv:
            return 0
        if name == "Read" and SAVED in argv and _saved_result(call, argv):
            return 0
    except Exception:  # noqa: BLE001 - fail closed
        pass
    print("blocked: this run may only use its listed tools", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
