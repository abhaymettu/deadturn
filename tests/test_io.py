"""State directory, scan, delivery, shims: C46 to C50e, C47, C48."""

import json
import os
import subprocess
import sys
import threading
import time

import pytest
from helpers import ended, ev, failed, started, tick

from deadturn import log
from deadturn.cli import main, scan_once, status_lines
from deadturn.config import Config
from deadturn.core import State, dumps, fold
from deadturn.store import StateDir, deliver, try_lock

HOOKS = os.path.join(os.path.dirname(__file__), "fixtures", "hooks")
VEC = os.path.join(os.path.dirname(__file__), "vectors")


def _sd(tmp_path):
    return StateDir(str(tmp_path / "state"))


def _outbox(sd, n):
    with open(sd.outbox, "w") as f:
        for i in range(n):
            f.write(dumps({"id": f"{i:016x}", "type": "notify", "session": "s", "t": time.time(), "to": "parent",
                           "kind": "stall", "detail": "x", "level": "act"}) + "\n")


def test_C46_parallel_deliver_runs_each_action_once(tmp_path):
    sd = _sd(tmp_path)
    _outbox(sd, 40)
    ran = tmp_path / "ran"
    ran.mkdir()
    cmd = [sys.executable, "-c", "import json,sys,os; a=json.load(sys.stdin); "
           f"fd=os.open(os.path.join({str(ran)!r}, a['id'] + '.' + str(os.getpid())), os.O_CREAT|os.O_WRONLY); "
           "os.close(fd)"]
    threads = [threading.Thread(target=deliver, args=(sd, cmd)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    names = sorted(p.split(".")[0] for p in os.listdir(ran))
    assert names == [f"{i:016x}" for i in range(40)]
    results = [e for e in log.read_all(sd.events)[0] if e["kind"] == "action_result"]
    assert len(results) == 40 and all(r["ok"] for r in results)


def test_C46_a_claim_taken_between_the_check_and_the_claim_is_never_run(tmp_path, monkeypatch):
    # another worker creates the claim after this one's exists check: the claim fails and nothing runs
    from deadturn import store
    sd = _sd(tmp_path)
    _outbox(sd, 1)
    open(os.path.join(sd.claims, f"{0:016x}"), "w").close()
    monkeypatch.setattr(store.os.path, "exists", lambda p: False)
    ran = tmp_path / "ran"
    assert deliver(sd, ["sh", "-c", f"cat >> {ran}"]) == 0
    assert not ran.exists() and open(os.path.join(sd.claims, f"{0:016x}")).read() == ""


def test_C46a_second_scan_exits_while_the_lock_is_held(tmp_path):
    sd = _sd(tmp_path)
    fd = try_lock(sd.lock)
    assert fd is not None
    polled = []

    class Spy:
        name = "spy"

        def poll(self, cursor):
            polled.append(1)
            return [], None
    import deadturn.cli as cli
    real = cli.load_adapters
    cli.load_adapters = lambda cfg: ([Spy()], [])
    try:
        assert scan_once(Config(exec_command=["false"]), sd) == 0
        assert polled == [] and not os.path.exists(sd.events)
        os.close(fd)
        assert scan_once(Config(), sd) == 0
        assert polled == [1] and os.path.exists(sd.events)
    finally:
        cli.load_adapters = real


def test_C47_corrupt_or_stale_cache_is_rebuilt(tmp_path):
    sd = _sd(tmp_path)
    evs, _ = log.read_all(os.path.join(VEC, "mixed.jsonl"))
    log.append(sd.events, evs)
    clean, _ = fold(evs)
    want = dumps(clean.to_dict())
    from deadturn.core import Policy
    p = Policy()
    st, _, _ = sd.fold_new(p)
    assert dumps(st.to_dict()) == want
    raw = open(sd.state).read()
    for bad in (raw[: len(raw) // 2], "{not json", json.dumps({"offset": 10 ** 9, "tail": "", "bad": 0,
                                                              "policy": "x", "state": {}})):
        with open(sd.state, "w") as f:
            f.write(bad)
        st, off, _ = sd.load(p)
        assert off == 0 and st.sessions == {}
        st, _, _ = sd.fold_new(p)
        assert dumps(st.to_dict()) == want
    # stale: a cache from another log of the same length
    other = _sd(tmp_path / "o")
    last = evs[-1]["eid"]
    log.append(other.events, evs[:-1] + [dict(evs[-1], eid="x" * len(last))])
    assert os.path.getsize(other.events) == os.path.getsize(sd.events)
    other.fold_new(p)
    with open(sd.state, "w") as f:
        f.write(open(other.state).read())
    st, _, _ = sd.fold_new(p)
    assert dumps(st.to_dict()) == want


def test_C48_torn_final_line_is_skipped_and_counted(tmp_path):
    sd = _sd(tmp_path)
    evs = [started(0, "r1"), failed(10, "r1"), tick(100)]
    log.append(sd.events, evs)
    with open(sd.events, "a") as f:
        f.write('{"v":1,"eid":"torn","t":200,"ki')
    r = log.Reader(sd.events)
    got = list(r)
    assert len(got) == 3 and r.torn and r.bad == 0
    from deadturn.core import Policy
    st, acts, bad = sd.fold_new(Policy())
    clean_st, clean_acts = fold(evs)
    assert dumps(st.to_dict()) == dumps(clean_st.to_dict()) and bad == 1
    # the next append closes the torn line off; it then counts as one bad line and the new event folds
    log.append(sd.events, [tick(300)])
    evs2, bad2 = log.read_all(sd.events)
    assert len(evs2) == 4 and bad2 == 1


def test_C49_invalid_config_exits_2_unwritable_state_exits_75(tmp_path, capsys):
    cfg = tmp_path / "bad.toml"
    for text in ("[policy]\nmax_retries = -1\n", "[policy]\nnope = 1\n", "this is not toml", "[markers]\nrules = "
                 "[[\"(\", \"done\"]]\n", "[[session]]\nid = \"a\"\n",
                 "[policy]\nretryable = [[\"x\", \"(\"]]\n", "[exec]\nmax_age_s = -1\n",
                 "[policy]\nidle_s = nan\n", "[policy]\nsilent_s = inf\n", "[exec]\nmax_age_s = nan\n",
                 "[policy]\nfast_steps = [inf]\n", "[policy]\nslow_steps = [60, nan]\n",
                 "[exec]\nmax_age_s = inf\n", "[exec]\nmax_age_s = 1" + "0" * 400 + "\n"):
        cfg.write_text(text)
        assert main(["--config", str(cfg), "--state-dir", str(tmp_path / "s"), "scan"]) == 2
        assert not os.path.exists(tmp_path / "s" / "events.jsonl")
    ro = tmp_path / "ro"
    ro.mkdir()
    os.chmod(ro, 0o500)
    try:
        if os.access(ro, os.W_OK):
            pytest.skip("running as root: permissions are not enforced")
        assert main(["--config", os.devnull, "--state-dir", str(ro / "state"), "scan"]) == 75
    finally:
        os.chmod(ro, 0o700)
    # an existing log or outbox that cannot be appended to is an unusable state directory too
    for name in ("events.jsonl", "outbox.jsonl"):
        sd = tmp_path / f"ro-{name}"
        sd.mkdir()
        (sd / name).write_text("")
        os.chmod(sd / name, 0o444)
        assert main(["--config", os.devnull, "--state-dir", str(sd), "scan"]) == 75, name


def _hook(tmp_path, runtime, name, argv=False):
    raw = open(os.path.join(HOOKS, name)).read()
    sd = str(tmp_path / "state")
    args = [sys.executable, "-m", "deadturn", "--config", os.devnull, "--state-dir", sd, "hook", runtime]
    r = subprocess.run(args + ([raw] if argv else []), input="" if argv else raw, capture_output=True, text=True)
    evs = log.read_all(os.path.join(sd, "events.jsonl"))[0] if os.path.exists(os.path.join(sd, "events.jsonl")) \
        else []
    return r.returncode, evs


CLAUDE = {"UserPromptSubmit": "turn_started", "Stop": "turn_ended", "StopFailure": "run_failed",
          "PostToolUse": "progress", "SubagentStart": "work_started", "SubagentStop": "work_ended",
          "SessionEnd": "session_closed"}
CODEX = {"Stop": "turn_ended", "PostModelRequest": "run_failed", "SubagentStart": "work_started",
         "SubagentStop": "work_ended", "SessionEnd": "session_closed"}


def test_C50_hook_shims_append_one_event_per_mapped_payload(tmp_path):
    for name, kind in CLAUDE.items():
        code, evs = _hook(tmp_path / name, "claude", f"claude-{name}.json")
        assert code == 0 and [e["kind"] for e in evs] == [kind], name
    code, evs = _hook(tmp_path / "stop", "claude", "claude-Stop.json")
    assert evs[0]["marker"] == "done"
    code, evs = _hook(tmp_path / "sf", "claude", "claude-StopFailure.json")
    assert "rate limit" in evs[0]["error"]
    for name, kind in CODEX.items():
        code, evs = _hook(tmp_path / ("x" + name), "codex", f"codex-{name}.json")
        assert code == 0 and [e["kind"] for e in evs] == [kind], name
    code, evs = _hook(tmp_path / "notify", "codex", "codex-notify.json", argv=True)
    assert code == 0 and [e["kind"] for e in evs] == ["turn_ended"] and evs[0]["marker"] == "wait_until"
    for runtime, name in (("claude", "claude-unmapped-PreToolUse.json"),
                          ("codex", "codex-unmapped-PostModelRequest-ok.json")):
        code, evs = _hook(tmp_path / ("u" + name), runtime, name)
        assert code == 0 and evs == []
    for junk in ("", "not json", "[]", '{"hook_event_name": "Stop"}'):
        sd = tmp_path / "junk"
        r = subprocess.run([sys.executable, "-m", "deadturn", "--config", os.devnull, "--state-dir", str(sd), "hook",
                            "claude"], input=junk, capture_output=True, text=True)
        assert r.returncode == 0 and not (sd / "events.jsonl").exists()
    # a broken config or state dir never fails the agent's turn either
    r = subprocess.run([sys.executable, "-m", "deadturn", "--config", str(tmp_path / "missing.toml"), "--state-dir",
                        str(tmp_path / "m"), "hook", "claude"], input=open(os.path.join(HOOKS, "claude-Stop.json")).read(),
                       capture_output=True, text=True)
    assert r.returncode == 0


def test_C50_claude_turns_pair_prompt_and_stop(tmp_path):
    sd = tmp_path / "state"
    for name in ("UserPromptSubmit", "PostToolUse", "Stop", "UserPromptSubmit", "Stop"):
        subprocess.run([sys.executable, "-m", "deadturn", "--config", os.devnull, "--state-dir", str(sd), "hook",
                        "claude"], input=open(os.path.join(HOOKS, f"claude-{name}.json")).read(), check=True,
                       text=True)
    evs = log.read_all(str(sd / "events.jsonl"))[0]
    assert [(e["kind"], e.get("run")) for e in evs] == [("turn_started", "1"), ("progress", None),
                                                        ("turn_ended", "1"), ("turn_started", "2"),
                                                        ("turn_ended", "2")]
    assert len({e["eid"] for e in evs}) == 5


def test_C50a_ingest_appends_valid_rejects_a_bad_batch(tmp_path):
    sd = tmp_path / "state"
    good = "".join(json.dumps(e) + "\n" for e in (started(0, "r1"), ended(5, "r1")))
    args = [sys.executable, "-m", "deadturn", "--config", os.devnull, "--state-dir", str(sd), "ingest"]
    assert subprocess.run(args, input=good, text=True).returncode == 0
    assert len(log.read_all(str(sd / "events.jsonl"))[0]) == 2
    for missing in ("v", "eid", "t", "kind"):
        e = started(9, "r2")
        del e[missing]
        bad = good + json.dumps(e) + "\n"
        r = subprocess.run(args, input=bad, text=True, capture_output=True)
        assert r.returncode == 2
        assert len(log.read_all(str(sd / "events.jsonl"))[0]) == 2


def test_C50b_status_one_line_per_session(tmp_path, capsys):
    path = os.path.join(VEC, "wave.jsonl")
    assert main(["--config", os.devnull, "--state-dir", str(tmp_path / "s"), "status", "--log", path]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 6
    st, _ = fold(log.read_all(path)[0])
    assert lines == status_lines(st)
    for line, sid in zip(lines, sorted(st.sessions)):
        s = st.sessions[sid]
        assert line.startswith(sid + "  " + s.state) and f"breaker={s.breaker.state}" in line
        assert f"W={len(s.work)}" in line and "next=" in line


def test_C50d_exec_past_timeout_is_killed_and_recorded_failed(tmp_path):
    sd = _sd(tmp_path)
    _outbox(sd, 1)
    t0 = time.monotonic()
    deliver(sd, ["sh", "-c", "sleep 30 & sleep 30"], timeout=1.0)
    assert time.monotonic() - t0 < 10
    res = [e for e in log.read_all(sd.events)[0] if e["kind"] == "action_result"]
    assert len(res) == 1 and res[0]["ok"] is False and "timed out" in res[0]["note"]
    from deadturn.store import EXEC_TIMEOUT_S
    assert EXEC_TIMEOUT_S == 30.0


def test_C50e_detail_is_cut_to_400(tmp_path):
    from deadturn.core import cut
    assert cut("x" * 400) == "x" * 400
    assert cut("x" * 401) == "x" * 397 + "..."
    st, acts = fold([started(0, "r1"), failed(1, "r1", "401 unauthorized " + "y" * 2000)])
    assert len(acts[0]["detail"]) <= 400


def test_scan_end_to_end_retry_reaches_exec_and_result_folds_back(tmp_path):
    sd = _sd(tmp_path)
    src = tmp_path / "agent-events.jsonl"
    t = time.time()
    with open(src, "w") as f:
        for e in (started(t - 100, "r1", s="demo"), failed(t - 90, "r1", "out of memory", s="demo")):
            f.write(json.dumps(e) + "\n")
    got = tmp_path / "got.jsonl"
    cfg = Config(jsonl=[str(src)], exec_command=["sh", "-c", f"cat >> {got}"],
                 templates={"retry": "Your process stopped under you ({cls}); continue from PROGRESS.md."})
    out = []

    class W:
        def write(self, s):
            out.append(s)
    assert scan_once(cfg, sd, W()) == 0
    acts = [json.loads(l) for l in open(got)]
    assert [a["type"] for a in acts] == ["retry"] and "(oom)" in acts[0]["message"]
    st, _, _ = sd.fold_new(cfg.policy)
    assert st.sessions["demo"].state == "RECOVERING"
    assert scan_once(cfg, sd, W()) == 0  # idempotent: nothing new to deliver
    assert len(open(got).readlines()) == 1


def _deaths_yesterday(tmp_path, got):
    src = tmp_path / "agent-events.jsonl"
    t = time.time() - 86400
    with open(src, "w") as f:
        for i, at in enumerate((0, 600, 1200)):
            for e in (started(t + at, f"r{i + 1}", s="demo"), failed(t + at + 10, f"r{i + 1}", s="demo")):
                f.write(json.dumps(e) + "\n")
            f.write(json.dumps(tick(t + at + 400)) + "\n")
        f.write(json.dumps(started(time.time() - 5, "r4", s="demo")) + "\n")
    return Config(jsonl=[str(src)], exec_command=["sh", "-c", f"cat >> {got}"])


class _Null:
    def write(self, s):
        pass


def test_C46b_old_actions_are_never_delivered(tmp_path):
    # a newly configured [exec] does not send the backlog
    sd = _sd(tmp_path)
    got = tmp_path / "got.jsonl"
    cfg = _deaths_yesterday(tmp_path, got)
    cfg.exec_command = None
    assert scan_once(cfg, sd, _Null()) == 0
    cfg.exec_command = ["sh", "-c", f"cat >> {got}"]
    assert scan_once(cfg, sd, _Null()) == 0
    assert not got.exists()
    results = [e for e in log.read_all(sd.events)[0] if e["kind"] == "action_result"]
    assert results and all(not e["ok"] and e["note"].startswith("stale") for e in results)
    # a policy edit refolds history and does not send the differences
    sd = StateDir(str(tmp_path / "state2"))
    got2 = tmp_path / "got2.jsonl"
    cfg = _deaths_yesterday(tmp_path, got2)
    assert scan_once(cfg, sd, _Null()) == 0
    sent = len(open(got2).readlines()) if got2.exists() else 0
    from deadturn.core import Policy
    cfg.policy = Policy.from_dict({"max_retries": 3})
    before, out = open(sd.outbox).read(), _Lines()
    assert scan_once(cfg, sd, out) == 0
    assert (len(open(got2).readlines()) if got2.exists() else 0) == sent
    assert out.lines == [] and open(sd.outbox).read() == before  # history is neither printed nor queued


class _Lines:
    def __init__(self):
        self.lines = []

    def write(self, s):
        self.lines.append(s)


def test_C46c_outbox_is_written_before_the_cache_and_a_torn_line_is_closed(tmp_path, monkeypatch):
    sd = _sd(tmp_path)
    with open(sd.outbox, "w") as f:
        f.write('{"id": "torn')
    log.append(sd.events, [started(0, "r1"), failed(10, "r1", "401 unauthorized")])
    from deadturn.core import Policy

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(StateDir, "save", boom)
    with pytest.raises(OSError):
        sd.fold_new(Policy())
    lines = open(sd.outbox).read().split("\n")
    assert lines[0] == '{"id": "torn' and json.loads(lines[1])["kind"] == "fail_closed"


def test_C50b_status_never_writes_while_a_scan_holds_the_lock(tmp_path):
    sd = _sd(tmp_path)
    log.append(sd.events, [started(0, "r1"), failed(10, "r1", "401 unauthorized")])
    fd = try_lock(sd.lock)
    try:
        assert main(["--config", os.devnull, "--state-dir", sd.path, "status"]) == 0
        assert not os.path.exists(sd.state) and not os.path.exists(sd.outbox)
    finally:
        os.close(fd)


def test_C50f_jsonl_source_truncated_or_replaced_is_read_from_its_start(tmp_path):
    from deadturn.adapters.jsonl import JsonlAdapter
    src = tmp_path / "agent.jsonl"
    with open(src, "w") as f:
        for i in range(3):
            f.write(json.dumps(started(i, f"r{i}", s="a")) + "\n")
    a = JsonlAdapter(str(src))
    evs, cur = a.poll(None)
    assert len(evs) == 3
    src.write_text(json.dumps(started(10, "n1", s="a")) + "\n")  # truncated in place
    evs, cur = a.poll(cur)
    assert [e["run"] for e in evs] == ["n1"]
    new = tmp_path / "agent.new"  # rotated: a new file, longer than the old offset
    with open(new, "w") as f:
        for i in range(5):
            f.write(json.dumps(started(20 + i, f"m{i}", s="a")) + "\n")
    os.replace(new, src)
    evs, cur = a.poll(cur)
    assert [e["run"] for e in evs] == [f"m{i}" for i in range(5)]


def test_C47_a_cache_from_a_log_differing_only_in_the_middle_is_rebuilt(tmp_path):
    from deadturn.core import Policy
    evs = [ev("turn_refused", i, "s", ref=f"m{i:05d}") for i in range(400)]
    sd = _sd(tmp_path)
    log.append(sd.events, evs)
    other = StateDir(str(tmp_path / "o"))
    log.append(other.events, evs[:200] + [dict(evs[200], ref="x" * 6)] + evs[201:])
    assert os.path.getsize(other.events) == os.path.getsize(sd.events)
    other.fold_new(Policy())
    with open(sd.state, "w") as f:
        f.write(open(other.state).read())
    st, off, _ = sd.load(Policy())
    assert off == 0


def test_C46b_a_retry_superseded_by_a_new_turn_is_never_delivered(tmp_path):
    sd = _sd(tmp_path)
    got = tmp_path / "got.jsonl"
    t = time.time()
    log.append(sd.events, [started(t - 100, "r1", s="d"), failed(t - 90, "r1", s="d"), tick(t - 60)])
    st, acts, _ = sd.fold_new(Config().policy)
    assert [a["type"] for a in acts] == ["retry"]
    log.append(sd.events, [started(t - 30, "r2", s="d")])
    st, _, _ = sd.fold_new(Config().policy)
    deliver(sd, ["sh", "-c", f"cat >> {got}"], st=st)
    assert not got.exists()
    res = [e for e in log.read_all(sd.events)[0] if e["kind"] == "action_result"]
    assert len(res) == 1 and not res[0]["ok"] and res[0]["note"].startswith("superseded")


def test_C46c_a_valid_outbox_gets_no_blank_line(tmp_path):
    from deadturn.core import Policy
    sd = _sd(tmp_path)
    log.append(sd.events, [started(0, "r1", s="a"), failed(10, "r1", "401 unauthorized", s="a")])
    sd.fold_new(Policy())
    log.append(sd.events, [started(0, "r1", s="b"), failed(10, "r1", "401 unauthorized", s="b")])
    sd.fold_new(Policy())
    assert "\n\n" not in open(sd.outbox).read()


def test_C5a_a_cut_character_never_drops_or_blocks_an_event(tmp_path):
    # a producer that cuts an emoji in half writes a lone surrogate: it is replaced with U+FFFD on the way in
    sd = _sd(tmp_path)
    src = tmp_path / "agent.jsonl"
    with open(src, "w") as f:
        f.write(json.dumps(started(0, "r1", s="a")) + "\n")
        f.write(json.dumps(failed(10, "r1", "overloaded \ud83d", s="a")) + "\n")
        f.write('{"v": 1, "eid": "k", "t": 11, "kind": {}, "session": "a"}\n')
        f.write(json.dumps(started(20, "r2", s="b")) + "\n")
    cfg = Config(jsonl=[str(src)])
    assert scan_once(cfg, sd, _Null(), clock=lambda: 30.0) == 0
    evs = [e for e in log.read_all(sd.events)[0] if e["kind"] != "tick"]
    assert [e["kind"] for e in evs] == ["turn_started", "run_failed", "turn_started"]
    assert evs[1]["error"] == "overloaded �"
    assert sd.cursor(cfg_name(cfg)) is not None
    # the Claude hook keeps the death
    from deadturn.hooks import run_hook
    raw = json.dumps({"session_id": "c", "hook_event_name": "UserPromptSubmit", "prompt": "go"})
    run_hook("claude", raw, sd, cfg, now=40.0)
    raw = json.dumps({"session_id": "c", "hook_event_name": "StopFailure", "error": "529 overloaded \ud83d"})
    run_hook("claude", raw, sd, cfg, now=41.0)
    last = log.read_all(sd.events)[0][-1]
    assert last["kind"] == "run_failed" and last["error"] == "529 overloaded �"
    # ingest keeps the line too
    line = json.dumps(failed(50, "r9", "x \udfff", s="d")) + "\n"
    r = subprocess.run([sys.executable, "-m", "deadturn", "--config", os.devnull, "--state-dir", sd.path, "ingest"],
                       input=line, capture_output=True, text=True)
    assert r.returncode == 0
    assert log.read_all(sd.events)[0][-1]["error"] == "x �"


def cfg_name(cfg):
    from deadturn.adapters.jsonl import JsonlAdapter
    return JsonlAdapter(cfg.jsonl[0]).name


def test_C50f_jsonl_source_rewritten_in_place_past_the_old_offset_is_read_from_its_start(tmp_path):
    from deadturn.adapters.jsonl import JsonlAdapter
    src = tmp_path / "agent.jsonl"
    src.write_text("".join(json.dumps(started(i, f"r{i}", s="a")) + "\n" for i in range(5)))
    a = JsonlAdapter(str(src))
    evs, cur = a.poll(None)
    assert len(evs) == 5
    with open(src, "w") as f:  # the runner reopens its file with "w" and writes more than before, same inode
        f.write("".join(json.dumps(started(100 + i, f"n{i}", s="a")) + "\n" for i in range(12)))
    evs, cur = a.poll(cur)
    assert [e["run"] for e in evs] == [f"n{i}" for i in range(12)]
    with open(src, "a") as f:  # a plain append is still read from the cursor
        f.write(json.dumps(started(200, "z", s="a")) + "\n")
    evs, cur = a.poll(cur)
    assert [e["run"] for e in evs] == ["z"]


def _scans(cfg, sd, t0, t1, every=15):
    t = t0
    while t < t1:
        scan_once(cfg, sd, _Null(), clock=lambda t=t: t)
        t += every


def _sent(got):
    return [(a["type"], a["kind"]) for a in map(json.loads, open(got))] if os.path.exists(got) else []


def test_C46b_a_policy_edit_sends_what_is_due_now_and_not_history(tmp_path):
    from deadturn.core import Policy
    now = time.time()
    # a turn silent for 1,000 s when silent_s drops from 1,800 to 900: hung is due now
    sd, got = StateDir(str(tmp_path / "a")), tmp_path / "a.got"
    cfg = Config(exec_command=["sh", "-c", f"cat >> {got}"])
    log.append(sd.events, [started(now - 1000, "r1")])
    _scans(cfg, sd, now - 990, now)
    assert _sent(got) == []
    cfg.policy = Policy.from_dict({"silent_s": 900})
    _scans(cfg, sd, now, now + 600)
    assert _sent(got) == [("notify", "hung")]
    # SUSPECT for 400 s when idle_s drops from 600 to 300: the continue goes out, no no_restart for a phantom
    sd, got = StateDir(str(tmp_path / "b")), tmp_path / "b.got"
    cfg = Config(exec_command=["sh", "-c", f"cat >> {got}"])
    log.append(sd.events, [started(now - 1000, "r1"), ended(now - 400, "r1", "none")])
    _scans(cfg, sd, now - 390, now)
    cfg.policy = Policy.from_dict({"idle_s": 300})
    _scans(cfg, sd, now, now + 60)
    assert _sent(got) == [("continue", "continue")]
    # a death logged in the same scan as the edit is decided under the new policy and sent
    sd, got = StateDir(str(tmp_path / "c")), tmp_path / "c.got"
    cfg = Config(exec_command=["sh", "-c", f"cat >> {got}"])
    log.append(sd.events, [started(now - 100, "r1")])
    _scans(cfg, sd, now - 90, now)
    log.append(sd.events, [failed(now - 5, "r1", "401 unauthorized")])
    cfg.policy = Policy.from_dict({"silent_s": 900})
    scan_once(cfg, sd, _Null(), clock=lambda: now)
    assert _sent(got) == [("notify", "fail_closed")]
    # an action already in the outbox is not appended again by the refold
    ids = [json.loads(x)["id"] for x in open(sd.outbox)]
    cfg.policy = Policy.from_dict({"silent_s": 800})
    scan_once(cfg, sd, _Null(), clock=lambda: now + 1)
    assert [json.loads(x)["id"] for x in open(sd.outbox)] == ids


def test_C46b_a_stale_action_is_claimed_and_the_configured_age_is_used(tmp_path):
    now = time.time()
    sd, got = _sd(tmp_path), tmp_path / "got"
    log.append(sd.events, [started(now - 400, "r1"), failed(now - 300, "r1", "401 unauthorized")])
    cfg = Config(exec_command=["sh", "-c", f"cat >> {got}"], exec_max_age_s=200.0)
    scan_once(cfg, sd, _Null(), clock=lambda: now)
    assert _sent(got) == []
    act = json.loads(open(sd.outbox).readline())
    assert os.path.exists(os.path.join(sd.claims, act["id"]))
    cfg.exec_max_age_s = 600.0
    scan_once(cfg, sd, _Null(), clock=lambda: now + 1)
    assert _sent(got) == []  # claimed once, never run later


def test_C50b_status_during_a_scan_after_a_policy_edit_shows_the_saved_cache(tmp_path, capsys):
    from deadturn.core import Policy
    sd = _sd(tmp_path)
    log.append(sd.events, [started(0, "r1"), failed(10, "r1", "401 unauthorized")])
    sd.fold_new(Policy())
    cfg = tmp_path / "edited.toml"
    cfg.write_text("[policy]\nsilent_s = 900\n")
    fd = try_lock(sd.lock)
    try:
        capsys.readouterr()
        assert main(["--config", str(cfg), "--state-dir", sd.path, "status"]) == 0
        assert capsys.readouterr().out.startswith("s ")
    finally:
        os.close(fd)


def test_C5a_deeply_nested_json_is_a_bad_line_not_a_crash(tmp_path):
    deep = '{"v": 1, "eid": "d", "t": 1, "kind": "progress", "session": "a", "source": "tool", "x": ' + \
        "[" * 5000 + "]" * 5000 + "}\n"
    sd = _sd(tmp_path)
    src = tmp_path / "agent.jsonl"
    src.write_text(deep + json.dumps(started(2, "r1", s="a")) + "\n")
    cfg = Config(jsonl=[str(src)])
    assert scan_once(cfg, sd, _Null(), clock=lambda: 10.0) == 0
    assert [e["kind"] for e in log.read_all(sd.events)[0] if e["kind"] != "tick"] == ["turn_started"]
    assert sd.cursor(cfg_name(cfg)) is not None
    mid = '{"v": 1, "eid": "m", "t": 1, "kind": "tick", "x": ' + "[" * 200 + "]" * 200 + "}\n"
    with open(sd.events, "a") as f:
        f.write(deep + mid)
    assert log.read_all(sd.events)[1] == 2  # both counted bad: a log line past 64 levels is not an event
    r = subprocess.run([sys.executable, "-m", "deadturn", "--config", os.devnull, "--state-dir", sd.path, "ingest"],
                       input=deep, capture_output=True, text=True)
    assert r.returncode == 2 and "Traceback" not in r.stderr


def test_C50f_a_rewrite_of_the_first_line_alone_is_seen(tmp_path):
    from deadturn.adapters.jsonl import JsonlAdapter
    src = tmp_path / "agent.jsonl"
    first = dict(started(0, "r0", s="a"), pad="x" * 6000)
    rest = "".join(json.dumps(started(i, f"r{i}", s="a")) + "\n" for i in range(1, 4))
    src.write_text(json.dumps(first) + "\n" + rest)
    a = JsonlAdapter(str(src))
    evs, cur = a.poll(None)
    assert len(evs) == 4
    src.write_text(json.dumps(dict(first, run="x0")) + "\n" + rest)  # same length, same last 6 KiB
    evs, cur = a.poll(cur)
    assert [e["run"] for e in evs] == ["x0", "r1", "r2", "r3"]


def test_C46b_a_no_restart_for_a_recovery_action_never_run_is_not_sent(tmp_path):
    # after an outage the retry is stale; the no_restart chained to it (600 s younger) must not blame it
    from deadturn.core import Policy
    sd, got = _sd(tmp_path), tmp_path / "got"
    evs = [started(0, "r1"), failed(1, "r1", "out of memory")]
    due = fold([dict(e) for e in evs], Policy())[0].sessions["s"].pending.due
    log.append(sd.events, evs)
    cfg = Config(exec_command=["sh", "-c", f"cat >> {got}"])
    scan_once(cfg, sd, _Null(), clock=lambda: due + 650.0)
    assert [a["kind"] for a in map(json.loads, open(sd.outbox))] == ["retry", "no_restart"]
    assert _sent(got) == []
    notes = [e["note"] for e in log.read_all(sd.events)[0] if e["kind"] == "action_result"]
    assert notes[0].startswith("stale") and notes[1].startswith("about a recovery action that never ran")


def test_C46b_a_policy_edit_sends_what_is_due_now_however_long_past_the_threshold(tmp_path):
    from deadturn.core import Policy
    now = time.time()
    # a turn silent 1,700 s, silent_s 1,800 -> 900: hung went past due 800 s before the edit, and is sent at the edit
    sd, got = StateDir(str(tmp_path / "a")), tmp_path / "a.got"
    cfg = Config(exec_command=["sh", "-c", f"cat >> {got}"])
    log.append(sd.events, [started(now - 1700, "r1")])
    _scans(cfg, sd, now - 1690, now)
    cfg.policy = Policy.from_dict({"silent_s": 900})
    _scans(cfg, sd, now, now + 600)
    assert _sent(got) == [("notify", "hung")]
    # SUSPECT 3,000 s under idle_s 3,600, lowered to 600: the continue goes out at the edit, and no_restart only
    # after a full recovery deadline with no new turn
    sd, got = StateDir(str(tmp_path / "b")), tmp_path / "b.got"
    cfg = Config(exec_command=["sh", "-c", f"cat >> {got}"], policy=Policy.from_dict({"idle_s": 3600}))
    log.append(sd.events, [started(now - 3500, "r1"), ended(now - 3000, "r1", "none")])
    _scans(cfg, sd, now - 2990, now)
    cfg.policy = Policy.from_dict({"idle_s": 600})
    scan_once(cfg, sd, _Null(), clock=lambda: now)  # the scan that sees the edit sends what it made due
    assert _sent(got) == [("continue", "continue")]
    _scans(cfg, sd, now + 15, now + 300)
    assert _sent(got) == [("continue", "continue")]
    assert [abs(a["t"] - now) < 0.002 for a in map(json.loads, open(got))] == [True]  # stamped at the edit, not the tick before it
    _scans(cfg, sd, now + 300, now + 700)
    assert _sent(got) == [("continue", "continue"), ("notify", "no_restart")]
    # `status` run between the edit and the next scan changes nothing a scan would send; [exec] max_age_s 3,600
    sd, got = StateDir(str(tmp_path / "c")), tmp_path / "c.got"
    cfg = Config(exec_command=["sh", "-c", f"cat >> {got}"], exec_max_age_s=3600.0)
    log.append(sd.events, [started(now - 1700, "r1")])
    _scans(cfg, sd, now - 1690, now)
    cfg_file = tmp_path / "c.toml"
    cfg_file.write_text('[policy]\nsilent_s = 900\n')
    assert main(["--config", str(cfg_file), "--state-dir", sd.path, "status"]) == 0
    cfg.policy = Policy.from_dict({"silent_s": 900})
    _scans(cfg, sd, now, now + 300)
    assert _sent(got) == [("notify", "hung")]


def test_C46b_a_policy_edit_sends_the_same_whatever_the_tick_cadence_before_it(tmp_path):
    # SUSPECT 9,000 s under idle_s 10,000, lowered to 1,000: the continue is due 8,000 s before the edit. Sparse
    # scans or a scan every 1,000 s, the continue goes out at the edit and nothing else does
    from deadturn.core import Policy
    now = time.time()
    for dense in (False, True):
        sd, got = StateDir(str(tmp_path / f"d{dense}")), tmp_path / f"d{dense}.got"
        cfg = Config(exec_command=["sh", "-c", f"cat >> {got}"],
                     policy=Policy.from_dict({"idle_s": 10000, "recover_s": 5000}))
        log.append(sd.events, [started(now - 10000, "r1"), ended(now - 9000, "r1", "none")])
        for t in [now - 8900] + ([now - 8000 + 1000 * i for i in range(8)] if dense else []):
            scan_once(cfg, sd, _Null(), clock=lambda t=t: t)
        cfg.policy = Policy.from_dict({"idle_s": 1000, "recover_s": 5000})
        scan_once(cfg, sd, _Null(), clock=lambda: now)
        assert _sent(got) == [("continue", "continue")], dense
        assert [abs(a["t"] - now) < 0.002 for a in map(json.loads, open(got))] == [True]


def test_C46b_a_policy_edit_never_sends_a_notify_about_an_action_it_dropped_as_history(tmp_path):
    # the continue the edited policy decides 8,000 s back is history (the session logged a result after it);
    # its recovery deadline falls inside the hold, but the no_restart about that never-sent continue is not sent
    from deadturn.core import Policy
    now = time.time()
    sd, got = _sd(tmp_path), tmp_path / "got"
    cfg = Config(exec_command=["sh", "-c", f"cat >> {got}"],
                 policy=Policy.from_dict({"idle_s": 10000, "recover_s": 5000}))
    log.append(sd.events, [started(now - 10000, "r1"), ended(now - 9000, "r1", "none"),
                           ev("action_result", now - 7500, action="0123456789abcdef", ok=True)])
    scan_once(cfg, sd, _Null(), clock=lambda: now - 7400)
    cfg.policy = Policy.from_dict({"idle_s": 1000, "recover_s": 5000})
    scan_once(cfg, sd, _Null(), clock=lambda: now)
    queued = list(map(json.loads, open(sd.outbox))) if os.path.exists(sd.outbox) else []
    assert all(a["action"] in {b["id"] for b in queued} for a in queued if "action" in a)
    assert ("notify", "no_restart") not in _sent(got)


def test_C46b_a_no_restart_never_races_past_its_recovery_claim(tmp_path):
    # a second worker reaches the no_restart while the first has claimed the stale retry and not yet decided:
    # the claim carries its decision the moment it exists, so the notify is never sent
    from deadturn.core import Policy
    sd, got = _sd(tmp_path), tmp_path / "got"
    evs = [started(0, "r1"), failed(1, "r1", "out of memory")]
    due = fold([dict(e) for e in evs], Policy())[0].sessions["s"].pending.due
    log.append(sd.events, evs + [tick(due + 650.0)])
    sd.fold_new(Policy(), now=due + 650.0)
    cmd = ["sh", "-c", f"cat >> {got}"]
    nested = []

    def clock():
        if not nested:
            nested.append(1)
            deliver(sd, cmd, clock=lambda: due + 650.0)  # the other worker, between this one's claim and decision
        return due + 650.0
    deliver(sd, cmd, clock=clock)
    assert [a["kind"] for a in map(json.loads, open(sd.outbox))] == ["retry", "no_restart"]
    assert _sent(got) == []


def test_C46b_a_cache_lost_after_a_policy_edit_rebuilds_the_same_state(tmp_path):
    from deadturn.core import Policy
    now = time.time()
    sd = StateDir(str(tmp_path / "a"))
    cfg = Config(exec_command=["true"], policy=Policy.from_dict({"idle_s": 3600}))
    log.append(sd.events, [started(now - 3500, "r1"), ended(now - 3000, "r1", "none")])
    _scans(cfg, sd, now - 2990, now)
    cfg.policy = Policy.from_dict({"idle_s": 600})
    _scans(cfg, sd, now, now + 60)
    before = sd.fold_new(cfg.policy)[0].to_dict()
    os.unlink(sd.state)
    assert sd.fold_new(cfg.policy)[0].to_dict() == before


def test_C46b_scan_prints_every_action_it_queues(tmp_path):
    now = time.time()
    sd = _sd(tmp_path)
    log.append(sd.events, [started(now - 400, "r1"), failed(now - 300, "r1", "529 overloaded")])
    cfg = Config(exec_command=["false"])
    out = _Lines()
    for t in range(-290, 20, 15):
        scan_once(cfg, sd, out, clock=lambda t=t: now + t)
    queued = [json.loads(x)["id"] for x in open(sd.outbox)]
    assert sorted(json.loads(x)["id"] for x in out.lines) == sorted(queued)
    assert any(json.loads(x)["kind"] == "retry_undelivered" for x in out.lines)


def test_C49_a_policy_number_too_large_for_a_float_exits_2(tmp_path):
    for body in ("[policy]\nwindow_s = 1" + "0" * 400 + "\n", "[policy]\nfast_steps = [1" + "0" * 400 + "]\n",
                 "[policy]\nfast_steps = [inf]\n"):
        f = tmp_path / "c.toml"
        f.write_text(body)
        assert main(["--config", str(f), "--state-dir", str(tmp_path / "s"), "status"]) == 2
