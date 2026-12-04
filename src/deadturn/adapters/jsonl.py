"""The generic adapter: tail a file of schema-v1 events that any runner can print (DESIGN 8.1)."""

from __future__ import annotations

import hashlib
import os
from typing import Any

from .. import log
from ..core import invalid


class JsonlAdapter:
    def __init__(self, path: str) -> None:
        self.path = path
        self.name = "jsonl-" + hashlib.sha256(path.encode()).hexdigest()[:12]

    def poll(self, cursor: Any) -> tuple[list[dict[str, Any]], Any]:
        cur = cursor if isinstance(cursor, dict) else {}
        try:
            st = os.stat(self.path)
            ino = [st.st_dev, st.st_ino]
        except OSError:
            return [], cur
        off = cur.get("offset", 0)
        if not isinstance(off, int) or off > st.st_size or cur.get("ino", ino) != ino:
            off = 0  # truncated or replaced (rotation): read the new file from its start (C50f)
        r = log.Reader(self.path, off)
        evs = [e for e in r if invalid(e) is None]
        return evs, {"offset": r.offset, "ino": ino}
