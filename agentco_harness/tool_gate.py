"""PreToolUse hook: let a tool call through only if its name is listed in argv.

Run by file path with `python -I` (no package imports). Exit 0 allows the call;
exit 2 blocks it, and so does anything going wrong here. Permission settings on
the machine can widen an allow list but cannot overrule a blocking hook.
"""

import json
import sys


def main(argv):
    try:
        name = json.load(sys.stdin)["tool_name"]
        if name in argv:
            return 0
    except Exception:  # noqa: BLE001 - fail closed
        pass
    print("blocked: this run may only read", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
