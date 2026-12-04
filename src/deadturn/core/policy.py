"""Policy: every threshold of the design, with its default, plus the classifier rule table. Pure."""

from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
from typing import Any

# (class, regex) in match order. Generic words only; replaceable through [classifier] in deadturn.toml.
TRANSIENT_FIRST: tuple[tuple[str, str], ...] = (
    ("provider", r"cloudflare|cf-ray|just a moment\.\.\.|attention required!|checking your browser|challenge-platform"),
)
FAIL_CLOSED: tuple[tuple[str, str], ...] = (
    ("auth", r"\b401\b|\b403\b|unauthori[sz]ed|forbidden|authentication[ _](failed|error|required)|"
             r"invalid[ _-](api[ _-]?key|x-api-key|token|credentials)|not logged in|please (run /)?log ?in|"
             r"(oauth )?token (has )?(expired|been revoked)|login required"),
    ("quota", r"quota|usage limit|credit balance|insufficient[ _](credits?|balance|funds|quota)|billing|"
              r"out of (credits|usage)|(daily|weekly|monthly) limit|hit your (usage )?limit|plan limit"),
    ("config", r"invalid[ _]model|unknown model|unsupported model|model[ _]not[ _]found|no such model|"
               r"model .{0,40}does not exist|invalid (config|configuration)|configuration error"),
    ("cancelled", r"cancel+ed by (the )?user|user (cancel+ed|aborted|interrupted)|interrupted by (the )?user|"
                  r"request (was )?(cancel+ed|aborted)|aborted by (the )?user"),
)
RETRYABLE: tuple[tuple[str, str], ...] = (
    ("oom", r"out of memory|\boom\b|oom[- _]?kill|killed process|cannot allocate memory|memory\.max|"
            r"memory limit (exceeded|reached)"),
    ("rate_limit", r"\b429\b|rate[ _-]?limit|too many requests|throttl"),
    ("connection", r"econnreset|econnrefused|etimedout|eai_again|connection (reset|refused|closed|error|aborted)|"
                   r"network (error|unreachable|is unreachable)|socket hang up|timed out|timeout|getaddrinfo|"
                   r"broken pipe|fetch failed"),
    ("restart", r"sigterm|\bterminated\b|shutting down|server restart|host restart|reboot"),
    ("provider", r"\b5\d\d\b|overloaded|internal server error|bad gateway|service unavailable|"
                 r"gateway time-?out|upstream|api error"),
)
EXIT_CLASS = {137: "oom", 143: "restart"}
SIGNAL_CLASS = {9: "oom", 15: "restart"}
SIGNAL_NAMES = {"KILL": 9, "TERM": 15}
SLOW = ("rate_limit", "provider")


def _finite(x: Any) -> bool:
    """A non-negative number a float holds: not a bool, NaN, infinity or an integer past the float range (C49)."""
    if not isinstance(x, (int, float)) or isinstance(x, bool):
        return False
    try:
        return 0 <= float(x) < float("inf")
    except OverflowError:
        return False


@dataclass(frozen=True)
class Policy:
    max_retries: int = 2
    window_s: float = 1800.0
    cooldown_s: float = 1800.0
    healthy_s: float = 120.0
    storm_per_hour: int = 20
    fast_steps: tuple[float, ...] = (15.0, 60.0)
    slow_steps: tuple[float, ...] = (60.0, 300.0)
    jitter: float = 0.5
    seed: str = "0"
    idle_s: float = 600.0
    roll_s: float = 300.0
    stuck_s: float = 300.0
    recover_s: float = 600.0
    auto_reset_s: float = 1800.0
    auto_per_hour: int = 3
    silent_s: float = 1800.0
    runaway_s: float = 2700.0
    orphan_grace_s: float = 60.0
    refused_ttl_s: float = 21600.0
    transient: tuple[tuple[str, str], ...] = TRANSIENT_FIRST
    fail_closed: tuple[tuple[str, str], ...] = FAIL_CLOSED
    retryable: tuple[tuple[str, str], ...] = RETRYABLE

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Policy":
        """Build from a [policy] table (plus optional rule tables). Unknown keys or wrong types raise ValueError."""
        kinds = {f.name: f for f in fields(cls)}
        out: dict[str, Any] = {}
        for k, v in d.items():
            if k not in kinds:
                raise ValueError(f"unknown policy key {k!r}")
            default = getattr(cls(), k)
            if isinstance(default, tuple):
                if not isinstance(v, (list, tuple)):
                    raise ValueError(f"{k} must be a list")
                if k.endswith("_steps"):
                    if not v or not all(_finite(x) for x in v):
                        raise ValueError(f"{k} must be a non-empty list of finite non-negative numbers")
                    out[k] = tuple(float(x) for x in v)
                else:
                    rules = []
                    for r in v:
                        if not (isinstance(r, (list, tuple)) and len(r) == 2 and all(isinstance(x, str) for x in r)):
                            raise ValueError(f"{k} entries must be [class, regex]")
                        rules.append((r[0], r[1]))
                    out[k] = tuple(rules)
            elif k == "seed":
                if not isinstance(v, (str, int)) or isinstance(v, bool):
                    raise ValueError("seed must be a string or integer")
                out[k] = str(v)
            elif isinstance(default, int):
                if not isinstance(v, int) or isinstance(v, bool) or v < 0:
                    raise ValueError(f"{k} must be a non-negative integer")
                out[k] = v
            else:
                if not _finite(v):
                    raise ValueError(f"{k} must be a finite non-negative number")  # NaN would stop every timer
                out[k] = float(v)
        return replace(cls(), **out)

    def to_dict(self) -> dict[str, Any]:
        return {f.name: (list(map(list, v)) if isinstance(v := getattr(self, f.name), tuple) and v and
                         isinstance(v[0], tuple) else list(v) if isinstance(v, tuple) else v) for f in fields(self)}
