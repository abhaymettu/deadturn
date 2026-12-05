"""State directory, fold cache, outbox and at-most-once delivery. The only writer of the log besides the shims."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from . import log
from .core import Policy, State, dumps, fold

EXEC_TIMEOUT_S = 30.0
MAX_AGE_S = 600.0  # [exec] max_age_s: an older action is recorded failed, never run (C46b)
EDIT_HOLD_S = 3600.0  # a policy edit fires at once the timers it makes due within this hour before it (C46b)
CHUNK = 1 << 20
RECOVERY_TYPES = ("retry", "continue", "resend")


class StateDirError(Exception):
    pass


def default_dir() -> str:
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(base, "deadturn")


def write_atomic(path: str, text: str) -> None:
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def policy_hash(p: Policy) -> str:
    return hashlib.sha256(dumps(p.to_dict()).encode()).hexdigest()[:16]


class StateDir:
    def __init__(self, path: str | None = None) -> None:
        self.path = path or os.environ.get("DEADTURN_STATE_DIR") or default_dir()
        try:
            for sub in ("", "claims", "cursors", "hooks"):
                os.makedirs(os.path.join(self.path, sub), exist_ok=True)
            probe = os.path.join(self.path, ".write-probe")
            with open(probe, "w") as f:
                f.write("ok")
            os.unlink(probe)
            for name in ("events.jsonl", "outbox.jsonl"):  # files that already exist must take appends (C49)
                if os.path.exists(os.path.join(self.path, name)):
                    os.close(os.open(os.path.join(self.path, name), os.O_WRONLY | os.O_APPEND))
        except OSError as e:
            raise StateDirError(f"state directory {self.path} is not writable: {e.strerror}") from None
        self.events = os.path.join(self.path, "events.jsonl")
        self.state = os.path.join(self.path, "state.json")
        self.outbox = os.path.join(self.path, "outbox.jsonl")
        self.claims = os.path.join(self.path, "claims")
        self.cursors = os.path.join(self.path, "cursors")
        self.lock = os.path.join(self.path, "scan.lock")
        self.edit = os.path.join(self.path, "policy-edit.json")
        self.folded_to = 0  # set by load: how far a cache rejected only for its policy had folded the log

    # ---- fold cache ----
    def _tail(self, offset: int) -> str:
        """sha256 of the whole log prefix the cache covers: any other log, or a rewritten one, fails this check
        (C47). One sequential read per scan, far cheaper than the fold it saves."""
        h = hashlib.sha256()
        try:
            with open(self.events, "rb") as f:
                left = offset
                while left > 0:
                    chunk = f.read(min(CHUNK, left))
                    if not chunk:
                        break
                    h.update(chunk)
                    left -= len(chunk)
        except FileNotFoundError:
            return ""
        return h.hexdigest()[:16]

    def load(self, p: Policy, any_policy: bool = False) -> tuple[State, int, int]:
        """(state, offset, bad lines). A missing, unparsable or stale cache is rebuilt from the log (C47).
        `any_policy` accepts a cache folded under another policy (status while a scan holds the lock)."""
        self.folded_to = 0
        try:
            size = os.path.getsize(self.events)
        except FileNotFoundError:
            size = 0
        try:
            with open(self.state, encoding="utf-8") as f:
                d = json.load(f)
            off = d["offset"]
            if not (isinstance(off, int) and 0 <= off <= size and d["tail"] == self._tail(off)):
                raise ValueError("stale")
            if d["policy"] != policy_hash(p) and not any_policy:
                self.folded_to = off
                raise ValueError("policy changed")
            return State.from_dict(d["state"]), off, int(d["bad"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return State(hold=self._edit_hold(p)), 0, 0

    def _edit_hold(self, p: Policy) -> list[float] | None:
        """The hold of the last policy edit to this policy, so a lost cache rebuilds the state that edit made."""
        try:
            with open(self.edit, encoding="utf-8") as f:
                d = json.load(f)
            if d["policy"] == policy_hash(p) and not self.folded_to:
                return [float(d["hold"][0]), float(d["hold"][1])]
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            pass
        return None

    def save(self, st: State, offset: int, bad: int, p: Policy) -> None:
        write_atomic(self.state, json.dumps({"offset": offset, "tail": self._tail(offset), "bad": bad,
                                             "policy": policy_hash(p), "state": st.to_dict()},
                                            sort_keys=True, separators=(",", ":")))

    def _outbox_ids(self) -> set[str]:
        ids = set()
        try:
            with open(self.outbox, encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        ids.add(json.loads(line)["id"])
                    except (ValueError, KeyError, TypeError):
                        continue
        except FileNotFoundError:
            pass
        return ids

    def fold_new(self, p: Policy, now: float | None = None) -> tuple[State, list[dict[str, Any]], int]:
        """Fold events past the cached offset; append new actions to the outbox. Returns (state, new actions, bad).
        After a policy edit the whole log is refolded under the new policy, every timer due in the hour before the
        edit (`now`) held and fired at the edit; an action already in the outbox, or decided before that hour, is
        dropped, and the rest go out (C46b)."""
        st, off, bad = self.load(p)
        refold = off == 0 and self.folded_to > 0
        if refold:
            t = round(float(time.time() if now is None else now), 3)  # as the log stores the tick at `now`
            st.hold = [t - EDIT_HOLD_S, t]
            write_atomic(self.edit, json.dumps({"policy": policy_hash(p), "hold": st.hold}))
        start = st.hold[0] if st.hold is not None else None
        r = log.Reader(self.events, off)
        st, acts = fold(r, p, st)
        if start is not None and acts:
            have = self._outbox_ids()
            past = {a["id"] for a in acts if a["t"] < start and a["id"] not in have}  # history: never sent
            acts = [a for a in acts if a["id"] not in have and a["t"] >= start and a.get("action") not in past]
        if acts:  # outbox first: a crash before the cache save refolds and re-appends, and claims dedupe (C46c)
            with open(self.outbox, "a+b") as f:
                f.seek(0, os.SEEK_END)
                torn = False
                if f.tell() > 0:
                    f.seek(-1, os.SEEK_END)
                    torn = f.read(1) != b"\n"
                f.write((b"\n" if torn else b"") + "".join(dumps(a) + "\n" for a in acts).encode())
        self.save(st, r.offset, bad + r.bad, p)
        return st, acts, bad + r.bad + r.torn

    # ---- cursors ----
    def cursor(self, name: str) -> Any:
        try:
            with open(os.path.join(self.cursors, name), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def save_cursor(self, name: str, cur: Any) -> None:
        write_atomic(os.path.join(self.cursors, name), json.dumps(cur, sort_keys=True))


def render(action: dict[str, Any], templates: dict[str, str]) -> dict[str, Any]:
    tpl = templates.get(action["type"])
    if not tpl:
        return action
    try:
        msg = tpl.format_map({k: v for k, v in action.items()})
    except (KeyError, ValueError, IndexError):
        msg = tpl
    return dict(action, message=msg)


def run_exec(command: list[str], payload: str, timeout: float) -> tuple[bool, str]:
    try:
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
    except OSError as e:
        return False, f"exec failed: {e.strerror}"
    try:
        out, err = proc.communicate(payload.encode(), timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.communicate()
        return False, f"timed out after {int(timeout)} s"
    note = (err or out or b"").decode(errors="replace").strip().splitlines()
    return proc.returncode == 0, (f"exit {proc.returncode}" + (f": {note[-1][:200]}" if note else ""))


def deliver(sd: StateDir, command: list[str] | None, templates: dict[str, str] | None = None,
            timeout: float = EXEC_TIMEOUT_S, clock: Any = time.time, max_age: float = MAX_AGE_S,
            st: State | None = None) -> int:
    """Run the exec command once per outbox action: only the creator of claims/<id> (a hard link that fails if it exists) runs it.
    An action emitted more than `max_age` s ago (a backlog from before [exec] was set, or history refolded under
    an edited policy) is claimed and recorded as failed without running (C46b). With `st`, the folded state, a
    retry, continue or resend runs only while its session still awaits it (its id in that session's recovery);
    one the session has moved past is recorded as failed, so it never races a live turn."""
    if not command:
        return 0
    try:
        with open(sd.outbox, encoding="utf-8") as f:
            lines = f.readlines()
    except FileNotFoundError:
        return 0
    ran = 0
    for line in lines:
        if not line.endswith("\n"):
            continue
        try:
            act = json.loads(line)
        except ValueError:
            continue
        claim = os.path.join(sd.claims, act["id"])
        if os.path.exists(claim):
            continue
        age = float(clock()) - float(act.get("t", 0.0))
        sess = st.sessions.get(act["session"]) if st is not None else None
        about = act.get("action") if act["type"] == "notify" else None
        if age > max_age:
            note = f"stale: emitted {int(age)} s ago, past max_age_s {int(max_age)}; not run"
        elif isinstance(about, str) and _claim_note(sd, about) == NOT_RUN:
            note = f"about a recovery action that never ran ({about}); not sent"
        elif st is not None and act["type"] in RECOVERY_TYPES and (sess is None or act["id"] not in sess.recovery):
            note = "superseded: the session moved on before delivery; not run"
        else:
            note = ""
        if not _claim(claim, NOT_RUN if note else ""):
            continue
        if note:
            ok = False
        else:
            ok, note = run_exec(command, dumps(render(act, templates or {})) + "\n", timeout)
            ran += 1
        log.append(sd.events, [{"v": 1, "eid": f"result|{act['id']}", "t": clock(), "kind": "action_result",
                                "session": act["session"], "action": act["id"], "ok": ok, "note": note}])
    return ran


NOT_RUN = "not run"  # written into a claim whose action was recorded without running


def _claim(path: str, note: str) -> bool:
    """Create the claim with its decision already in it (a hard link of a written temp file fails if the claim
    exists), so a worker that sees the claim of a recovery action also sees whether it ran (C46, C46b)."""
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(note)
    try:
        os.link(tmp, path)
        return True
    except FileExistsError:
        return False
    finally:
        os.unlink(tmp)


def _claim_note(sd: StateDir, aid: str) -> str:
    try:
        with open(os.path.join(sd.claims, os.path.basename(aid)), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def try_lock(path: str) -> int | None:
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def warn(msg: str) -> None:
    print(f"deadturn: {msg}", file=sys.stderr)
