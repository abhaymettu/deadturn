"""Adapters turn a harness into events: poll(cursor) -> (events, cursor). Built-ins plus `deadturn.adapters`
entry points (a plugin is enabled by an [adapters.<name>] table in deadturn.toml)."""

from __future__ import annotations

from importlib.metadata import entry_points
from typing import Any, Protocol

from ..config import Config


class Adapter(Protocol):
    name: str

    def poll(self, cursor: Any) -> tuple[list[dict[str, Any]], Any]: ...


def load(cfg: Config) -> tuple[list[Adapter], list[str]]:
    """The configured adapters, and one error line per adapter that could not be built (fail-open)."""
    from .jsonl import JsonlAdapter
    from .proc import ProcAdapter
    out: list[Adapter] = [JsonlAdapter(p) for p in cfg.jsonl]
    errors: list[str] = []
    if cfg.sessions:
        out.append(ProcAdapter(cfg.sessions, cfg.proc))
    if cfg.adapters:
        eps = {ep.name: ep for ep in entry_points(group="deadturn.adapters")}
        for name in sorted(cfg.adapters):
            ep = eps.get(name)
            if ep is None:
                errors.append(f"adapter {name}: no installed plugin registers it")
                continue
            try:
                out.append(ep.load()(cfg.adapters[name], cfg))
            except Exception as e:  # a broken plugin must not stop the others
                errors.append(f"adapter {name}: {type(e).__name__}: {e}")
    return out, errors
