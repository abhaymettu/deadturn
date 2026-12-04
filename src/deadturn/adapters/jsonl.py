"""The generic adapter: tail a file of schema-v1 events that any runner can print (DESIGN 8.1)."""

from __future__ import annotations

import hashlib
import os
from typing import Any

from .. import log
from ..core import invalid, scrub

MARK = 4096  # the file's first and the cursor's last MARK bytes must be unchanged for the cursor to hold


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
        if not isinstance(off, int) or off > st.st_size or cur.get("ino", ino) != ino or cur.get("mark") != self._mark(off):
            off = 0  # truncated, replaced (rotation) or rewritten in place: read the file from its start (C50f)
        r = log.Reader(self.path, off)
        evs = [e for e in map(scrub, r) if invalid(e) is None]
        return evs, {"offset": r.offset, "ino": ino, "mark": self._mark(r.offset)}

    def _mark(self, off: Any) -> str:
        """Hash of the first MARK bytes and the MARK bytes before `off`: a runner that rewrites its file changes
        one of them (C50f). Two bounded reads per poll, whatever the file's size."""
        if not isinstance(off, int) or off <= 0:
            return ""
        try:
            with open(self.path, "rb") as f:
                head = f.read(min(off, MARK))
                f.seek(max(0, off - MARK))
                return hashlib.sha256(head + f.read(min(off, MARK))).hexdigest()[:16]
        except OSError:
            return ""
