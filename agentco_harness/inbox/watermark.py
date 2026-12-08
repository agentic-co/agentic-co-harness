"""File-backed cursors with stage/commit semantics.

One cursor per (source, container), plus independent cursors per thread.
``stage()`` records a pending cursor in memory; ``commit()`` persists all
staged cursors atomically (tmp file + rename). Call ``commit()`` only after
your own output is durably written: a crash before commit leaves the stored
cursor untouched, so the same items are re-read.

Single-writer assumption: exactly one process uses a given store file at a
time. There is no locking; concurrent writers can lose updates.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


def _key(source: str, container: str, thread: str | None) -> str:
    return "\x1f".join([source, container] + ([thread] if thread is not None else []))


class WatermarkStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._staged: dict[str, str] = {}

    def _load(self) -> dict[str, str]:
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}

    def get(self, source: str, container: str, thread: str | None = None) -> str | None:
        """Last committed cursor (staged values are not visible)."""
        return self._load().get(_key(source, container, thread))

    def stage(
        self, source: str, container: str, cursor: str, thread: str | None = None
    ) -> None:
        self._staged[_key(source, container, thread)] = cursor

    def commit(self) -> None:
        if not self._staged:
            return
        data = self._load()
        data.update(self._staged)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True))
        os.replace(tmp, self.path)
        self._staged.clear()
