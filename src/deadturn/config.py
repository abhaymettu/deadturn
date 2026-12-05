"""deadturn.toml: parse and validate. Any error is a ConfigError, which the CLI turns into exit 2 (fail-closed)."""

from __future__ import annotations

import os
import re
import shlex
import tomllib
from dataclasses import dataclass, field
from typing import Any

from .core import Policy
from .markers import DEFAULT_RULES

MARKER_KINDS = ("done", "wait", "wait_until", "none")
TOP = {"seed", "state_dir", "policy", "classifier", "markers", "exec", "jsonl", "session", "proc", "adapters"}


class ConfigError(Exception):
    pass


@dataclass
class Config:
    policy: Policy = field(default_factory=Policy)
    state_dir: str | None = None
    markers: tuple[tuple[str, str], ...] = DEFAULT_RULES
    require_marker: bool = False
    exec_command: list[str] | None = None
    exec_max_age_s: float = 600.0
    templates: dict[str, str] = field(default_factory=dict)
    jsonl: list[str] = field(default_factory=list)
    sessions: list[dict[str, Any]] = field(default_factory=list)
    proc: dict[str, Any] = field(default_factory=dict)
    adapters: dict[str, dict[str, Any]] = field(default_factory=dict)


def _regex(rx: Any, where: str) -> str:
    if not isinstance(rx, str):
        raise ConfigError(f"{where}: regex must be a string")
    try:
        re.compile(rx)
    except re.error as e:
        raise ConfigError(f"{where}: bad regex {rx!r}: {e}") from None
    return rx


def _table(d: dict[str, Any], key: str) -> dict[str, Any]:
    v = d.get(key, {})
    if not isinstance(v, dict):
        raise ConfigError(f"[{key}] must be a table")
    return v


def parse(d: dict[str, Any]) -> Config:
    unknown = sorted(set(d) - TOP)
    if unknown:
        raise ConfigError(f"unknown top-level key {unknown[0]!r}")
    cfg = Config()
    pol = dict(_table(d, "policy"))
    if "seed" in d:
        pol.setdefault("seed", d["seed"])
    clf = _table(d, "classifier")
    for k in clf:
        if k not in ("transient", "fail_closed", "retryable"):
            raise ConfigError(f"unknown [classifier] key {k!r}")
        rules = clf[k]
        if not isinstance(rules, list):
            raise ConfigError(f"[classifier] {k} must be a list of [class, regex]")
        for r in rules:
            if not (isinstance(r, list) and len(r) == 2):
                raise ConfigError(f"[classifier] {k}: entries are [class, regex]")
            _regex(r[1], f"[classifier] {k}")
        pol[k] = rules
    for k in ("transient", "fail_closed", "retryable"):
        if k in pol and k not in clf and isinstance(pol[k], list):
            for r in pol[k]:
                if isinstance(r, list) and len(r) == 2:
                    _regex(r[1], f"[policy] {k}")
    try:
        cfg.policy = Policy.from_dict(pol)
    except ValueError as e:
        raise ConfigError(f"[policy] {e}") from None
    if "state_dir" in d:
        if not isinstance(d["state_dir"], str):
            raise ConfigError("state_dir must be a string")
        cfg.state_dir = os.path.expanduser(d["state_dir"])
    mk = _table(d, "markers")
    for k in mk:
        if k not in ("rules", "require_marker"):
            raise ConfigError(f"unknown [markers] key {k!r}")
    if "rules" in mk:
        rules = []
        for r in mk["rules"] if isinstance(mk["rules"], list) else [None]:
            if not (isinstance(r, list) and len(r) == 2 and r[1] in MARKER_KINDS):
                raise ConfigError(f"[markers] rules are [regex, marker], marker in {', '.join(MARKER_KINDS)}")
            rules.append((_regex(r[0], "[markers]"), r[1]))
        cfg.markers = tuple(rules)
    if "require_marker" in mk:
        if not isinstance(mk["require_marker"], bool):
            raise ConfigError("[markers] require_marker must be true or false")
        cfg.require_marker = mk["require_marker"]
    ex = _table(d, "exec")
    for k in ex:
        if k not in ("command", "max_age_s", "retry_text", "continue_text", "resend_text", "notify_text"):
            raise ConfigError(f"unknown [exec] key {k!r}")
    if "command" in ex:
        cmd = ex["command"]
        if isinstance(cmd, str):
            cmd = shlex.split(cmd)
        if not (isinstance(cmd, list) and cmd and all(isinstance(x, str) for x in cmd)):
            raise ConfigError("[exec] command must be a non-empty string or list of strings")
        cfg.exec_command = cmd
    if "max_age_s" in ex:
        v = ex["max_age_s"]
        try:
            ok = not isinstance(v, bool) and isinstance(v, (int, float)) and 0 < float(v) < float("inf")
        except OverflowError:
            ok = False
        if not ok:
            raise ConfigError("[exec] max_age_s must be a positive finite number")
        cfg.exec_max_age_s = float(v)
    for k in ("retry", "continue", "resend", "notify"):
        if f"{k}_text" in ex:
            if not isinstance(ex[f"{k}_text"], str):
                raise ConfigError(f"[exec] {k}_text must be a string")
            cfg.templates[k] = ex[f"{k}_text"]
    jl = d.get("jsonl", [])
    if not isinstance(jl, list) or not all(isinstance(x, dict) and isinstance(x.get("path"), str) for x in jl):
        raise ConfigError("[[jsonl]] entries need a path")
    cfg.jsonl = [os.path.expanduser(x["path"]) for x in jl]
    ss = d.get("session", [])
    if not isinstance(ss, list):
        raise ConfigError("[[session]] must be an array of tables")
    for s in ss:
        if not isinstance(s, dict) or not isinstance(s.get("id"), str) or not isinstance(s.get("workdir"), str):
            raise ConfigError("[[session]] needs id and workdir")
        if sum(k in s for k in ("pidfile", "cmdline")) != 1:
            raise ConfigError(f"[[session]] {s.get('id')}: exactly one of pidfile, cmdline")
        if "cmdline" in s:
            _regex(s["cmdline"], f"[[session]] {s['id']} cmdline")
        extra = set(s) - {"id", "workdir", "pidfile", "cmdline", "cgroup"}
        if extra:
            raise ConfigError(f"[[session]] {s['id']}: unknown key {sorted(extra)[0]!r}")
        cfg.sessions.append(dict(s, workdir=os.path.expanduser(s["workdir"])))
    pr = _table(d, "proc")
    for k, v in pr.items():
        if k == "cpu_min_s" and isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            continue
        if k == "journal" and isinstance(v, (bool, list)):
            continue
        raise ConfigError(f"[proc] bad key or value {k!r}")
    cfg.proc = dict(pr)
    ad = _table(d, "adapters")
    for k, v in ad.items():
        if not isinstance(v, dict):
            raise ConfigError(f"[adapters.{k}] must be a table")
    cfg.adapters = dict(ad)
    return cfg


def load(path: str | None) -> Config:
    """Read the config. No path and no default file: defaults. A named file that is missing is an error."""
    if path is None:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
        path = os.path.join(base, "deadturn", "deadturn.toml")
        if not os.path.exists(path):
            return Config()
    try:
        with open(path, "rb") as f:
            d = tomllib.load(f)
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e.strerror}") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from None
    return parse(d)
