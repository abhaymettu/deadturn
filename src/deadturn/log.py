"""The event log: append under flock, read from a byte offset, skip and count torn or invalid lines."""

from __future__ import annotations

import fcntl
import json
import os
from typing import Any, Iterator

from .core import dumps, scrub, shallow


def append(path: str, events: list[dict[str, Any]]) -> None:
    """Append events as canonical lines under an exclusive flock. A torn last line is closed off first."""
    if not events:
        return
    data = "".join(dumps(scrub(e)) + "\n" for e in events).encode()  # a cut character never fails a write
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        size = os.fstat(fd).st_size
        if size:
            os.lseek(fd, size - 1, os.SEEK_SET)
            if os.read(fd, 1) != b"\n":
                data = b"\n" + data
        os.write(fd, data)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


class Reader:
    """Read events from `offset`. `bad` counts complete lines that did not parse; `torn` is set when the final line
    has no newline (it is skipped and not consumed, so a later pass sees it once the writer closes it off)."""

    def __init__(self, path: str, offset: int = 0, end: int | None = None) -> None:
        self.path, self.offset, self.bad, self.torn, self.end = path, offset, 0, False, end

    def __iter__(self) -> Iterator[dict[str, Any]]:
        try:
            f = open(self.path, "rb")
        except FileNotFoundError:
            return
        with f:
            f.seek(self.offset)
            for raw in f:
                if self.end is not None and self.offset >= self.end:
                    return
                if not raw.endswith(b"\n"):
                    self.torn = True
                    return
                self.offset += len(raw)
                try:
                    ev = json.loads(raw)
                except (ValueError, UnicodeDecodeError, RecursionError):
                    self.bad += 1
                    continue
                if not isinstance(ev, dict) or not shallow(ev):
                    self.bad += 1
                    continue
                yield ev


def read_all(path: str) -> tuple[list[dict[str, Any]], int]:
    r = Reader(path)
    evs = list(r)
    return evs, r.bad + r.torn
