# AGENTS.md

deadturn decides retry, continue or human for coding-agent sessions it does not own, from an append-only JSONL event log. Standard-library Python 3.11+, Linux and macOS, no runtime dependencies.

## Layout

| Path | Role |
|---|---|
| `DESIGN.md` | The contract. Section 5 (state machine) and 12 (claims) first. |
| `docs/CLAIMS.md` | Generated: claim ID, deciding tests, mutants killed. |
| `src/deadturn/core/` | Pure: `machine.py` (`step`, `fold`, the lifecycle and orthogonal tables as data), `classify.py`, `policy.py`, `canon.py`. |
| `src/deadturn/store.py` | State directory, `state.json` fold cache, outbox, `deliver()` with `O_EXCL` claims. |
| `src/deadturn/log.py` | Append under `flock`; reader that skips and counts torn or bad lines. |
| `src/deadturn/hooks.py` | Claude Code and Codex payload mappers. |
| `src/deadturn/adapters/` | `jsonl` (tail a file) and `proc` (pids, cgroup `memory.events`, systemd-oomd journal, CPU, workdir processes). |
| `src/deadturn/cli.py` | `scan`, `watch`, `ingest`, `hook`, `replay`, `status`. |
| `tests/mutate.py` | Hand mutants M1 to M100; each must fail the claim tests. |
| `tests/vectors/` | Golden vectors and their expected actions. Regenerate with `make vectors`, never hand-edit. |
| `scripts/` | `make_vectors.py`, `claims.py` (writes `docs/CLAIMS.md`), `bench.py` (README numbers). |

## Commands

```sh
python -m pip install pytest==8.3.4 -e .
make verify                    # claim tests plus every mutant, about 3 min
python scripts/claims.py > docs/CLAIMS.md
python scripts/bench.py --out benchmarks/<host>.json
```

## Rules for changes

- The core imports only `__future__`, `dataclasses`, `enum`, `hashlib`, `json`, `re`, `typing`, `math` (C1). No clock, randomness, files or processes there: time is the event's `t`.
- Iterate maps and sets in sorted order inside the core. A replay must be byte-identical across machines (C2); a change that moves expected actions regenerates the vectors in the same commit and says why.
- A change to a claimed behavior updates `DESIGN.md`, the claim's test (named `test_C<id>_...`), its mutant in `tests/mutate.py` and `docs/CLAIMS.md` together.
- Lifecycle changes go through the `LIFECYCLE` and `TIMER_STATES` tables in `machine.py`; C6 enumerates every (state, event) pair against them.
- The core names no harness (C8). Harness glue is an adapter, and a harness-specific adapter is a separate package registered through the `deadturn.adapters` entry point.
- Shims exit 0 on every input; `scan` never lets one adapter's error stop another.
- No runtime dependencies. `pytest` is the only test dependency.
