"""deadturn command line: scan, watch, ingest, hook, replay, status (DESIGN 9)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any

from . import __version__, log
from .adapters import load as load_adapters
from .config import Config, ConfigError, load as load_config
from .core import STATES, Policy, State, dumps, fold, invalid, scrub, shallow
from .store import StateDir, StateDirError, deliver, try_lock, warn

EXIT_CONFIG, EXIT_STATE = 2, 75


def _setup(args: argparse.Namespace) -> tuple[Config, StateDir]:
    cfg = load_config(args.config)
    return cfg, StateDir(args.state_dir or cfg.state_dir)


def scan_once(cfg: Config, sd: StateDir, out: Any = sys.stdout, clock: Any = time.time) -> int:
    fd = try_lock(sd.lock)
    if fd is None:
        return 0  # another scan holds the lock (C46a)
    try:
        adapters, errors = load_adapters(cfg)
        for e in errors:
            warn(e)
        for a in adapters:
            try:
                evs, cur = a.poll(sd.cursor(a.name))
                log.append(sd.events, evs)
                sd.save_cursor(a.name, cur)
            except Exception as e:  # fail-open for observation: one broken source must not blind the rest
                warn(f"adapter {a.name}: {type(e).__name__}: {e}")
        t = float(clock())
        log.append(sd.events, [{"v": 1, "eid": f"tick|{t!r}", "t": t, "kind": "tick"}])
        st, acts, _ = sd.fold_new(cfg.policy, t)
        for _ in range(3):  # what the action results decide (retry_undelivered) is printed and sent this scan
            for a in acts:
                out.write(dumps(a) + "\n")
            deliver(sd, cfg.exec_command, cfg.templates, clock=clock, max_age=cfg.exec_max_age_s, st=st)
            st, acts, _ = sd.fold_new(cfg.policy, t)  # fold the action results now, so status is current
            if not acts:
                break
        else:
            for a in acts:  # queued for the next scan's delivery; printed now
                out.write(dumps(a) + "\n")
        return 0
    finally:
        os.close(fd)


def cmd_scan(args: argparse.Namespace) -> int:
    cfg, sd = _setup(args)
    return scan_once(cfg, sd)


def cmd_watch(args: argparse.Namespace) -> int:
    cfg, sd = _setup(args)
    while True:
        scan_once(cfg, sd)
        sys.stdout.flush()
        time.sleep(args.every)


def cmd_ingest(args: argparse.Namespace) -> int:
    cfg, sd = _setup(args)
    evs = []
    for n, line in enumerate(sys.stdin, 1):
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
        except (ValueError, RecursionError):
            warn(f"line {n}: not JSON; nothing appended")
            return EXIT_CONFIG
        if not shallow(ev):
            warn(f"line {n}: nested too deep; nothing appended")
            return EXIT_CONFIG
        ev = scrub(ev)
        why = invalid(ev)
        if why is not None:
            warn(f"line {n}: {why}; nothing appended")
            return EXIT_CONFIG
        evs.append(ev)
    log.append(sd.events, evs)
    return 0


def cmd_hook(args: argparse.Namespace) -> int:
    from .hooks import run_hook
    try:
        cfg, sd = _setup(args)
        raw = args.payload if args.payload is not None else sys.stdin.read()
        run_hook(args.runtime, raw, sd, cfg)
    except Exception as e:  # the shim never fails the agent's turn
        warn(f"hook {args.runtime}: {type(e).__name__}: {e}")
    return 0


def _policy_file(path: str) -> Policy:
    from .config import parse
    import tomllib
    with open(path, "rb") as f:
        return parse(tomllib.load(f)).policy


def cmd_replay(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    p = _policy_file(args.policy) if args.policy else cfg.policy
    evs, bad = log.read_all(args.log)
    _, acts = fold(evs, p)
    if args.diff:
        _, other = fold(evs, _policy_file(args.diff))
        a, b = [dumps(x) for x in acts], [dumps(x) for x in other]
        sa, sb = set(a), set(b)
        for line in a:
            if line not in sb:
                sys.stdout.write("- " + line + "\n")
        for line in b:
            if line not in sa:
                sys.stdout.write("+ " + line + "\n")
        return 0
    for x in acts:
        sys.stdout.write(dumps(x) + "\n")
    if bad:
        warn(f"{bad} unreadable line(s) skipped")
    return 0


def status_lines(st: State) -> list[str]:
    rows = []
    for sid in sorted(st.sessions):
        s = st.sessions[sid]
        nxt = min(((due, kind) for kind, keys in s.timers.items() for due in keys.values()), default=None)
        timer = f"{nxt[1]}@{nxt[0]:.0f}" if nxt else "-"
        rows.append(f"{sid}  {s.state}  breaker={s.breaker.state}  W={len(s.work)}  next={timer}")
    return rows


def cmd_status(args: argparse.Namespace) -> int:
    cfg, sd = _setup(args)
    if args.log:
        evs, _ = log.read_all(args.log)
        st, _ = fold(evs, cfg.policy)
    else:
        fd = try_lock(sd.lock)
        if fd is None:  # a scan is writing: show the cache it last saved, write nothing (C50b)
            st, _, _ = sd.load(cfg.policy, any_policy=True)
        else:
            try:
                st, _, _ = sd.fold_new(cfg.policy)
            finally:
                os.close(fd)
    for line in status_lines(st):
        print(line)
    return 0


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="deadturn", description="Decide retry, continue or human for agent sessions "
                                 "from a replayable event log.")
    ap.add_argument("--version", action="version", version=f"deadturn {__version__}")
    ap.add_argument("--config", help="deadturn.toml (default: $XDG_CONFIG_HOME/deadturn/deadturn.toml if present)")
    ap.add_argument("--state-dir", help="state directory (default: $DEADTURN_STATE_DIR or $XDG_STATE_HOME/deadturn)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scan", help="one idempotent pass: poll, tick, fold, deliver").set_defaults(fn=cmd_scan)
    w = sub.add_parser("watch", help="scan in a loop")
    w.add_argument("--every", type=float, default=15.0, metavar="S")
    w.set_defaults(fn=cmd_watch)
    sub.add_parser("ingest", help="append validated events from stdin").set_defaults(fn=cmd_ingest)
    h = sub.add_parser("hook", help="runtime shim: one hook payload on stdin (or as the last argument)")
    h.add_argument("runtime", choices=("claude", "codex"))
    h.add_argument("payload", nargs="?", help="payload JSON (Codex passes it as an argument)")
    h.set_defaults(fn=cmd_hook)
    r = sub.add_parser("replay", help="pure fold of a log; actions as canonical JSONL")
    r.add_argument("log")
    r.add_argument("--policy", help="a TOML file whose [policy] replaces the configured one")
    r.add_argument("--diff", metavar="P2", help="print actions that differ between the policy and P2")
    r.set_defaults(fn=cmd_replay)
    s = sub.add_parser("status", help="one line per session: state, breaker, W size, next timer")
    s.add_argument("--log", help="fold this log instead of the state directory")
    s.set_defaults(fn=cmd_status)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.fn(args)
    except ConfigError as e:
        if getattr(args, "cmd", "") == "hook":
            return 0
        warn(f"invalid config: {e}")
        return EXIT_CONFIG
    except StateDirError as e:
        if getattr(args, "cmd", "") == "hook":
            return 0
        warn(str(e))
        return EXIT_STATE
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
