"""Runtime shims: one hook payload in, at most one event appended, exit 0 always (DESIGN 8.1)."""

from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any

from . import log
from .config import Config
from .markers import apply_markers
from .store import StateDir, write_atomic


def _last_assistant(transcript: str | None) -> str:
    """The text of the last assistant message in a Claude Code transcript (JSONL)."""
    if not transcript:
        return ""
    text = ""
    try:
        with open(transcript, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(d, dict) or d.get("type") != "assistant":
                    continue
                content = (d.get("message") or {}).get("content")
                if isinstance(content, str):
                    parts = [content]
                elif isinstance(content, list):
                    parts = [x.get("text", "") for x in content if isinstance(x, dict) and x.get("type") == "text"]
                else:
                    parts = []
                joined = "\n".join(p for p in parts if p)
                if joined.strip():
                    text = joined
    except OSError:
        return ""
    return text


class _Turns:
    """Per-session turn counter: Claude Code payloads carry no turn id, so the shim numbers prompts."""

    def __init__(self, sd: StateDir, runtime: str, session: str) -> None:
        h = hashlib.sha256(session.encode()).hexdigest()[:16]
        self.path = os.path.join(sd.path, "hooks", f"{runtime}-{h}.json")

    def current(self) -> int:
        try:
            with open(self.path, encoding="utf-8") as f:
                return int(json.load(f)["n"])
        except (OSError, ValueError, KeyError, TypeError):
            return 0

    def next(self) -> int:
        n = self.current() + 1
        write_atomic(self.path, json.dumps({"n": n}))
        return n


def map_claude(p: dict[str, Any], sd: StateDir, cfg: Config, now: float) -> dict[str, Any] | None:
    name, sid = p.get("hook_event_name"), p.get("session_id")
    if not isinstance(name, str) or not isinstance(sid, str) or not sid:
        return None
    base = {"v": 1, "t": now, "session": sid}
    turns = _Turns(sd, "claude", sid)
    if name == "UserPromptSubmit":
        n = turns.next()
        return dict(base, kind="turn_started", run=str(n), eid=f"claude|{sid}|prompt|{n}")
    n = turns.current()
    if name == "Stop":
        text = p.get("last_assistant_message")
        if not isinstance(text, str):
            text = _last_assistant(p.get("transcript_path"))
        marker, due = apply_markers(text, now, cfg.markers, cfg.require_marker)
        ev = dict(base, kind="turn_ended", run=str(n), marker=marker, eid=f"claude|{sid}|stop|{n}")
        if due is not None:
            ev["due"] = due
        return ev
    if name == "StopFailure":
        err = str(p.get("error") or "")
        if p.get("error_details"):
            err = f"{err}: {p['error_details']}" if err else str(p["error_details"])
        return dict(base, kind="run_failed", run=str(n), error=err, eid=f"claude|{sid}|fail|{n}")
    if name == "PostToolUse":
        tid = p.get("tool_use_id")
        if not isinstance(tid, str) or not tid:
            return None
        return dict(base, kind="progress", source="tool", eid=f"claude|{sid}|tool|{tid}")
    if name in ("SubagentStart", "SubagentStop"):
        aid = p.get("agent_id")
        if not isinstance(aid, str) or not aid:
            return None
        if name == "SubagentStart":
            return dict(base, kind="work_started", work=aid, wkind="subagent", label=str(p.get("agent_type", "")),
                        eid=f"claude|{sid}|substart|{aid}")
        return dict(base, kind="work_ended", work=aid, eid=f"claude|{sid}|substop|{aid}")
    if name == "SessionEnd":
        return dict(base, kind="session_closed", reason=str(p.get("reason", "")), eid=f"claude|{sid}|end|{n}")
    return None


def map_codex(p: dict[str, Any], sd: StateDir, cfg: Config, now: float) -> dict[str, Any] | None:
    # notify program: {"type": "agent-turn-complete", "thread-id", "turn-id", "last-assistant-message", ...}
    if p.get("type") == "agent-turn-complete":
        sid, run = p.get("thread-id"), p.get("turn-id")
        if not isinstance(sid, str) or not sid or not isinstance(run, str) or not run:
            return None
        marker, due = apply_markers(p.get("last-assistant-message"), now, cfg.markers, cfg.require_marker)
        ev = {"v": 1, "t": now, "session": sid, "kind": "turn_ended", "run": run, "marker": marker,
              "eid": f"codex|{sid}|done|{run}"}
        if due is not None:
            ev["due"] = due
        return ev
    # hooks: the Claude Code payload shape (hook_event_name, session_id), plus turn_id where Codex sends one
    name, sid = p.get("hook_event_name"), p.get("session_id")
    if not isinstance(name, str) or not isinstance(sid, str) or not sid:
        return None
    run = str(p.get("turn_id") or "")
    base = {"v": 1, "t": now, "session": sid}
    if name == "Stop" and run:
        marker, due = apply_markers(p.get("last_assistant_message"), now, cfg.markers, cfg.require_marker)
        ev = dict(base, kind="turn_ended", run=run, marker=marker, eid=f"codex|{sid}|done|{run}")
        if due is not None:
            ev["due"] = due
        return ev
    if name == "PostModelRequest" and p.get("outcome") == "failed" and run:
        return dict(base, kind="run_failed", run=run, error=str(p.get("error") or ""), eid=f"codex|{sid}|fail|{run}")
    if name in ("SubagentStart", "SubagentStop"):
        aid = p.get("agent_id")
        if not isinstance(aid, str) or not aid:
            return None
        if name == "SubagentStart":
            return dict(base, kind="work_started", work=aid, wkind="subagent", label=str(p.get("agent_type", "")),
                        eid=f"codex|{sid}|substart|{aid}")
        return dict(base, kind="work_ended", work=aid, eid=f"codex|{sid}|substop|{aid}")
    if name == "SessionEnd":
        return dict(base, kind="session_closed", reason=str(p.get("reason", "")), eid=f"codex|{sid}|end")
    return None


MAPPERS = {"claude": map_claude, "codex": map_codex}


def run_hook(runtime: str, raw: str, sd: StateDir, cfg: Config, now: float | None = None) -> dict[str, Any] | None:
    """Map one payload and append it. Never raises for a bad payload: the shim must not break the agent."""
    try:
        p = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(p, dict):
        return None
    ev = MAPPERS[runtime](p, sd, cfg, time.time() if now is None else now)
    if ev is not None:
        log.append(sd.events, [ev])
    return ev
