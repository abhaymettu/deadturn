#!/usr/bin/env python3
"""Hand mutants M1 to M35 (DESIGN 13). Each breaks one claimed property; the claim tests named must fail on it.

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


def k(*ids: str) -> str:
    return " or ".join(f"{i}_" for i in ids)


# (id, description, [(file, old, new), ...], test selector)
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
    ("M15", "turn_refused spends a breaker attempt", [(M, "        if ref not in s.refused:",
                                                       "        s.breaker.attempts.append(now)\n"
                                                       "        if ref not in s.refused:")], k("C31")),
    ("M16", "liveness ignores child work", [(M, 'LIVENESS_WKINDS = ("command", "subagent", "child", "timer")',
                                             'LIVENESS_WKINDS = ("command", "subagent", "timer")')], k("C39")),
    ("M17", "W emptying does not re-arm the stall timer",
     [(M, 'if s.state == SUSPECT and not c.has_timer(s, "stall"):', "if False:")], k("C34")),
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
    ("M24", "claim with O_CREAT but not O_EXCL", [(S, "os.O_CREAT | os.O_EXCL | os.O_WRONLY",
                                                   "os.O_CREAT | os.O_WRONLY")], k("C46")),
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
     [(M, "            s.queued = None  # C30c: the queued run ended without starting (withdrawn)\n", "")], k("C30c")),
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
    for f in ("pyproject.toml", "DESIGN.md"):
        shutil.copy(os.path.join(ROOT, f), dst)


def run_mutant(m: tuple) -> tuple[str, str, str]:
    mid, desc, edits, selector = m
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
