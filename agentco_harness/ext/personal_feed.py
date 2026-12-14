"""Extension module: importing it registers the ``knowledge_feed`` cycle handler.

Add ``agentco_harness.ext.personal_feed`` to ``extensions:`` in the node config,
then file a recurring bead ``{"type": "knowledge_feed", "feed_config": "/abs/path.yaml"}``.
The bead result is counts and codes only.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any

from ..knowledge_feed import load_config, run_knowledge_feed

TASK_TYPE = "knowledge_feed"
CONFIG_ENV = "AGENTIC_CO_KNOWLEDGE_FEED_CONFIG"


def handle_knowledge_feed(orch: Any, task: Any, now: datetime) -> bool:
    from ..beads import TaskStatus

    attempt = orch._claim(task, "knowledge-feed")
    if attempt is None:
        return False
    path = (task.metadata or {}).get("feed_config") or os.environ.get(CONFIG_ENV)
    try:
        if not path:
            raise ValueError(f"no config: set metadata.feed_config or {CONFIG_ENV}")
        result = run_knowledge_feed(load_config(path), now=now)
    except Exception as e:  # noqa: BLE001 - fail visibly, no content in the result
        orch.beads.report_result(task.id, attempt, TaskStatus.FAILED,
                                 result=json.dumps({"status": "failed", "code": type(e).__name__}))
        return False
    orch.beads.report_result(task.id, attempt, TaskStatus.DONE if result.ok else TaskStatus.FAILED,
                             result=result.payload())
    return result.ok


def register() -> None:
    from ..orchestrator import register_cycle_handler

    register_cycle_handler(TASK_TYPE, handle_knowledge_feed)


register()
