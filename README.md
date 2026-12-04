# deadturn

Agents die without a word: an OOM kill, a 429, a turn that ends with nothing left to wake it. deadturn tells which, retries what a retry can fix, and replays every call from its log.

It watches coding-agent sessions it does not own (Claude Code, Codex, any runner that can print a line) and decides, per session, whether a death, a stall, a runaway command or an orphan process needs a **retry**, a **continue** or a **human**. It never spawns, kills or restarts anything. Standard-library Python 3.11+, Linux and macOS.

```
adapters (I/O)            core (pure)                          executor (I/O)
claude / codex hooks --+                                  +--> your command, once per action
jsonl files            |  events.jsonl --fold(step)--> actions   (O_EXCL claim), result appended
proc (pids, cgroups) --+                                  |      back to events.jsonl
t3 (plugin)          --+                                  +--> outbox.jsonl
```

## What it decides

| Seen | Decision |
|---|---|
| Run died: OOM, 429, 5xx, reset, Cloudflare challenge, unknown crash | `retry` after a class backoff (15 s or 60 s, jittered), at most 2 per 30 min per session |
| Run died: auth, quota, bad model, user cancel | `notify` the human at once, never retried |
| Third death in the window | breaker opens: `notify`; one probe retry after 30 min |
| 20 retries in the last hour across all sessions | storm guard: `notify` instead of retry |
| Turn ended with no completion marker, or a context roll with no new turn | `continue` once, if nothing it awaits is still running |
| Quiet session with a pending background task, subagent or child session | nothing: alive, waiting on work |
| Message queued 5 min, never started | treated as a death (`stuck`), retried |
| Awaited command past 45 min | `notify` once, naming it; killing it is a deadline's job |
| Process left in the workdir after the turn ended | `notify` once per process |

Every threshold is a `[policy]` key with that default.

## Quick start

```sh
pip install git+https://github.com/abhaymettu/deadturn@v0.1.0
```

Claude Code: add the shim to `~/.claude/settings.json` for `UserPromptSubmit`, `Stop`, `StopFailure`, `PostToolUse`, `SubagentStart`, `SubagentStop` and `SessionEnd`. Each call appends one event and exits 0.

```json
{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "deadturn hook claude", "async": true}]}]}}
```

Codex: `notify = ["deadturn", "hook", "codex"]` in `~/.codex/config.toml`. Anything else: print schema-v1 events (`DESIGN.md` section 3) to a file and list it under `[[jsonl]]`, or pipe them to `deadturn ingest`.

Then tell it how to act, in `~/.config/deadturn/deadturn.toml`:

```toml
[exec]
command = ["/usr/local/bin/agent-send"]          # gets one action as JSON on stdin
retry_text = "Your process stopped ({cls}). Continue from where you left off."
continue_text = "You stopped without a completion marker. Continue."

[markers]
require_marker = true                            # autonomous runners: an unmarked turn end is a stall
rules = [["^Stop:\\s*done", "done"], ["^Stop:\\s*waiting until (\\d\\d):(\\d\\d)", "wait_until"]]

[[session]]                                      # optional: vanished pids, OOM kills, CPU, workdir orphans
id = "my-session-id"
workdir = "~/code/project"
cmdline = "claude .*--session-id my-session-id"
```

Run one pass from a timer (`deadturn scan`), or loop (`deadturn watch --every 15`). `deadturn status` prints one line per session.

## Replay

The core is a pure function `step(state, event) -> (state, actions)`. Time comes from the events, jitter from a seeded hash, every map is walked in sorted order. The same log gives the same actions, byte for byte, on any machine.

```sh
deadturn replay events.jsonl                         # actions as canonical JSONL
deadturn replay events.jsonl --diff stricter.toml    # what another policy would have done differently
```

`tests/vectors/wave.jsonl` rebuilds a real incident with synthetic ids: six sessions died in one hour when a host's memory slice hit its cap. The policy then (one retry per session, three per hour overall) left 5 of them dead. Replayed under the defaults, every one gets its retry:

```sh
deadturn replay tests/vectors/wave.jsonl --diff tests/vectors/old-policy.toml
```

## Numbers

From `scripts/bench.py` (`benchmarks/linux-vps.json`; macOS numbers are uploaded by each CI run):

| Measure | Linux VPS, 8 vCPU |
|---|---|
| Replay throughput, 100,000 events | 95,000 events/s |
| One `scan` pass, 50 sessions with the `proc` adapter | p50 45 ms, p99 80 ms |
| OOM wave (C29): sessions left dead, old policy vs default | 5 vs 0 |
| Post-roll vector (C39), 105 quiet sessions, 98 with live work | 7 stall actions vs 105 for "not running means stalled" |

The last row is why liveness is judged from awaited work, never from run state: in nine days of production logs, 93% of sessions that were not running five minutes after a context roll were waiting on a background task, a subagent or a child session (`docs/FORENSICS.md`).

## Guarantees

Fail-closed where a retry burns a turn. Auth, quota, config and cancel are never retried. An invalid config exits 2, an unwritable state directory 75.

Fail-open where silence costs more. An unknown crash gets one bounded retry, a broken adapter is logged while the rest keep running, and unreadable OOM evidence leaves the cause to the text rules. Unknown liveness never triggers an automatic `continue`; it goes to a human.

Delivery is at most once. Each action runs your command once, guarded by an `O_CREAT|O_EXCL` claim; a lost one is caught by the 10 min recovery deadline.

Every claim is a test. The 69 claims in `DESIGN.md` map to tests in `docs/CLAIMS.md`, and the suite kills all 34 hand mutants of the core (`make verify`).

## Layout

| Path | Role |
|---|---|
| `DESIGN.md` | The contract: event and action protocols, state machine, breaker, claims. |
| `src/deadturn/core/` | Pure decision layer: `machine.py` (state machine as data), `classify.py`, `policy.py`, `canon.py`. |
| `src/deadturn/store.py`, `log.py`, `cli.py` | State directory, fold cache, outbox, delivery, commands. |
| `src/deadturn/hooks.py`, `adapters/` | Claude Code and Codex shims; `jsonl` and `proc` adapters. |
| `tests/vectors/` | Golden vectors: events in, expected actions out. |
| `docs/` | Claims map, production forensics, prior art. |

T3 Code support lives in a separate package, [`deadturn-t3`](https://github.com/abhaymettu/deadturn-t3); the core names no harness.

## Not in v0.1.0

Spawning or killing processes, phone or chat delivery, routing chains, LLM classification, multi-host, Windows, log compaction. `DESIGN.md` section 11 lists each cut and why. MIT license.
