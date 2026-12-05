#!/usr/bin/env python3
"""Hand mutants M1 to M100 (DESIGN 13). Each breaks one claimed property; the claim tests named must fail on it.

usage: python3 tests/mutate.py [--workers N] [--only M7]
The unmutated suite must pass first. Each mutant runs in its own copy of src/ and tests/, and is killed when its
selected tests fail or time out. Every (old, new) edit must match its file exactly once, so a refactor that moves
the text fails loudly here instead of producing a silent no-op mutant.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
M, C, S = "core/machine.py", "core/classify.py", "store.py"
CF, CLI, PR, CN, JL = "config.py", "cli.py", "adapters/proc.py", "core/canon.py", "adapters/jsonl.py"
L, PO = "log.py", "core/policy.py"


def k(*ids: str) -> str:
    return " or ".join(f"{i}_" for i in ids)


# (id, description, [(file, old, new), ...], test selector[, platform]): a mutant with a platform edits code only
# that platform runs (M60: the /proc cwd read), so elsewhere no test can reach it and it is reported, not run.
MUTANTS = [
    ("M1", "fail-closed rules checked after retryable", [(C, """    # 3. Fail-closed: a retry cannot fix these.
    for cls, pattern in p.fail_closed:
        if _rx(pattern).search(text):
            return cls, False
""", ""), (C, """    # 5. Fail-open""", """    for cls, pattern in p.fail_closed:
        if _rx(pattern).search(text):
            return cls, False
    # 5. Fail-open""")], k("C11")),
    ("M2", "transient-first Cloudflare rule removed", [(C, "for cls, pattern in p.transient:",
                                                         "for cls, pattern in ():")], k("C10")),
    ("M3", "error text cut to 200 chars", [(C, 'text = error or ""', 'text = (error or "")[:200]')], k("C12")),
    ("M4", "structured oom checked after text", [(C, "    if oom is True:\n        return \"oom\", True\n", ""),
                                                 (C, 'return "crash", True', 'return ("oom" if oom else "crash"), True')],
     k("C9")),
    ("M5", "unknown text classified fail-closed", [(C, 'return "crash", True', 'return "crash", False')], k("C13")),
    ("M6", "breaker < turned to <=", [(M, "if len(b.attempts) >= c.p.max_retries:",
                                       "if len(b.attempts) > c.p.max_retries:")], k("C16")),
    ("M7", "healthy run ignored", [(M, "        if healthy:\n", "        if False:\n")], k("C17")),
    ("M8", "window ignored", [(M, "b.attempts = [a for a in b.attempts if c.now - a < c.p.window_s]",
                               "b.attempts = list(b.attempts)")], k("C18")),
    ("M9", "HALF_OPEN lets two probes through", [(M, "    elif b.state == B_OPEN:\n",
                                                  "    elif b.state in (B_OPEN, B_HALF_OPEN):\n")], k("C19")),
    ("M10", "storm guard counts deaths instead of retries",
     [(M, "    if not retryable:\n        c.notify(s, \"fail_closed\"",
       "    c.st.storm.append(c.now)\n    if not retryable:\n        c.notify(s, \"fail_closed\""),
      (M, "        c.st.storm.append(c.now)\n        s.pending = None", "        s.pending = None")], k("C22")),
    ("M11", "storm-dropped retry spends a breaker attempt",
     [(M, "            c.notify(s, \"storm\"", "            s.breaker.attempts.append(c.now)\n"
       "            c.notify(s, \"storm\"")], k("C19a", "C21")),
    ("M12", "jitter from random.random()", [(M, "unit(c.p.seed, s.id, run, n)", "__import__('random').random()")],
     k("C1", "C2")),
    ("M13", "attempt spent on delivery instead of emission",
     [(M, "        s.breaker.attempts.append(c.now)\n        if pd.probe", "        if pd.probe"),
      (M, "        if not ev[\"ok\"] and ev[\"action\"] in s.recovery:",
       "        if ev[\"ok\"]:\n            s.breaker.attempts.append(c.now)\n"
       "        if not ev[\"ok\"] and ev[\"action\"] in s.recovery:")], k("C26")),
    ("M14", "turn_started does not cancel a pending retry",
     [(M, '    "backoff": frozenset({BACKOFF}),', '    "backoff": _ALL - {CLOSED},'),
      (M, "        s.queued = None\n        s.pending = None\n        s.recovery = []\n        s.escalated_run = None\n"
          "        for k in (\"backoff\", \"stuck\",",
       "        s.queued = None\n        s.recovery = []\n        s.escalated_run = None\n"
       "        for k in (\"stuck\",")], k("C24")),
    ("M15", "turn_refused spends a breaker attempt", [(M, "        elif ref not in s.refused:\n",
                                                       "        elif ref not in s.refused:\n"
                                                       "            s.breaker.attempts.append(now)\n")], k("C31")),
    ("M16", "liveness ignores child work", [(M, 'LIVENESS_WKINDS = ("command", "subagent", "child", "timer")',
                                             'LIVENESS_WKINDS = ("command", "subagent", "timer")')], k("C39")),
    ("M17", "W emptying does not re-arm the stall timer",
     [(M, 'if s.state == SUSPECT:  # the stall delay restarts when W empties (C34)', "if False:")], k("C34")),
    ("M18", "probe_failed ignored", [(M, "            s.probe_unknown = True", "            pass")], k("C35")),
    ("M19", "auto-continue streak check removed",
     [(M, "if (not hour or c.now - max(hour) >= c.p.auto_reset_s) and len(hour)", "if len(hour)")], k("C36")),
    ("M20", "require_marker default flipped", [("markers.py", "require_marker: bool = False,",
                                                "require_marker: bool = True,")], k("C38")),
    ("M21", "runaway notify not deduped by work id",
     [(M, '        c.notify(s, "runaway", key, "act",', '        c.set_timer(s, "runaway", key, c.now + 60)\n'
       '        c.notify(s, "runaway", f"{key}|{c.now}", "act",')], k("C42")),
    ("M22", "processes counted as liveness", [(M, "    return any(w.get(\"wkind\") in LIVENESS_WKINDS",
                                               "    return bool(s.procs) or any(w.get(\"wkind\") in LIVENESS_WKINDS")],
     k("C44")),
    ("M23", "now follows a backwards t", [(M, "if st.now is None or t > st.now:", "if True:")], k("C5")),
    ("M24", "a claim overwrites an existing claim", [(S, "        os.link(tmp, path)\n",
                                                      "        os.replace(tmp, path)\n        open(tmp, \"w\").close()\n")],
     k("C46")),
    ("M25", "duplicate eid processed", [(M, 'if s0 is not None and ev["eid"] in st._seen.get(sid, ()):',
                                         "if False:")], k("C4")),
    ("M26", "a newer death in BACKOFF resets due",
     [(M, "        s.pending.run, s.pending.cls, s.pending.error = run, cls, error\n",
       "        s.pending.run, s.pending.cls, s.pending.error = run, cls, error\n        s.pending.due = c.now + 15\n")],
     k("C25")),
    ("M27", "resend allowed in ESCALATED", [(M, "RESEND_STATES = frozenset({NEW, ENDED, WAITING, SUSPECT})",
                                             "RESEND_STATES = frozenset({NEW, ENDED, WAITING, SUSPECT, ESCALATED})")],
     k("C32")),
    ("M28", "timers of one session fired in insertion order",
     [(M, "for kind in sorted(s.timers, key=_TIMER_RANK.__getitem__):", "for kind in s.timers:"),
      (M, "for key in sorted(s.timers[kind]):", "for key in s.timers[kind]:"),
      (M, "if best is None or cand < best:", "if best is None or cand[:2] < best[:2]:")], k("C6a")),
    ("M29", "OPEN moves to HALF_OPEN at the death", [(M, "        probe = True\n",
                                                      "        probe = True\n        b.state = B_HALF_OPEN\n")],
     k("C19", "C19a")),
    ("M30", "stuck timer leaves queued set", [(M, "        s.queued = None  # C30b: one stuck death per queued message\n",
                                               "")], k("C30b")),
    ("M31", "turn_refused runs the resend check",
     [(M, "            c.set_timer(s, \"refused_ttl\", ref, now + c.p.refused_ttl_s)\n",
       "            c.set_timer(s, \"refused_ttl\", ref, now + c.p.refused_ttl_s)\n            _resend_check(c, s)\n")],
     k("C32")),
    ("M32", "continue emitted beside a resend", [(M, "        if ids:\n            _recover(c, s, ids, s.stall_run)\n"
                                                     "        else:\n            _stall_due(c, s)\n",
                                                  "        _stall_due(c, s)\n        if ids:\n"
                                                  "            _recover(c, s, ids, s.stall_run)\n")], k("C34a")),
    ("M33", "stuck timer allowed in ESCALATED",
     [(M, '    "stuck": _ALL - {RUNNING, ESCALATED, CLOSED},', '    "stuck": _ALL - {RUNNING, CLOSED},'),
      (M, "    s.escalated_run = run\n    s.queued = None\n", "    s.escalated_run = run\n")], k("C34b")),
    ("M34", "run_queued accepted in ESCALATED", [(M, '    "run_queued": _ALL - {ESCALATED, CLOSED},',
                                                  '    "run_queued": _ALL - {CLOSED},')], k("C34b")),
    ("M35", "turn_ended for the queued run leaves queued set",
     [(M, "        if s.queued is not None and s.queued[0] == run and s.started_run != run:\n",
       "        if s.queued is not None and s.queued[0] == run and s.started_run != run and False:\n")], k("C30c")),
    ("M36", "timer kinds fire in reverse order",
     [(M, 'TIMER_KINDS = ("backoff", "stuck", "recover", "stall", "wait_until", "hung", "runaway", "orphan", "refused_ttl")',
       'TIMER_KINDS = ("refused_ttl", "orphan", "runaway", "hung", "wait_until", "stall", "recover", "stuck", "backoff")')],
     k("C6a")),
    ("M37", "orphan grace counted from first sight",
     [(M, "base = max(first, s.last_end) if s.last_end is not None else first", "base = first")], k("C43")),
    ("M38", "cache tail never compared", [(S, ' and d["tail"] == self._tail(off)):', "):")], k("C47")),
    ("M39", "config require_marker default flipped", [(CF, "    require_marker: bool = False\n",
                                                       "    require_marker: bool = True\n")], k("C38")),
    ("M40", "timers fired after the event",
     [(M, "    _fire_due(c, floor, None if kind == \"tick\" else sid)\n    if kind == \"tick\":\n        return st, c.out\n",
       "    if kind == \"tick\":\n        _fire_due(c, floor)\n        return st, c.out\n"),
      (M, "    _sync_orphans(c, s)\n    return st, c.out\n", "    _sync_orphans(c, s)\n    _fire_due(c, floor, sid)\n    return st, c.out\n")],
     k("C6a")),
    ("M41", "stuck fires while work is awaited", [(M, "        if s.queued is None or s.work:\n            return\n        run = str",
                                                   "        if s.queued is None:\n            return\n        run = str")],
     k("C30")),
    ("M42", "non-finite due accepted", [(M, '            return "bad due"  # C5a: a NaN due would stall every timer\n',
                                         "            pass\n")], k("C5a")),
    ("M43", "a death keeps the turn start",
     [(M, "    s.started_run, s.turn_start = None, None  # a late turn_ended for the dead run is never healthy (C17)\n",
       "")], k("C17")),
    ("M44", "run_failed for the queued run leaves queued set",
     [(M, "            s.queued = None  # C30c: the queued run failed; one death, not a second stuck one\n",
       "            pass\n")], k("C30c")),
    ("M45", "turn end keeps the old orphan deadline",
     [(M, '"wait_until", "hung", "orphan"):', '"wait_until", "hung"):')], k("C43")),
    ("M46", "a ref refused after its resend is dropped silently",
     [(M, '        if action_id(s.id, "resend", ref) in c.st._emitted.get(s.id, ()):', "        if False:")], k("C32")),
    ("M47", "stale actions run", [(S, "        if age > max_age:", "        if False:")], k("C46b")),
    ("M48", "torn outbox line left open", [(S, "                if f.tell() > 0:\n", "                if False:\n")], k("C46c")),
    ("M49", "status folds while a scan holds the lock",
     [(CLI, "            st, _, _ = sd.load(cfg.policy, any_policy=True)\n", "            st, _, _ = sd.fold_new(cfg.policy)\n")],
     k("C50b")),
    ("M82", "a resend on entering SUSPECT is not a recovery",
     [(M, "    if ids:\n        c.clear_timer(s, \"stall\")\n        _recover(c, s, ids, run)\n", "    pass\n")], k("C32")),
    ("M83", "infinite backoff steps accepted", [(PO, 'return 0 <= float(x) < float("inf")', "return 0 <= float(x)")],
     k("C49")),
    ("M84", "a deeply nested line is parsed into the fold", [(L, " or not shallow(ev):", ":")], k("C5a")),
    ("M85", "the jsonl mark checks only the bytes before the cursor", [(JL, "head + f.read(", "f.read(")], k("C50f")),
    ("M86", "a no_restart about a recovery action never run is sent",
     [(S, "        elif isinstance(about, str) and _claim_note(sd, about) == NOT_RUN:", "        elif False:")], k("C46b")),
    ("M87", "a boolean version accepted", [(M, '    if isinstance(ev["v"], bool) or ev["v"] != 1:', '    if ev["v"] != 1:')],
     k("C50a")),
    ("M88", "a timer armed while firing fires at the previous event", [(M, "        floor = c.at  # a timer this", "        pass  # a timer this")],
     k("C6a")),
    ("M89", "another run's end ends the live turn",
     [(M, "        if s.state == RUNNING and s.started_run is not None and run != s.started_run:\n            return  # C30c",
       "        if False:\n            return  # C30c")], k("C30c")),
    ("M81", "status under the lock drops a cache from another policy",
     [(CLI, "sd.load(cfg.policy, any_policy=True)", "sd.load(cfg.policy)")], k("C50b")),
    ("M50", "unreadable pidfile means vanished",
     [(PR, '                return last if last is not None and last.start == pa["start"] else None', "                return None")],
     k("C51")),
    ("M51", "launcher and watcher reported as orphans",
     [(PR, "            mine = _ancestors(procs, os.getpid())\n            if agent is not None:\n"
           "                mine |= _ancestors(procs, agent.pid)\n", "            mine = set()\n")], k("C53")),
    ("M52", "policy regex not compiled at load", [(CF, '                    _regex(r[1], f"[policy] {k}")',
                                                   "                    pass")], k("C49")),
    ("M53", "policy edit re-emits history", [(S, ' and a["t"] >= start and a.get("action")', ' and a.get("action")')], k("C46b")),
    ("M54", "cache saved before the outbox",
     [(S, "        if acts:  # outbox first", "        self.save(st, r.offset, bad + r.bad, p)\n        if acts:  # outbox first"),
      (S, "        self.save(st, r.offset, bad + r.bad, p)\n        return st, acts",
       "        return st, acts")], k("C46c")),
    ("M55", "action id joins fields with a bare separator",
     [(CN, "json.dumps([session, type_, key], ensure_ascii=False).encode()", 'f"{session}|{type_}|{key}".encode()')],
     k("C6b")),
    ("M56", "stall delay not restarted when W empties",
     [(M, '            c.clear_timer(s, "stall")\n            c.set_timer(s, "stall", s.stall_run or "", now + c.p.idle_s)\n',
       '            if not c.has_timer(s, "stall"):\n'
       '                c.set_timer(s, "stall", s.stall_run or "", now + c.p.idle_s)\n')], k("C34")),
    ("M57", "stuck delay not restarted when W empties",
     [(M, '        c.clear_timer(s, "stuck")  # and so does the stuck delay (C30, DESIGN 14.1)\n', "")], k("C30")),
    ("M58", "existing log not probed for appends",
     [(S, '                    os.close(os.open(os.path.join(self.path, name), os.O_WRONLY | os.O_APPEND))',
       "                    pass")], k("C49")),
    ("M59", "workdir symlink not resolved",
     [(PR, 'root = os.path.realpath(os.path.expanduser(s["workdir"]))', 'root = s["workdir"]')], k("C53")),
    ("M60", "a scan that reads no cwd is silent",
     [(PR, "        if pids and not out and denied is not None:\n            raise denied", "        if False:\n            raise denied")],
     k("C53"), "linux"),
    ("M61", "truncated jsonl source keeps its offset",
     [(JL, 'if not isinstance(off, int) or off > st.st_size or cur.get("ino", ino) != ino or cur.get("mark") != self._mark(off):',
       "if not isinstance(off, int):")],
     k("C50f")),
    ("M62", "schema enums unchecked", [(M, "        if k in ev and ev[k] not in allowed:", "        if False:")], k("C50a")),
    ("M63", "withdrawal treated as a normal turn end",
     [(M, "            if s.state == QUEUED:\n                _set_state(c, s, WAITING)\n                _resend_recover(c, s)\n            return\n",
       "")], k("C30c")),
    ("M64", "resend is not a recovery", [(M, "    ids = _resend_check(c, s)\n    if ids:\n", "    ids = _resend_check(c, s)\n    if False:\n")],
     k("C32")),
    ("M65", "delivery not revalidated against the session",
     [(S, 'elif st is not None and act["type"] in RECOVERY_TYPES', 'elif False and act["type"] in RECOVERY_TYPES')], k("C46b")),
    ("M66", "cache check hashes only the head", [(S, "                left = offset\n", "                left = min(offset, 4096)\n")],
     k("C47")),
    ("M67", "huge integer times accepted", [(M, ' or abs(ev["t"]) > MAX_T:', ":")], k("C5a")),
    ("M68", "lone surrogates accepted", [(M, '        return "unencodable value"', "        pass")], k("C5a")),
    ("M69", "every outbox append starts a new line", [(S, '                    torn = f.read(1) != b"\\n"', "                    torn = True")],
     k("C46c")),
    ("M70", "turn_refused reason unchecked", [(M, '        return "bad reason"', "        pass")], k("C50a")),
    ("M71", "policy edit swallows what is due now", [(S, "        if start is not None and acts:", "        if start is not None:\n            acts = []\n        if False:")],
     k("C46b")),
    ("M72", "policy edit re-appends what the outbox has", [(S, 'a["id"] not in have and ', "")], k("C46b")),
    ("M73", "a timer fires at the event that reached it", [(M, "        c.at = due if floor is None else max(due, floor)", "        c.at = None")],
     k("C6a")),
    ("M74", "a non-string kind is hashed", [(M, "    if not isinstance(ev[\"kind\"], str) or ev", "    if ev")], k("C5a")),
    ("M75", "a cut character fails the append", [(L, "dumps(scrub(e))", "dumps(e)")], k("C5a")),
    ("M76", "a jsonl source drops a cut character", [(JL, "map(scrub, r)", "r")], k("C5a")),
    ("M77", "a jsonl source rewritten in place keeps its offset", [(JL, ' or cur.get("mark") != self._mark(off)', "")],
     k("C50f")),
    ("M78", "NaN accepted under [policy]", [(PO, 'return 0 <= float(x) < float("inf")', "return not float(x) < 0")], k("C49")),
    ("M79", "the configured [exec] max_age_s is ignored", [(CLI, "max_age=cfg.exec_max_age_s", "max_age=600.0")], k("C46b")),
    ("M80", "the pidfile fallback ignores the start", [(PR, 'last.start == pa["start"]', "True")], k("C51")),
    ("M90", "held timers fire at their old due", [(M, "        floor = st.hold[1] if floor is None else max(floor, st.hold[1])\n", "")],
     k("C46b")),
    ("M91", "a policy edit holds no timer", [(M, " and (st.hold is None or (due < st.hold[0] and sid == sid_now))", "")], k("C46b")),
    ("M92", "a lost cache forgets the policy edit", [(S, "            return State(hold=self._edit_hold(p)), 0, 0", "            return State(), 0, 0")],
     k("C46b")),
    ("M93", "scan prints only its first fold", [(CLI, "            out.write(dumps(a) + \"\\n\")\n            deliver(", "            deliver(")],
     k("C46b")),
    ("M94", "timer work never leaves W", [(M, "            _work_end(c, s, key)  # a scheduled", "            pass  # a scheduled")], k("C34")),
    ("M95", "signal names ignored", [(PO, 'SIGNAL_NAMES = {"KILL": 9, "TERM": 15}', "SIGNAL_NAMES = {}")], k("C14")),
    ("M96", "a policy integer past the float range passes", [(PO, '        return 0 <= float(x) < float("inf")', '        return 0 <= x < float("inf")')],
     k("C49")),
    ("M97", "a tick fires a timer due before the hold", [(M, " and sid == sid_now))", "))")], k("C46b")),
    ("M98", "a policy edit sends a notify about an action it dropped as history",
     [(S, ' and a.get("action") not in past]', "]")], k("C46b")),
    ("M99", "a claim is visible before its decision", [(S, '_claim(claim, NOT_RUN if note else "")', '_claim(claim, "")')],
     k("C46b")),
    ("M100", "an infinite [exec] max_age_s passes", [(CF, ' and 0 < float(v) < float("inf")', " and 0 < float(v)")],
     k("C49")),
]

def pytest(cwd: str, selector: str | None, timeout: float = 300) -> int:
    cmd = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "tests"]
    if selector:
        cmd += ["-k", selector]
    env = dict(os.environ, PYTHONPATH=os.path.join(cwd, "src"), PYTHONDONTWRITEBYTECODE="1")
    try:
        return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, timeout=timeout).returncode
    except subprocess.TimeoutExpired:
        return 124


def copy_tree(dst: str) -> None:
    for d in ("src", "tests", "scripts", "docs"):
        shutil.copytree(os.path.join(ROOT, d), os.path.join(dst, d),
                        ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    for f in ("pyproject.toml", "DESIGN.md", "README.md"):
        shutil.copy(os.path.join(ROOT, f), dst)


def run_mutant(m: tuple) -> tuple[str, str, str]:
    mid, desc, edits, selector = m[:4]
    with tempfile.TemporaryDirectory(prefix=f"deadturn-{mid}-") as d:
        copy_tree(d)
        for rel, old, new in edits:
            path = os.path.join(d, "src", "deadturn", rel)
            text = open(path, encoding="utf-8").read()
            if text.count(old) != 1:
                return mid, desc, f"BROKEN (edit matches {text.count(old)} times in {rel})"
            open(path, "w", encoding="utf-8").write(text.replace(old, new))
        rc = pytest(d, selector)
        return mid, desc, "killed" if rc != 0 else "SURVIVED"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--only")
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="deadturn-base-") as d:
        copy_tree(d)
        if pytest(d, None, timeout=900) != 0:
            print("baseline suite fails: fix it before mutating")
            return 1
    todo = [m for m in MUTANTS if a.only in (None, m[0])]
    for m in todo:
        if len(m) > 4 and not sys.platform.startswith(m[4]):
            print(f"{m[0]:4} n/a       {m[1]} ({m[4]} only, not run on {sys.platform})")
    todo = [m for m in todo if len(m) < 5 or sys.platform.startswith(m[4])]
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        results = list(ex.map(run_mutant, todo))
    bad = 0
    for mid, desc, verdict in results:
        print(f"{mid:4} {verdict:9} {desc}")
        bad += verdict != "killed"
    print(f"{len(results) - bad}/{len(results)} mutants killed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
