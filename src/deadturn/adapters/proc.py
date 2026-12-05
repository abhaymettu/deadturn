"""The `proc` adapter: vanished agents, OOM evidence, CPU progress and workdir processes (DESIGN 8.2).

Read-only. Linux reads /proc (or a fixture root); macOS reads `ps` and `lsof`. Every event id is derived from
source keys (pid, start time, CPU total), so a re-scan of an unchanged host yields the same ids.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from typing import Any

LINUX = sys.platform.startswith("linux")
DEFAULT_JOURNAL = [["journalctl", "-u", "systemd-oomd", "-o", "cat", "--no-pager", "-q", "--since"],
                   ["journalctl", "--user", "-u", "systemd-oomd", "-o", "cat", "--no-pager", "-q", "--since"]]


class Proc:
    __slots__ = ("pid", "ppid", "start", "state", "cpu", "cmd")

    def __init__(self, pid: int, ppid: int, start: str, state: str, cpu: float, cmd: str) -> None:
        self.pid, self.ppid, self.start, self.state, self.cpu, self.cmd = pid, ppid, start, state, cpu, cmd


class LinuxHost:
    def __init__(self, root: str = "/proc", cgroup_root: str = "/sys/fs/cgroup") -> None:
        self.root, self.cgroup_root = root, cgroup_root
        try:
            self.hz = os.sysconf("SC_CLK_TCK")
        except (ValueError, OSError):
            self.hz = 100

    def _stat(self, pid: int) -> Proc | None:
        try:
            with open(os.path.join(self.root, str(pid), "stat"), encoding="utf-8", errors="replace") as f:
                raw = f.read()
        except OSError:
            return None
        rp = raw.rfind(")")
        f = raw[rp + 2:].split()
        try:
            with open(os.path.join(self.root, str(pid), "cmdline"), "rb") as fh:
                cmd = fh.read().replace(b"\0", b" ").decode(errors="replace").strip()
        except OSError:
            cmd = ""
        if not cmd:
            cmd = raw[raw.find("(") + 1:rp]
        # fields after the comm: state(3) ppid(4) ... utime(14) stime(15) ... starttime(22)
        return Proc(pid, int(f[1]), f[19], f[0], (int(f[11]) + int(f[12])) / self.hz, cmd)

    def procs(self) -> dict[int, Proc]:
        out = {}
        for name in os.listdir(self.root):  # an unreadable root raises: the caller reports probe_failed
            if name.isdigit():
                p = self._stat(int(name))
                if p is not None:
                    out[p.pid] = p
        return out

    def cwds(self, pids: list[int]) -> dict[int, str]:
        out = {}
        denied: OSError | None = None
        for pid in pids:
            try:
                out[pid] = os.readlink(os.path.join(self.root, str(pid), "cwd"))
            except (FileNotFoundError, ProcessLookupError):
                continue  # exited mid-scan
            except OSError as e:
                denied = e  # another user's or a non-dumpable process: outside the scan
        if pids and not out and denied is not None:
            raise denied  # no cwd readable at all: the scan saw nothing (probe_failed proc, C53)
        return out

    def cgroup(self, pid: int) -> str | None:
        try:
            with open(os.path.join(self.root, str(pid), "cgroup"), encoding="utf-8") as f:
                for line in f:
                    if line.startswith("0::"):
                        return os.path.join(self.cgroup_root, line[3:].strip().lstrip("/"))
        except OSError:
            return None
        return None


def _mac_cpu(s: str) -> float:
    # [[dd-]hh:]mm:ss.cc
    days = 0
    if "-" in s:
        d, s = s.split("-", 1)
        days = int(d)
    parts = [float(x) for x in s.split(":")]
    sec = 0.0
    for x in parts:
        sec = sec * 60 + x
    return days * 86400 + sec


class MacHost:
    def procs(self) -> dict[int, Proc]:
        raw = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,stat=,time=,lstart=,command="], capture_output=True,
                             text=True, timeout=10, check=True).stdout
        out = {}
        for line in raw.splitlines():
            m = re.match(r"\s*(\d+)\s+(\d+)\s+(\S+)\s+(\S+)\s+(\w{3}\s+\w{3}\s+\d+\s+[\d:]+\s+\d{4})\s+(.*)$", line)
            if not m:
                continue
            pid = int(m.group(1))
            out[pid] = Proc(pid, int(m.group(2)), " ".join(m.group(5).split()), m.group(3)[:1], _mac_cpu(m.group(4)),
                            m.group(6))
        return out

    def cwds(self, pids: list[int]) -> dict[int, str]:
        if not pids:
            return {}
        r = subprocess.run(["lsof", "-a", "-d", "cwd", "-Fpn", "-p", ",".join(map(str, pids))], capture_output=True,
                           text=True, timeout=20)
        out, pid = {}, None
        for line in r.stdout.splitlines():
            if line.startswith("p"):
                pid = int(line[1:])
            elif line.startswith("n") and pid is not None:
                out[pid] = line[1:]
        if not out and r.returncode != 0:
            raise OSError(f"lsof exit {r.returncode}: no cwd read")  # probe_failed proc (C53)
        return out

    def cgroup(self, pid: int) -> str | None:
        return None


def _inside(path: str, root: str) -> bool:
    root = root.rstrip("/") or "/"
    return path == root or path.startswith(root + "/")


def _ancestors(procs: dict[int, Proc], pid: int) -> set[int]:
    out: set[int] = set()
    while pid in procs and pid not in out:
        out.add(pid)
        pid = procs[pid].ppid
    return out


def _tree(procs: dict[int, Proc], top: int) -> set[int]:
    kids: dict[int, list[int]] = {}
    for p in procs.values():
        kids.setdefault(p.ppid, []).append(p.pid)
    out, todo = set(), [top]
    while todo:
        x = todo.pop()
        if x in out:
            continue
        out.add(x)
        todo.extend(kids.get(x, ()))
    return out


def _oom_kills(cgroup: str | None) -> int | None:
    if not cgroup:
        return None
    try:
        with open(os.path.join(cgroup, "memory.events"), encoding="utf-8") as f:
            for line in f:
                k, _, v = line.partition(" ")
                if k == "oom_kill":
                    return int(v)
    except (OSError, ValueError):
        return None
    return None


class ProcAdapter:
    name = "proc"

    def __init__(self, sessions: list[dict[str, Any]], opts: dict[str, Any] | None = None, host: Any = None,
                 clock: Any = time.time) -> None:
        self.sessions = sessions
        opts = opts or {}
        self.cpu_min_s = float(opts.get("cpu_min_s", 1.0))
        j = opts.get("journal", True)
        self.journal = DEFAULT_JOURNAL if j is True else ([j] if isinstance(j, list) and j and isinstance(j[0], str)
                                                          else (j or []))
        self.host = host or (LinuxHost() if LINUX else MacHost())
        self.clock = clock

    # ---- sources ----
    def _agent(self, s: dict[str, Any], procs: dict[int, Proc], pa: dict[str, Any] | None = None) -> Proc | None:
        if "pidfile" in s:
            try:
                with open(os.path.expanduser(s["pidfile"]), encoding="utf-8") as f:
                    pid = int(f.read().split()[0])
            except (OSError, ValueError, IndexError):
                # unreadable or mid-rewrite: keep the pid seen last poll while it lives with the same start (C51)
                last = procs.get(pa["pid"]) if pa else None
                return last if last is not None and last.start == pa["start"] else None
            return procs.get(pid)
        rx = re.compile(s["cmdline"])
        hits = sorted(p.pid for p in procs.values() if rx.search(p.cmd) and p.pid != os.getpid())
        return procs[hits[0]] if hits else None

    def _journal_oom(self, cgroup: str | None, since: float) -> bool | None:
        """True when a systemd-oomd line names the cgroup; None when no journal could be read."""
        if not cgroup or not self.journal:
            return None
        rel = "/" + os.path.relpath(cgroup, "/sys/fs/cgroup") if cgroup.startswith("/sys/fs/cgroup") else cgroup
        readable = False
        for cmd in self.journal:
            try:
                r = subprocess.run(list(cmd) + [f"@{int(since)}"], capture_output=True, text=True, timeout=10)
            except (OSError, subprocess.SubprocessError):
                continue
            if r.returncode != 0:
                continue
            readable = True
            for line in r.stdout.splitlines():
                if "Killed" in line and (rel in line or os.path.basename(cgroup) in line):
                    return True
        return False if readable else None

    # ---- one pass ----
    def poll(self, cursor: Any) -> tuple[list[dict[str, Any]], Any]:
        cur = dict(cursor) if isinstance(cursor, dict) else {}
        now = float(self.clock())
        events: list[dict[str, Any]] = []
        try:
            procs = self.host.procs()
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            procs = None
        all_cwds: dict[int, str] | None = None
        for s in self.sessions:
            sid = s["id"]
            prev = cur.get(sid) or {}
            base = {"v": 1, "t": now, "session": sid}
            if procs is None:
                events.append(dict(base, kind="probe_failed", probe="work", eid=f"probe|work|{now!r}"))
                events.append(dict(base, kind="probe_failed", probe="proc", eid=f"probe|proc|{now!r}"))
                continue
            pa = prev.get("agent")
            agent = self._agent(s, procs, pa)
            nxt: dict[str, Any] = {"t": now, "procs": {}}
            if pa and (agent is None or (agent.pid, agent.start) != (pa["pid"], pa["start"])):
                ev = dict(base, kind="run_failed", vanished=True, error="process vanished",
                          eid=f"vanished|{pa['pid']}|{pa['start']}")
                kills = _oom_kills(pa.get("cgroup"))
                journal = self._journal_oom(pa.get("cgroup"), float(prev.get("t", now)))
                if (kills is not None and pa.get("oom_kill") is not None and kills > pa["oom_kill"]) or journal:
                    ev["oom"] = True
                events.append(ev)
            tree: set[int] = set()
            if agent is not None:
                tree = _tree(procs, agent.pid)
                cg = s.get("cgroup") or self.host.cgroup(agent.pid)
                cpu = sum(procs[p].cpu for p in tree if p in procs)
                nxt["agent"] = {"pid": agent.pid, "start": agent.start, "cgroup": cg, "oom_kill": _oom_kills(cg),
                                "cpu": cpu}
                if pa and (agent.pid, agent.start) == (pa["pid"], pa["start"]) and cpu - pa.get("cpu", cpu) >= \
                        self.cpu_min_s:
                    events.append(dict(base, kind="progress", source="cpu",
                                       eid=f"cpu|{agent.pid}|{agent.start}|{round(cpu, 2)!r}"))
            # workdir processes, minus the agent's tree, its launchers and this watcher with its own ancestors (C53)
            mine = _ancestors(procs, os.getpid())
            if agent is not None:
                mine |= _ancestors(procs, agent.pid)
            try:
                others = sorted(p for p in procs if p not in tree and p not in mine)
                if all_cwds is None:
                    all_cwds = self.host.cwds(sorted(procs))  # one read per pass, shared by every session
                cwds = {p: all_cwds[p] for p in others if p in all_cwds}
            except (OSError, subprocess.SubprocessError):
                events.append(dict(base, kind="probe_failed", probe="proc", eid=f"probe|proc|{now!r}"))
                nxt["procs"] = prev.get("procs", {})
                cur[sid] = nxt
                continue
            root = os.path.realpath(os.path.expanduser(s["workdir"]))  # cwds are resolved paths (C53)
            inside = {p for p, d in cwds.items() if _inside(d, root)}
            # a zombie has no readable cwd: it belongs to the workdir when its parent does
            inside |= {p for p in others if procs[p].state == "Z" and procs[p].ppid in inside}
            seen_prev = prev.get("procs", {})
            for pid in sorted(inside):
                p = procs[pid]
                key = f"{pid}|{p.start}"
                old = seen_prev.get(key)
                if p.state == "Z":
                    pstate = "zombie"
                elif old is not None and p.cpu - old["cpu"] >= self.cpu_min_s:
                    pstate = "busy"
                else:
                    pstate = "idle"
                nxt["procs"][key] = {"cpu": p.cpu, "pstate": pstate}
                if old is None or old["pstate"] != pstate:
                    events.append(dict(base, kind="proc_seen", pid=pid, start=p.start, cmd=p.cmd[:200], pstate=pstate,
                                       eid=f"seen|{pid}|{p.start}|{pstate}|{now!r}" if old else
                                       f"seen|{pid}|{p.start}|{pstate}"))
            for key in sorted(set(seen_prev) - set(nxt["procs"])):
                pid, start = key.split("|", 1)
                events.append(dict(base, kind="proc_gone", pid=int(pid), start=start, eid=f"gone|{key}"))
            cur[sid] = nxt
        return events, cur
