"""The generic adapter: tail a file of schema-v1 events that any runner can print (DESIGN 8.1)."""

from __future__ import annotations

import hashlib
from typing import Any

from .. import log
from ..core import invalid


class JsonlAdapter:
    def __init__(self, path: str) -> None:
        self.path = path
        self.name = "jsonl-" + hashlib.sha256(path.encode()).hexdigest()[:12]

    def poll(self, cursor: Any) -> tuple[list[dict[str, Any]], Any]:
        off = cursor.get("offset", 0) if isinstance(cursor, dict) else 0
        r = log.Reader(self.path, off)
        evs = [e for e in r if invalid(e) is None]
        return evs, {"offset": r.offset}
