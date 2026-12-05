"""The proc adapter on real processes and fixture cgroup/journal sources: C51 to C53."""

import os
import signal
import subprocess
import sys
import time

import pytest
from helpers import ended, ev, started

from deadturn.adapters.proc import ProcAdapter
from deadturn.core import fold

pytestmark = pytest.mark.skipif(not (sys.platform.startswith("linux") or sys.platform == "darwin"),
                                reason="Linux and macOS only")


def _spawn(cmd, cwd, pidfile=None):
    p = subprocess.Popen(cmd, cwd=cwd, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if pidfile:
        with open(pidfile, "w") as f:
            f.write(str(p.pid))
    time.sleep(0.3)
    return p


def _kill(p):
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        pass
    p.wait()


def _adapter(tmp_path, pidfile, workdir=None, cgroup=None, journal=False, cpu_min_s=1.0):
    s = {"id": "agent", "workdir": str(workdir or tmp_path / "work"), "pidfile": str(pidfile)}
    if cgroup:
        s["cgroup"] = str(cgroup)
    return ProcAdapter([s], {"journal": journal, "cpu_min_s": cpu_min_s})


def _vanish(tmp_path, cgroup=None, journal=False, bump=None):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    pidfile = tmp_path / "agent.pid"
    agent = _spawn(["sleep", "60"], str(tmp_path), pidfile)
    a = _adapter(tmp_path, pidfile, cgroup=cgroup, journal=journal)
    _, cur = a.poll(None)
    if bump:
        bump()
    _kill(agent)
    evs, _ = a.poll(cur)
    return [e for e in evs if e["kind"] == "run_failed"], agent.pid


def test_C51_vanished_agent_without_oom_evidence(tmp_path):
    fails, pid = _vanish(tmp_path, cgroup=tmp_path / "no-such-cgroup")
    assert len(fails) == 1
    e = fails[0]
    assert e["vanished"] is True and e["error"] == "process vanished"
    assert "run" not in e and "exit" not in e and "oom" not in e
    assert e["eid"].startswith(f"vanished|{pid}|")


def test_C51_oom_from_memory_events(tmp_path):
    cg = tmp_path / "agent.scope"
    cg.mkdir()
    (cg / "memory.events").write_text("low 0\nhigh 0\nmax 3\noom 1\noom_kill 0\n")
    fails, _ = _vanish(tmp_path, cgroup=cg,
                       bump=lambda: (cg / "memory.events").write_text("low 0\nhigh 0\nmax 9\noom 2\noom_kill 1\n"))
    assert fails[0]["oom"] is True
    # unchanged counter: no oom field (never a false positive)
    (tmp_path / "b").mkdir()
    fails, _ = _vanish(tmp_path / "b", cgroup=cg)
    assert "oom" not in fails[0]


def test_C51_oom_from_the_systemd_oomd_journal(tmp_path):
    cg = tmp_path / "app-agent-42.scope"  # no memory.events: only the journal can tell
    fake = tmp_path / "journal.sh"
    fake.write_text("#!/bin/sh\necho 'systemd-oomd[812]: Killed /user.slice/user-1000.slice/app-agent-42.scope due to "
                    "memory pressure for /user.slice being 91.20% > 80.00% for > 20s with reclaim activity'\n")
    fake.chmod(0o755)
    fails, _ = _vanish(tmp_path, cgroup=cg, journal=[str(fake)])
    assert fails[0]["oom"] is True
    quiet = tmp_path / "quiet.sh"
    quiet.write_text("#!/bin/sh\nexit 0\n")
    quiet.chmod(0o755)
    (tmp_path / "c").mkdir()
    fails, _ = _vanish(tmp_path / "c", cgroup=cg, journal=[str(quiet)])
    assert "oom" not in fails[0]


def test_C51_core_applies_vanished_only_in_running_under_the_inflight_run():
    v = lambda t, eid: ev("run_failed", t, vanished=True, error="process vanished", eid=eid)  # noqa: E731
    _, acts = fold([started(0, "r1"), v(10, "vanished|1|a"), ev("tick", 100, None),
                    started(200, "r2"), v(210, "vanished|2|b"), ev("tick", 300, None)])
    retries = [a for a in acts if a["type"] == "retry"]
    assert [a["run"] for a in retries] == ["r1", "r2"] and retries[0]["id"] != retries[1]["id"]
    assert retries[0]["cls"] == "crash"
    st, acts = fold([started(0, "r1"), ended(5, "r1"), v(10, "vanished|1|a"), ev("tick", 100, None)])
    assert acts == [] and st.sessions["s"].state == "ENDED"


def test_C52_cpu_progress_from_a_busy_child_not_a_sleeping_one(tmp_path):
    for busy, want in ((True, True), (False, False)):
        pidfile = tmp_path / f"agent-{busy}.pid"
        child = "while True: pass" if busy else "import time; time.sleep(60)"
        agent = _spawn(["sh", "-c", f"{sys.executable} -c '{child}' & wait"], str(tmp_path), pidfile)
        try:
            a = _adapter(tmp_path, pidfile, cpu_min_s=0.3)
            _, cur = a.poll(None)
            time.sleep(1.2)
            evs, _ = a.poll(cur)
            got = [e for e in evs if e["kind"] == "progress"]
            assert bool(got) is want, busy
            if want:
                assert got[0]["source"] == "cpu"
        finally:
            _kill(agent)


def test_C53_workdir_processes_minus_the_agent_tree(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    pidfile = tmp_path / "agent.pid"
    agent = _spawn(["sh", "-c", "sleep 60 & wait"], str(work), pidfile)  # the agent and its child sit in the workdir
    detached = _spawn(["sleep", "60"], str(work))
    zparent = _spawn(["sh", "-c", "sleep 0.1 & exec sleep 60"], str(work))
    outside = _spawn(["sleep", "60"], str(tmp_path))
    try:
        time.sleep(0.5)
        a = _adapter(tmp_path, pidfile, workdir=work)
        evs, cur = a.poll(None)
        seen = {e["pid"]: e["pstate"] for e in evs if e["kind"] == "proc_seen"}
        assert detached.pid in seen and seen[detached.pid] == "idle"
        assert zparent.pid in seen
        assert "zombie" in [v for k, v in seen.items() if k not in (detached.pid, zparent.pid)]
        assert agent.pid not in seen and outside.pid not in seen
        tree_child = [k for k in seen if k not in (detached.pid, zparent.pid) and seen[k] != "zombie"]
        assert tree_child == []
        evs2, cur = a.poll(cur)
        assert [e for e in evs2 if e["kind"] == "proc_seen"] == []  # unchanged: nothing new
        _kill(detached)
        evs3, _ = a.poll(cur)
        assert [(e["kind"], e["pid"]) for e in evs3 if e["kind"] == "proc_gone"] == [("proc_gone", detached.pid)]
    finally:
        for p in (agent, detached, zparent, outside):
            _kill(p)


def test_C51_unreadable_pidfile_is_not_a_vanished_agent(tmp_path):
    pidfile = tmp_path / "agent.pid"
    agent = _spawn(["sleep", "60"], str(tmp_path), pidfile)
    try:
        a = _adapter(tmp_path, pidfile)
        _, cur = a.poll(None)
        pidfile.write_text("")  # a rewrite in progress
        evs, cur = a.poll(cur)
        assert [e for e in evs if e["kind"] == "run_failed"] == []
        _kill(agent)
        evs, _ = a.poll(cur)
        assert [e["vanished"] for e in evs if e["kind"] == "run_failed"] == [True]
    finally:
        _kill(agent)


def test_C53_the_agent_launcher_and_the_watcher_are_not_orphans(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    pidfile = tmp_path / "agent.pid"
    launcher = _spawn(["sh", "-c", f"sleep 60 & echo $! > {pidfile}; wait"], str(work))
    try:
        time.sleep(0.3)
        agent_pid = int(pidfile.read_text())
        monkeypatch.chdir(work)  # deadturn polled from the project directory
        evs, _ = _adapter(tmp_path, pidfile, workdir=work).poll(None)
        seen = [e["pid"] for e in evs if e["kind"] == "proc_seen"]
        assert launcher.pid not in seen and os.getpid() not in seen and agent_pid not in seen
    finally:
        _kill(launcher)


def test_C53_a_symlinked_workdir_matches_its_processes(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    pidfile = tmp_path / "agent.pid"
    agent = _spawn(["sleep", "60"], str(tmp_path), pidfile)
    worker = _spawn(["sleep", "60"], str(real))
    try:
        evs, _ = _adapter(tmp_path, pidfile, workdir=link).poll(None)
        assert worker.pid in [e["pid"] for e in evs if e["kind"] == "proc_seen"]
    finally:
        _kill(agent)
        _kill(worker)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc cwd reads")
def test_C53_a_scan_that_reads_no_cwd_is_a_probe_failure(tmp_path, monkeypatch):
    from deadturn.adapters import proc as procmod
    pidfile = tmp_path / "agent.pid"
    agent = _spawn(["sleep", "60"], str(tmp_path), pidfile)
    gone = _spawn(["sleep", "60"], str(tmp_path))
    real = os.readlink

    def readlink(path, *a, **k):
        if path.endswith("/cwd"):
            raise PermissionError(13, "denied")
        return real(path, *a, **k)
    try:
        a = _adapter(tmp_path, pidfile)
        monkeypatch.setattr(procmod.os, "readlink", readlink)
        evs, _ = a.poll(None)
        assert [e["probe"] for e in evs if e["kind"] == "probe_failed"] == ["proc"]
        monkeypatch.setattr(procmod.os, "readlink", lambda p, *a, **k: (_ for _ in ()).throw(FileNotFoundError(2, "x"))
                            if p.endswith(f"/{gone.pid}/cwd") else real(p, *a, **k))
        evs, _ = a.poll(None)
        assert [e for e in evs if e["kind"] == "probe_failed"] == []
    finally:
        _kill(agent)
        _kill(gone)


def test_C51_pidfile_fallback_holds_only_for_the_same_start(tmp_path):
    from deadturn.adapters.proc import Proc
    a = _adapter(tmp_path, tmp_path / "missing.pid")
    procs = {42: Proc(42, 1, "1000", "S", 0.0, "agent")}
    assert a._agent(a.sessions[0], procs, {"pid": 42, "start": "1000"}) is procs[42]
    assert a._agent(a.sessions[0], procs, {"pid": 42, "start": "999"}) is None  # the pid now names another process
