#!/usr/bin/env python3
"""README numbers, each from this script: replay throughput, scan pass wall time, C29 and C39 before and after.

usage: python3 scripts/bench.py [--events 100000] [--sessions 50] [--scans 30] [--out FILE.json]
"""

import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from deadturn import log  # noqa: E402
from deadturn.adapters.proc import ProcAdapter  # noqa: E402
from deadturn.config import Config, load  # noqa: E402
from deadturn.core import Policy, fold  # noqa: E402
from deadturn.store import StateDir  # noqa: E402
from make_vectors import big  # noqa: E402

VEC = os.path.join(ROOT, "tests", "vectors")


def replay_rate(n):
    evs = big(n)
    best = None
    for _ in range(3):
        t0 = time.perf_counter()
        fold([dict(e) for e in evs])
        dt = time.perf_counter() - t0
        best = dt if best is None else min(best, dt)
    return {"events": len(evs), "seconds": round(best, 3), "events_per_s": int(len(evs) / best)}


def scan_pass(sessions, scans):
    import deadturn.cli as cli
    with tempfile.TemporaryDirectory() as d:
        work, procs = [], []
        for i in range(sessions):
            w = os.path.join(d, f"w{i}")
            os.makedirs(w)
            p = subprocess.Popen(["sleep", "300"], cwd=w)
            with open(os.path.join(d, f"a{i}.pid"), "w") as f:
                f.write(str(p.pid))
            procs.append(p)
            work.append({"id": f"s{i:02d}", "workdir": w, "pidfile": os.path.join(d, f"a{i}.pid")})
        cfg = Config(sessions=work, proc={"journal": False})
        sd = StateDir(os.path.join(d, "state"))
        times = []
        try:
            for _ in range(scans):
                t0 = time.perf_counter()
                cli.scan_once(cfg, sd, out=open(os.devnull, "w"))
                times.append(time.perf_counter() - t0)
        finally:
            for p in procs:
                p.kill()
                p.wait()
        times.sort()
        return {"sessions": sessions, "scans": scans, "p50_ms": round(statistics.median(times) * 1000, 1),
                "p99_ms": round(times[min(len(times) - 1, int(len(times) * 0.99))] * 1000, 1)}


def c29_c39():
    wave, _ = log.read_all(os.path.join(VEC, "wave.jsonl"))
    old = load(os.path.join(VEC, "old-policy.toml")).policy

    def left(acts):
        last = {}
        for e in wave:
            if e["kind"] == "run_failed":
                last[e["session"]] = e["run"]
        got = {(a["session"], a["run"]) for a in acts if a["type"] == "retry"}
        return sum((s, r) not in got for s, r in last.items())
    roll, _ = log.read_all(os.path.join(VEC, "roll.jsonl"))
    _, acts = fold(roll)
    stalls = sum(a["kind"] in ("continue", "stall", "stall_unverified") for a in acts)
    rolled = {e["session"]: e["t"] for e in roll if e["kind"] == "roll"}
    naive = 0
    for sid, t in rolled.items():
        st, _ = fold([e for e in roll if e["t"] <= t + Policy().roll_s])
        naive += st.sessions[sid].state != "RUNNING"
    return {"C29_left_dead_old_policy": left(fold(wave, old)[1]), "C29_left_dead_default": left(fold(wave)[1]),
            "C39_stall_actions_naive": naive, "C39_stall_actions_deadturn": stalls, "C39_sessions": len(rolled)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--events", type=int, default=100_000)
    ap.add_argument("--sessions", type=int, default=50)
    ap.add_argument("--scans", type=int, default=30)
    ap.add_argument("--out")
    a = ap.parse_args()
    res = {"platform": f"{platform.system()} {platform.machine()}", "python": platform.python_version(),
           "cpus": os.cpu_count(), "replay": replay_rate(a.events), "scan": scan_pass(a.sessions, a.scans),
           "vectors": c29_c39()}
    text = json.dumps(res, indent=2, sort_keys=True)
    print(text)
    if a.out:
        os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
        with open(a.out, "w") as f:
            f.write(text + "\n")


if __name__ == "__main__":
    main()
