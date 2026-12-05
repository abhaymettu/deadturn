# deadturn v0.1.0: engineering spec

Silent-failure detection and bounded recovery for coding-agent sessions, from outside the harness.

Status: v0.1.0 contract. Evidence per `docs/FORENSICS.md` and `docs/PRIOR-ART.md`; claim map in `docs/CLAIMS.md`.

Mechanisms: explicit state machine, circuit breaker, fail-closed vs fail-open, deterministic replay.

## 0. Frame

Ceiling: a harness-agnostic Unix/Python primitive that observes agent sessions it does not own, decides per session whether a death, a stall, a runaway command or an orphan needs a retry, a continue or a human, and replays every decision byte for byte from its event log. Above it: native checkpointing and process supervision inside the agent SDKs themselves (Layer C), where a runtime would never lose a turn in the first place. deadturn is the right layer until runtimes ship that, and stays useful after, because a harness runs several runtimes and a host can still OOM.

One sentence of scope: **deadturn decides; adapters observe and act.** It never spawns, kills, fences or restarts a process.

## 1. Neighbors and boundaries

| Tool | Owns | deadturn never |
|---|---|---|
| `psi-slot` | admission of heavy commands (slots, PSI + busy gate), CPU fencing, process-tree deadline and teardown (`--max-s`) | admits, fences, sets deadlines or kills. A runaway report names the command; bounding it is `psi-slot run --max-s` |
| `hookc` | the synchronous path between agent and model: hook gating under 2 ms, output compaction, prompt-cache prefix audit | sits on the tool-call path or rewrites output. Its Claude Code shim is one async append, exit 0, and can be gated by hookc like any hook |
| `continuity` | a conversation's memory across context restarts | reads or writes memory. It sees only that a roll happened and whether the fresh context started |
| systemd, supervisord | spawning and restarting processes they own | spawns or restarts processes. `retry` is a message to the session, delivered by the harness |

## 2. Architecture

```
 adapters (I/O)                 core (pure)                        executor (I/O)
 ------------------             ---------------------------        ------------------
 jsonl / claude hook  --+                                    +-->  deliver: claim id (link),
 codex notify           |  events.jsonl  fold(step)  actions |      run --exec CMD with the action
 proc (Linux, macOS)    +-->  (append, -----------------> ---+      on stdin, append action_result
 t3 (plugin package)    |     flock)      State x Event              to events.jsonl
                        +-- tick                -> State x [Action]
```

1. **Core** (`deadturn.core`): `step(state, event, policy) -> (state, actions)`. Pure: no clock, no randomness, no filesystem, no subprocess, no network. Time is the event's `t`. Jitter comes from a hash of the seed and the attempt.
2. **Log** (`events.jsonl`): the single source of truth. State is `fold(step, events)`; `state.json` is a cache holding the fold and the byte offset it covers.
3. **Adapters** turn a harness into events and are the only code that reads the outside world. Each adapter keeps its own cursor file.
4. **Executor** turns actions into effects through one user command and records each result back into the log as an event, so replay sees exactly what happened.

Python 3.11+ (`tomllib`), standard library only at runtime. Linux and macOS. No daemon: `deadturn scan` is one idempotent pass for a systemd timer, launchd, cron or a hook; `deadturn watch --every S` is a loop around `scan`.

## 3. Event protocol (input), schema v1

One JSON object per line. Required on every event: `v` (1), `eid` (string, unique per source, derived from source keys so a re-scan yields the same id), `t` (float, Unix seconds), `kind`. Required for all kinds except `tick`: `session` (string).

| kind | fields | meaning |
|---|---|---|
| `turn_started` | `run` | a turn (one agent run) began |
| `turn_ended` | `run`, `marker` in `done`, `wait`, `wait_until`, `none`; `due` when `wait_until` | the turn finished without error |
| `run_failed` | `run` (optional only when `vanished` is true); optional `error` (full text), `exit`, `signal`, `oom` (bool), `vanished` (bool) | the turn ended in error, or (`vanished`) the agent process disappeared; a `vanished` event without `run` takes the `run` of the turn in flight, which `RUNNING` always has |
| `run_queued` | `run` | a message was accepted and waits to start |
| `turn_refused` | `ref` (opaque message reference), `reason` = `busy` | the runtime refused a new turn because the agent still runs background work |
| `roll` | `run` | the session handed off to a fresh context and expects a new turn |
| `progress` | `source` in `output`, `tool`, `cpu` | evidence that a running turn is moving |
| `work_started` | `work`, `wkind` in `command`, `subagent`, `child`, `timer`; `label`; `due` for `timer` | the agent now awaits this work |
| `work_ended` | `work` | awaited work finished |
| `proc_seen` | `pid`, `start`, `cmd`, `pstate` in `busy`, `idle`, `zombie` | a process in the session workdir that is not the agent runtime |
| `proc_gone` | `pid`, `start` | that process exited |
| `parent_gone` | `reason` | the session's supervisor is gone |
| `session_closed` | `reason` | the harness closed, archived or parked the session |
| `action_result` | `action` (id), `ok` (bool), `note` | the executor's outcome for one action |
| `probe_failed` | `probe` in `work`, `proc` | an adapter could not read a liveness source this pass |
| `tick` | | time passes; written by `scan` each pass |

Unknown `kind` or `v`: the line is counted and skipped. A line that does not parse is counted and skipped (a torn final line after a crash).

## 4. Action protocol (output)

Every action: `id` (16 hex chars of `sha256` over the JSON array `[session, type, key]`, so no field value can collide with another split), `type`, `session`, `t`, `to` (`session`, `parent` or `fallback`), `kind`, `detail` (one line, at most 400 chars).

| type | to | effect the executor performs |
|---|---|---|
| `retry` | `session` | send the retry message (config template) into the session; fields `run`, `attempt`, `cls`, `max` |
| `continue` | `session` | send the continue message into a stalled session; field `reason` in `idle`, `roll`, `wait_until` |
| `resend` | `session` | send the refused message `ref` again |
| `notify` | `parent` or `fallback` | tell a human or coordinator; `level` in `act`, `info`; a `no_restart` also carries `action`, the recovery action it is about |

`notify.kind` values: `fail_closed`, `breaker_open`, `storm`, `retry_undelivered`, `no_restart`, `stall`, `stall_unverified`, `hung`, `runaway`, `orphan`, `parent_gone`, `refused_expired`.

`detail` longer than 400 chars is cut to 397 and ends in `...`.

The `key` in each action `id`, so that one cause yields one id:

| Action | key |
|---|---|
| `retry` | `run|attempt` (attempt counts emissions for that session, 1-based) |
| `continue` | `reason|run` (the run whose end armed the stall) |
| `resend` | `ref` |
| `notify` `fail_closed`, `breaker_open`, `storm`, `hung` | `kind|run` |
| `notify` `retry_undelivered`, `no_restart` | `kind|recovery` (the smallest action id among the recovery actions that put the session in `RECOVERING`) |
| `notify` `stall`, `stall_unverified` | `kind|run` |
| `notify` `runaway` | `kind|work` |
| `notify` `orphan` | `kind|pid|start` |
| `notify` `parent_gone` | `kind` |
| `notify` `refused_expired` | `kind|ref` |

## 5. Session state machine

Lifecycle states, exactly one per session:

| State | Meaning |
|---|---|
| `NEW` | no turn seen |
| `QUEUED` | a run was queued and has not started |
| `RUNNING` | a turn is in flight |
| `ENDED` | the last turn ended `done` |
| `WAITING` | the last turn ended `wait`, or `wait_until` with a due time |
| `SUSPECT` | the last turn ended `none`, or the session rolled; a stall check is due |
| `BACKOFF` | the run died or is stuck; a retry is due |
| `RECOVERING` | a retry or continue went out; a new turn is expected by a deadline |
| `ESCALATED` | a human was told; no automatic action until a new turn starts |
| `CLOSED` | terminal; every later event for the session is ignored |

Orthogonal fields (not states): awaited work `W` (map work id to kind, start, label), refused messages `R`, breaker (section 6), auto-continue log, `last_progress`, seen event ids, process table `P`, `to` route.

Transition table. "Liveness" means `W` is non-empty.

Time and timers. On each event the fold first sets `now = max(now, t)`, then fires every timer with `due <= now` across all sessions in (`due`, `session`, `timer_kind`, `timer_key`) order, then applies the event. A timer fires at its own `due` (or at the previous event's time, when it was set already past): what it emits carries that time and what it arms counts from it, so the actions of a log do not depend on how often ticks arrive. `timer_kind` order is fixed: `backoff`, `stuck`, `recover`, `stall`, `wait_until`, `hung`, `runaway`, `orphan`, `refused_ttl`; `timer_key` is the run, work id, `pid|start` or `ref` the timer belongs to. A `tick` only advances `now`. Every iteration over a map or set inside the core is in sorted key order, so a fold and a fold reloaded from `state.json` walk the same order. This order is part of the contract: it is what makes a replay of the same log produce the same actions.

Event dedupe is per session by `eid`. A `tick` carries no `session` and is never deduped; a repeated tick only advances `now` again, which is a no-op.

| Event or timer | From | To | Actions |
|---|---|---|---|
| `run_queued` | any but `ESCALATED`, `CLOSED` | `QUEUED` unless `RUNNING` (then unchanged); records `queued = (run, t)` | none |
| `turn_started` | any but `CLOSED` | `RUNNING`; clears `queued` | cancels any pending retry or continue silently |
| `turn_ended` `done` | any but `CLOSED`; in `ESCALATED` only for a run other than `escalated_run` | `ENDED` | breaker success check (6.3) |
| `turn_ended` `wait` | any but `CLOSED`; in `ESCALATED` only for a run other than `escalated_run` | `WAITING` | breaker success check |
| `turn_ended` `wait_until` | any but `CLOSED`; in `ESCALATED` only for a run other than `escalated_run` | `WAITING`, timer at `due` | breaker success check |
| `turn_ended` `none` | any but `CLOSED`; in `ESCALATED` only for a run other than `escalated_run` | `SUSPECT`, timer `idle_s` | breaker success check |
| `roll` | `RUNNING`, `ENDED`, `SUSPECT` | `SUSPECT`, timer `roll_s` | none |
| `run_failed` | any but `CLOSED`, `ESCALATED` (with `vanished`: only `RUNNING`; elsewhere a vanished process is a normal exit and is ignored) | `BACKOFF` or `ESCALATED` per 6 | `retry` later, or `notify` |
| `run_failed` | `ESCALATED` | unchanged | a fail-closed class: `notify` `fail_closed` once per run; any other class, and any `vanished`: nothing. Never a `retry` |
| timer stuck: `queued` set, state not `RUNNING`, `W` empty, `now >= max(queued.t, left_running_at) + stuck_s` | any but `RUNNING`, `ESCALATED`, `CLOSED` | clears `queued`, then as `run_failed` with class `stuck` | as `run_failed` |
| timer `idle_s` / `roll_s` | `SUSPECT` | see 7.1 | `continue`, `notify` or none |
| timer `due` | `WAITING` (`wait_until`) | `SUSPECT`, then 7.1 runs at once | as 7.1, with `continue` reason `wait_until` |
| timer backoff `due`, storm guard has room | `BACKOFF` | `RECOVERING`, timer `recover_s` | `retry`; attempt recorded, breaker transition applied (6.3) |
| timer backoff `due`, storm guard full | `BACKOFF` | `ESCALATED` | `notify` `storm`; no attempt, breaker unchanged, no `recover_s` timer |
| timer `recover_s` | `RECOVERING` | `ESCALATED` | `notify` `no_restart` |
| `action_result` ok false whose `action` is a `retry`, `continue` or `resend` that put the session in `RECOVERING` | `RECOVERING` | `ESCALATED` | `notify` `retry_undelivered`; a result for any other action id changes nothing |
| `session_closed` | any | `CLOSED`; clears `R`, `W`, `queued` and every timer but `orphan` | none |

Every transition into `ESCALATED` records `escalated_run` (the run that caused it, if any) and clears `queued`, any pending retry and the stuck timer; `run_queued` is ignored there. Only evidence that the agent ran again leaves `ESCALATED`: a `turn_started`, or a `turn_ended` for a run other than `escalated_run` (then the turn-end rows apply as usual, since the session is demonstrably alive). A late `turn_ended` for `escalated_run` itself changes nothing. Nothing else in `ESCALATED` schedules a `retry`, `continue` or `resend`.

A `turn_ended` whose run was never seen to start (the adapter attached mid-turn) is applied, but that turn is never a healthy run. A `turn_ended` for the queued run that was never seen to start is a withdrawal, not a turn end: it clears `queued` and the stuck timer, moves `QUEUED` to `WAITING` (the human withdrew the message), and in any other state changes nothing, so a live turn or a pending retry is untouched. An adapter reports a queued message withdrawn before it starts as a `turn_ended` `wait` for that run. `left_running_at` is the `now` at which the session last left `RUNNING`; a message queued behind a live turn is therefore judged stuck only `stuck_s` after that turn ends. In `CLOSED` every event is ignored except `proc_seen` and `proc_gone` (7.5).

Every (state, event kind) pair not in the table leaves the **lifecycle state** unchanged. The remaining event kinds never change lifecycle state directly; each has one handler for orthogonal fields, and those handlers are the only other code that may emit actions:

| Event | Handler |
|---|---|
| `turn_refused` | 6.6 (adds to `R`) |
| `work_started`, `work_ended` | 7.1 (`W`, stall re-arm), 7.4 (runaway timer); `work_ended` also runs the 6.6 resend check |
| `progress` | 7.3 (`last_progress`) |
| `proc_seen`, `proc_gone` | 7.5 (`P`, orphan timer) |
| `probe_failed` | 7.1 (liveness unknown flag) |
| `parent_gone` | 7.5 (`to`, one `notify`) |
| `tick` | timers only |

Any lifecycle transition into `ENDED`, `WAITING` or `SUSPECT` also runs the 6.6 resend check after the transition. A `resend` is a wake: when one goes out on the same event that would emit a 7.1 `continue`, the `continue` is not emitted, it spends no auto-continue budget, and the session goes to `RECOVERING` with every `resend` of that event as its recovery actions (so `recover_s` applies, and an `action_result` with `ok = false` for any of them escalates). Both tables are data in `core/machine.py`, and a test enumerates every (state, event kind) pair against them.

## 6. Deaths: classification, breaker, storm guard, backoff

### 6.1 Classifier

`classify(error, exit, signal, oom) -> (cls, retryable)`. First match wins, in this order:

1. `oom` is true: `oom`, retryable. Structured kernel evidence beats any text.
2. Transient-first text (a Cloudflare challenge page arrives as a 403 and must not read as auth): `provider`, retryable.
3. Fail-closed texts, in order `auth`, `quota`, `config`, `cancelled`: not retryable.
4. Retryable texts, in order `oom` (also `exit` 137 or `signal` 9), `rate_limit`, `connection`, `restart` (also `exit` 143 or `signal` 15), `provider`.
5. Nothing matched: `crash`, retryable. Fail-open: a session left dead costs more than one bounded retry.

The kind `stuck` (6.0 timer) is class `stuck`, retryable, without text. The default rule table ships from production (FORENSICS section 2, F1 to F3), generic words only, and is replaceable in config. The classifier always reads the whole error text.

Speed: `rate_limit` and `provider` are `slow` (backoff `60, 300` s); every other retryable class is `fast` (`15, 60` s).

### 6.2 Fail-closed path

A non-retryable class goes straight to `ESCALATED` with `notify` `fail_closed`, level `act`, the class and the first 300 chars of the error. No retry, no breaker attempt spent.

### 6.3 Per-session circuit breaker

States `CLOSED`, `OPEN`, `HALF_OPEN`. `attempts` is the list of retry emission times inside `window_s`.

| Breaker state | On a retryable death | On a healthy run | On time |
|---|---|---|---|
| `CLOSED` | if `len(attempts) < max_retries`: verdict retry. Else: `OPEN`, `opened_at = now`, `notify` `breaker_open` | clear `attempts` | attempts older than `window_s` drop |
| `OPEN` | if `now - opened_at < cooldown_s`: `notify` `breaker_open` (once per run). Else: verdict probe | `CLOSED`, clear | none |
| `HALF_OPEN` | `OPEN`, `opened_at = now`, `notify` `breaker_open` | `CLOSED`, clear | none |

A verdict of retry or probe sends the session to `BACKOFF` and changes nothing else. The breaker changes only when the retry is **emitted** (backoff due, storm guard has room, section 5): the attempt is appended to `attempts`, and a probe moves `OPEN` to `HALF_OPEN`. A retry that is never emitted (the session came back, or the storm guard was full) spends nothing and opens nothing.

A healthy run is a `turn_ended` (any marker) whose turn lasted at least `healthy_s` since its `turn_started`. Defaults: `max_retries = 2`, `window_s = 1800`, `cooldown_s = 1800`, `healthy_s = 120`.

An attempt is recorded when the `retry` action is emitted, not when it is delivered: a delivery that never reports back still spends budget, so a broken executor cannot loop.

### 6.4 Host-wide storm guard

Separate from the breaker, with its own threshold sized for a wave, not for one session (FORENSICS 1.2). The core keeps every `retry` emission time across all sessions for the last 3,600 s. The guard is checked at one place only, when a backoff comes due: with `storm_per_hour` (default 20) already in that window, the retry is not emitted, the session goes to `ESCALATED` with `notify` `storm`, and the breaker is untouched. The guard counts retries emitted, never deaths seen.

### 6.5 Backoff with replayable jitter

`delay(cls, n) = steps[cls_speed][min(n, len) - 1] * (1 + jitter * u)`, with `u = int(sha256(seed|session|run|n)[:8], 16) / 2**32` and defaults `jitter = 0.5`, `seed` from config. The retry is due at `now + delay`. When it comes due, it is emitted only if the session is still in `BACKOFF`; a session that came back by itself (`turn_started`) drops it silently. A newer death while in `BACKOFF` replaces the pending retry's run, class and error but keeps the earlier `due`, so a stream of deaths can never postpone the retry, and the retry (with its attempt) still goes out on time. A fail-closed newer death moves the session to `ESCALATED` and drops the pending retry.

### 6.6 Refused is not dead

`turn_refused` never changes lifecycle state and never touches the breaker. The `ref` joins `R`; `turn_refused` itself never runs the resend check (a refusal while `W` looks empty means the adapter cannot see the work, and resending at once would be refused again). The resend check runs on `work_ended` and on every lifecycle transition into `ENDED`, `WAITING` or `SUSPECT`: if `W` is then empty and the state is one of `NEW`, `ENDED`, `WAITING`, `SUSPECT`, each `ref` in `R` produces one `resend` and leaves `R`, and the session enters `RECOVERING` with the `recover_s` deadline, as for a retry: a failed delivery is `retry_undelivered`, silence is `no_restart`. A ref no check ever releases is dropped at `refused_ttl_s` with its `notify`. In `QUEUED`, `RUNNING`, `BACKOFF`, `RECOVERING` and `ESCALATED` the refs wait (a dead or escalated session gets no message but its retry); `session_closed` clears `R`. A `ref` older than `refused_ttl_s` (21,600) leaves `R` with `notify` `refused_expired`, level `info`.

## 7. Stalls and liveness

### 7.1 Idle and post-roll stall (`SUSPECT`)

Defaults: `idle_s = 600`, `roll_s = 300`, `stuck_s = 300`, `recover_s = 600`, `seed = 0`. When the `SUSPECT` timer comes due:

1. `W` is non-empty: no action. The session is alive and waiting on work. The timer re-arms for `idle_s` when `W` next becomes empty.
2. A `probe_failed` for `work` arrived since the turn ended: liveness is unknown. `notify` `stall_unverified`, level `info`, never a `continue`; state `ESCALATED`. The automatic action requires positive evidence of idleness; the human report does not.
3. Otherwise the session is stalled. The `continue` reason is the cause that put the session in `SUSPECT` (`idle`, `roll` or `wait_until`) and stays so across re-arms. If the auto-continue budget allows (no `continue` for this session in the last `auto_reset_s` = 1,800, and fewer than `auto_per_hour` = 3 in the last hour): `continue`, state `RECOVERING`. Else `notify` `stall`, level `act`, state `ESCALATED`.

Every stall action's detail names the busy processes in `P` for that session, if any ("a process is still running in the workdir"). Processes never count as liveness: nothing wakes the agent when an unawaited process exits (FORENSICS 2, F10).

### 7.2 Turn end without a marker

Marker rules (8.1) always run when configured; `wait` and `wait_until` work in both modes. `require_marker` decides only what a turn end with **no** matching rule becomes: `done` with the default `require_marker = false` (a plain interactive session that stops and waits for its user is not stalled), `none` with `require_marker = true` (autonomous runners opt in).

### 7.3 Hung running turn

In `RUNNING`, when `now - max(last_progress, turn start) >= silent_s` (default 1,800) and `W` is empty: `notify` `hung`, level `act`, once per run. Never a retry: the process is still there, and a second turn would race it. A `progress` event (output, tool call, or the proc adapter's CPU evidence) resets the silence clock, so a 40 min compile with CPU in its tree is never reported.

### 7.4 Runaway awaited work

For each `W` entry of `wkind` `command` older than `runaway_s` (default 2,700): `notify` `runaway`, level `act`, once per work id, naming the label and age. The core never asks for a kill.

### 7.5 Orphans

1. **Process orphans.** For a session in `ENDED`, `WAITING`, `ESCALATED` or `CLOSED`, a `proc_seen` that stays in `P` for `orphan_grace_s` (default 60) past the end of the last turn emits `notify` `orphan`, level `info` for `idle`, `act` for `busy` and `zombie`, once per (`pid`, `start`). `CLOSED` sessions still receive `proc_seen` for this one purpose.
2. **Parent gone.** `parent_gone` sets `to = fallback` for every later `notify` of that session and emits `notify` `parent_gone` once, to `fallback`.

## 8. Adapters

All adapters share one contract: `poll(cursor) -> (events, cursor)`, deterministic `eid`s from source keys, read-only access to their source, and `probe_failed` instead of silence when a liveness source cannot be read. Adapter errors are caught by `scan`, logged, and never stop other adapters or the core (fail-open for observation).

### 8.1 `jsonl` and runtime shims (Claude Code, Codex, any CLI runner)

- `deadturn ingest`: validated events on stdin, appended under `flock`. Any runner that can print a line can be watched.
- `[[jsonl]]` sources: tailed by byte offset; the cursor also records the file's device and inode, and a file shorter than the offset or with a new inode is read from its start.
- `deadturn hook claude`: reads one Claude Code hook payload on stdin, maps `UserPromptSubmit` to `turn_started`, `Stop` to `turn_ended` (marker rule applied to the last assistant message from the transcript path), `StopFailure` to `run_failed` with its error, `PostToolUse` to `progress` `tool`, `SubagentStart` / `SubagentStop` to `work_started` / `work_ended`, `SessionEnd` to `session_closed`. Appends and exits 0 in every case; a SIGKILL runs no hook, which is what 8.2 is for.
- `deadturn hook codex`: the `notify` program; `agent-turn-complete` maps to `turn_ended`. With Codex hooks on: `Stop`, `SessionEnd`, `SubagentStart` / `SubagentStop` as above, and `PostModelRequest` with outcome `failed` to `run_failed`.
- Marker rule (config): a list of `(regex, marker)` tried on the last non-empty line of the final assistant message, for example `^Stop:\s*done` to `done`, `^Stop:\s*waiting until (\d\d):(\d\d)` to `wait_until`. No rule matched: `done`, or `none` under `require_marker = true` (7.2).

### 8.2 `proc`: process, cgroup and OOM watcher

Config per session: a pid source (a pidfile or a `cmdline` regex; hook payloads carry no pid) and a workdir.

- **Vanished agent.** The agent pid seen on the last poll is gone (or its start time changed): `run_failed` with `vanished = true`, `error = "process vanished"`, no `run` (the core fills in the turn in flight), and `eid = vanished|pid|start`. The adapter does not read core state; the core applies the event only in `RUNNING` (section 5). The exit status of a non-child is not knowable, so no exit code is invented.
- **OOM evidence (Linux).** Before emitting that `run_failed`, read the agent cgroup's `memory.events` `oom_kill` counter and compare with the last poll; an increase sets `oom = true`. Also scan the journal for `systemd-oomd` kill lines naming that cgroup since the last poll (`journalctl --user -u systemd-oomd` or system scope if readable). Either source sets `oom = true`. Neither readable: `oom` stays absent, never false-positive.
- **CPU progress.** Sum `utime + stime` over the agent's descendant tree (`/proc/<pid>/task/*/children` walk; `ps -o ppid,time` on macOS). An increase of at least `cpu_min_s` (default 1.0 s) since the last poll emits `progress` `cpu`.
- **Workdir processes.** Processes whose cwd is inside the workdir (`/proc/*/cwd` on Linux, `lsof -a -d cwd -Fpn` on macOS), minus the agent's own tree up to and including the runtime process, become `proc_seen` with `pstate`: `zombie` for state `Z`, `busy` when their CPU rose by `cpu_min_s` since the last poll, else `idle`. A known pid no longer present becomes `proc_gone`.
- Any read failure on the work tree emits `probe_failed` `work`; on the workdir scan, `probe_failed` `proc`. The workdir is compared after resolving symlinks. A cwd the kernel will not show (another user's or a non-dumpable process) is outside the scan; a pass that reads no cwd at all is a read failure.

### 8.3 `t3`: T3 Code `state.sqlite` (separate package `deadturn-t3`)

Lives outside the core distribution, registered through the `deadturn.adapters` entry point. The core package has no import, path or table name of T3 Code; a test greps for them.

- Opens the database read-only (`file:...?mode=ro`, `uri=True`), with a 2 s busy timeout.
- **Schema guard.** Checks the projection tables and columns it reads (runs, turn items, provider threads, subagents, scheduled tasks); any missing: one log line, no events, exit 0.
- Runs: the first poll of a thread reads its newest run and every older unfinished one, and reports nothing for a run that finished more than 600 s before that poll (it is history, with nothing to diff against); later polls follow every run from the oldest unfinished one. Turn-item updates on a running run give `progress` `output`. Diffing runs between polls gives `run_queued`, `turn_started`, `turn_ended` (marker rule on the final assistant message), `run_failed` (whole error text from the last error turn item). A failed run whose error text says the runtime still runs background work becomes `turn_refused` instead, followed by `turn_ended` `wait` for that run when it was seen started or queued (a queued one is withdrawn, which clears `queued`, C30c). Within one poll, work events go before run events, so a turn end sees the task it left running. A run interrupted or cancelled after it started ends as `turn_ended` `wait` (a human stopped it); one withdrawn before it started ends as `turn_ended` `wait` for that run, which clears `queued` (C30c).
- Work: `pendingBackgroundTasks`, running subagent rows (younger than 3 h), running child threads and enabled scheduled tasks diff into `work_started` / `work_ended`.
- Executor template: `t3 thread send <session> -` (message on stdin) for `retry`, `continue` and `resend`; `notify` to a configured coordinator thread.

## 9. Configuration, CLI, state directory

`deadturn.toml` (or `--config`): `[policy]` (every threshold above, with the defaults given), `[classifier]` (optional rule-table override), `[markers]`, `[[session]]` entries for `proc`, `[exec]` (`command`, `max_age_s`, templates for retry and continue text), `seed`. Invalid config: exit 2, nothing runs (fail-closed).

| Command | Does |
|---|---|
| `deadturn scan` | lock (`flock` on `scan.lock`, non-blocking; a held lock exits 0), poll adapters, append a `tick`, fold new events, deliver new actions |
| `deadturn watch --every S` | `scan` in a loop |
| `deadturn ingest` | append validated events from stdin |
| `deadturn hook claude|codex` | runtime shims, 8.1 |
| `deadturn replay LOG [--policy P]` | pure fold of a log, actions as canonical JSONL on stdout; no state directory touched |
| `deadturn replay LOG --diff P2` | the actions that differ between the configured policy and `P2` |
| `deadturn status` | one line per session: state, breaker, `W` size, next timer |

State directory (default `$XDG_STATE_HOME/deadturn`): `events.jsonl`, `state.json` (fold cache plus byte offset), `outbox.jsonl`, `claims/<action id>`, `cursors/<adapter>`, `scan.lock`. Writes are temp file plus `os.replace`. A `state.json` that is missing, unparsable, folded past the log's end or over a log prefix whose sha256 differs is rebuilt by folding `events.jsonl` from the start. `policy-edit.json` records the last policy edit (policy hash and hold window, C46b), so a cache lost after an edit rebuilds the state that edit made. A state directory that cannot be created or written: exit 75, nothing runs.

Delivery: for each action in the outbox, create `claims/<id>` as a hard link of a temp file already holding the decision (`not run` or empty), which fails if the claim exists; only the creator runs `exec.command` with the action JSON on stdin (timeout 30 s), then appends `action_result`. A crash between claim and result leaves a claim with no result: that action is never re-run, and `recover_s` turns the silence into `no_restart`. At-most-once delivery is the deliberate side: a duplicated retry costs a turn and can race a live agent; a missing one is caught by the deadline.

Canonical JSON: `sort_keys=True`, `separators=(",", ":")`, floats via `repr` rounded to milliseconds, UTF-8, one `\n` per line.

## 10. Fail-closed vs fail-open, per check

| Check | On its own failure | Why |
|---|---|---|
| Classifier, no rule matched | open: `crash`, retryable | bounded by the breaker; a dead session costs more |
| Auth, quota, config, cancel | closed: never retried | a retry cannot fix them and burns a turn |
| Liveness probe unreadable | closed for `continue`, open for `notify` | an automatic action needs evidence; a human report does not |
| OOM evidence unreadable | open: `oom` absent, text rules still apply | never invent a cause |
| Adapter error | open: logged, others continue | one broken source must not blind the rest |
| Config invalid | closed: exit 2 | wrong thresholds act on every session |
| State dir unwritable | closed: exit 75 | without the log nothing can be replayed or deduped |
| State cache corrupt | rebuilt from the log | the log is the truth |
| Torn log line | skipped and counted | one bad line must not zero a counter |
| Delivery | at most once | a duplicate retry races a live agent |

## 11. Explicit cuts from v0.1.0

1. Spawning, restarting, fencing or killing any process (systemd, supervisord, `psi-slot`).
2. Phone, SMS, chat-app and email delivery; quiet hours; re-notifying unanswered questions (FORENSICS F14). `exec.command` is the one way out.
3. Report routing chains: coordinators, successors, adoption across machines. F11 shrinks to one `to` field with `parent` and `fallback`.
4. Project-tracker write-through, result-file parsing, landing lines, settle policy, verification receipts.
5. Rich duplicate-wake holding (the source's held/backlog merge). v0.1.0 has event dedupe by `eid` and action dedupe by `id`, nothing else.
6. LLM-based failure classification; the classifier is rules plus structured kernel evidence.
7. Multi-host operation over ssh; Windows; a web UI; metrics export; log compaction (the log grows about 0.3 MB a day at one tick per 15 s; `compact` waits for a real user who needs it).
8. Native subagent rows older than 3 h (a T3-only rule) stay inside the T3 adapter.

## 12. Claims

Each claim names the test that decides it. `docs/CLAIMS.md` maps each claim ID to the tests whose names contain it.

Core purity and replay

- **C1** `deadturn.core` imports only `__future__`, `dataclasses`, `enum`, `hashlib`, `json`, `re`, `typing`, `math`; an AST walk over every core module fails on anything else (`time`, `random`, `os`, `subprocess`, `sqlite3`, `socket` included).
- **C2** `replay` of the same log and policy yields byte-identical stdout across two runs, two processes and two machines (CI Linux and macOS).
- **C3** Folding a log in one pass and folding it in N chunks with `state.json` saved and reloaded between chunks yields identical state and actions.
- **C4** A duplicate `eid` for the same session is a no-op: no state change, no action.
- **C5** `now` never goes backwards: an event with `t` below the current `now` is folded with `now` unchanged.
- **C5a** An event whose `t` or `due` is not a finite number, or is an integer beyond 2^53, or that carries a string with a lone surrogate at any depth, is invalid and never folded, so no timer of any session is stalled and no scan crashes on it; no field value of any shape crashes the fold, and a line nested deeper than 64 levels is a bad line (counted and skipped by the log reader, rejected by `ingest`). The writers (`ingest`, a `jsonl` source, the hooks, the log append) first replace a lone surrogate with U+FFFD, so a producer that cut an emoji in half loses no event and blocks no source.
- **C6** Every (lifecycle state, event kind) pair not in the section 5 lifecycle table leaves the lifecycle state unchanged, and only the handler named in the orthogonal-events table may change other fields or emit; a test enumerates all pairs against both tables. In `CLOSED`, only `proc_seen` and `proc_gone` change anything.
- **C6a** Timers fire in (`due`, `session`, `timer_kind`, `timer_key`) order before the event that advanced `now` is applied: two sessions with equal `due` fire in session order, two timers of one session with equal `due` fire in `timer_kind` then key order, and an event at `t` never sees a timer due before `t` unfired. Folding with `state.json` reloaded between two equal-`due` orphan timers emits them in the same order as one pass. A fired timer's actions carry its `due` (never earlier than the previous event), so one late tick and a tick every second give byte-identical actions.
- **C6b** Every emitted action's `id` follows the section 4 key table; two different causes never share an `id` (two `no_restart` alerts after two separate `resend` recoveries in one turn included), and one cause re-derived after a reload yields the same `id`; a `|` inside a session or run name never makes two causes share one.
- **C7** A seeded fuzz of 10,000 random event streams never produces a state outside the 10 listed states or a breaker state outside its 3, and never emits two actions with one `id`.
- **C8** The core package contains no string `statev2`, `orchestration_v2`, `t3code` or `.t3/`; a grep test fails on any.

Classifier

- **C9** `oom = true` classifies as `oom` even when the text matches a fail-closed rule.
- **C10** A Cloudflare challenge that also contains `403` classifies as `provider`, retryable.
- **C11** A fail-closed word and a retryable word in the same text classify fail-closed.
- **C12** A fail-closed or Cloudflare word at character 5,000 of the error still decides the class.
- **C13** Text matching no rule classifies as `crash`, retryable.
- **C14** `exit` 137 or `signal` 9 (or the name `SIGKILL` or `KILL`, any case) with no text classifies as `oom`; `exit` 143 or `signal` 15 (`SIGTERM`, `TERM`) as `restart`; another name is no signal.
- **C15** A fail-closed death emits one `notify` `fail_closed`, no `retry`, and leaves breaker `attempts` unchanged.

Breaker, storm guard, backoff

- **C16** With defaults, deaths 1 and 2 of one session inside 30 min each schedule a retry; death 3 opens the breaker and emits `notify` `breaker_open`.
- **C17** A turn of at least `healthy_s` between deaths clears `attempts`; a turn of `healthy_s - 1` does not. A late `turn_ended` for a run that already died is never healthy.
- **C18** Attempts older than `window_s` do not count toward `max_retries`.
- **C19** In `OPEN` past `cooldown_s`, a death gets exactly one probe retry, and the breaker becomes `HALF_OPEN` only when that probe is emitted; a second death in `HALF_OPEN` reopens with no retry.
- **C19a** A retry dropped before emission (a `turn_started` during `BACKOFF`, or a full storm guard at due) leaves `attempts` and the breaker state exactly as they were before the death.
- **C20** A healthy run in `HALF_OPEN` returns the breaker to `CLOSED` with no attempts.
- **C21** With 20 retries emitted across sessions in the last 3,600 s when a backoff comes due, the session goes to `ESCALATED` with `notify` `storm`, no `retry`, no breaker change, and no later `no_restart`.
- **C22** The storm guard counts emitted retries only: 50 fail-closed deaths in an hour leave the next retryable death retried.
- **C23** Backoff for retry n is the class's step n (last step past the list) times `1 + jitter * u` with `u` from the seeded hash; same seed, same delays; different seed, different delays.
- **C24** A `turn_started` during `BACKOFF` drops the pending retry with no action.
- **C25** A newer retryable `run_failed` during `BACKOFF` replaces the pending retry's run and keeps its `due`: one retry goes out, for the newer run, at the original time; 100 deaths inside the backoff still yield exactly one retry at that time. A newer fail-closed death drops the retry and escalates.
- **C26** A retry's attempt is spent at emission: a `retry` with no `action_result` still counts toward `max_retries`.
- **C27** `action_result` with `ok = false` for a `retry`, `continue` or `resend` that put the session in `RECOVERING` moves it to `ESCALATED` with `notify` `retry_undelivered`; a late failure for an earlier action id changes nothing.
- **C28** In `RECOVERING`, no `turn_started` or `run_queued` within `recover_s` emits `notify` `no_restart`.
- **C29** Wave vector: the anonymized six-session, one-hour OOM wave of FORENSICS 1.2 replayed under the old policy (1 retry per session, 3 per hour global) leaves 5 sessions without a retry; under the default policy, 0.

Stuck and refused

- **C30** A `run_queued` with no `turn_started` for `stuck_s`, while `W` is empty, is a death of class `stuck`, retryable, fast backoff. A message queued while a turn runs is judged stuck only `stuck_s` after that turn ends, and one queued while work is awaited only `stuck_s` after `W` empties, even when its first deadline was already armed.
- **C30c** A `turn_ended` for the queued run that never started is a withdrawal: it clears `queued`, moves `QUEUED` to `WAITING`, and leaves a running turn or a pending retry untouched; while a turn runs, a `turn_ended` for any run other than the running one (a message withdrawn behind it past the one `queued` slot, or a stale end) leaves that turn untouched; a `run_failed` for the queued run clears `queued` too, so it is one death; a `turn_ended` for another run leaves the queued message under C30.
- **C30b** When the stuck timer fires it clears `queued`: across 100 later ticks the session yields exactly one `stuck` death and at most one retry for it.
- **C30a** A `turn_ended` with no prior `turn_started` for that run moves the session out of `NEW` per the table and never counts as a healthy run.
- **C31** `turn_refused` never changes lifecycle state or breaker state.
- **C32** A refused `ref` is resent exactly once: on the first `work_ended` or transition into `ENDED`, `WAITING` or `SUSPECT` after which `W` is empty and the state is `NEW`, `ENDED`, `WAITING` or `SUSPECT`; never by the `turn_refused` event itself, never while `BACKOFF`, `RECOVERING`, `ESCALATED`, never after `session_closed`. Sequence `turn_started`, `turn_refused`, `turn_ended done` resends at the `turn_ended`. Every resend puts the session in `RECOVERING`, including one emitted on entering `SUSPECT` (a turn end with no marker, a roll); a failed delivery of it escalates with `retry_undelivered`. A ref refused again after its resend gets `notify` `refused_expired` (level `act`, the id of the TTL expiry), never a second resend.
- **C33** A refused `ref` older than `refused_ttl_s` is dropped with one `notify` `refused_expired`.

Stalls and liveness

- **C34** `SUSPECT` with `W` non-empty at the timer emits nothing; when `W` empties the timer re-arms for `idle_s`, and a stall is reported only after that. A `timer` work leaves `W` at its `due`: a scheduled wake that never came no longer holds the session alive.
- **C34a** A `wait_until` coming due with a ref in `R` and `W` empty emits one `resend` and no `continue`, spends no auto-continue budget, and puts the session in `RECOVERING` bound to that `resend`.
- **C34b** In `ESCALATED` no event or timer emits `retry`, `continue` or `resend` until a `turn_started`, or a `turn_ended` for a run other than the one that escalated, arrives (a late `turn_ended` for the escalating run changes nothing): a fail-closed death with a message queued behind it, or a `run_queued` after it, yields no `stuck` death later; a further fail-closed `run_failed` there notifies once per run, and a retryable one does nothing.
- **C35** A `probe_failed` `work` since the turn ended turns a due stall into `notify` `stall_unverified`, state `ESCALATED`, and never a `continue`.
- **C36** A stall gets one `continue`; a second stall within `auto_reset_s` of that continue gets `notify` `stall` instead.
- **C37** The fourth continue-eligible stall in one hour gets `notify` `stall`.
- **C38** With `require_marker = false` (default), a turn end matching no marker rule is `done` and never enters `SUSPECT`; a `wait_until` rule still yields `WAITING`. With `require_marker = true`, the same unmatched turn end is `none`.
- **C39** Roll vector: 105 synthetic post-roll sessions, 98 with awaited work of the production mix (86 background tasks, 10 child sessions, 2 subagents) and 7 idle, yield exactly 7 stall actions; the same vector under a naive rule (not running at `roll_s` means stalled) yields 105.
- **C40** `wait_until` with a due time emits `continue` (reason `wait_until`) at that time and not before; with awaited work in `W` at that time it emits nothing, and the stall is judged `idle_s` after `W` empties.
- **C41** A `RUNNING` turn with a `progress` event every 600 s for 3 h emits no `hung`; one silent for `silent_s` with `W` empty emits one `hung` and no `retry`.
- **C42** Awaited `command` work older than `runaway_s` emits one `notify` `runaway` per work id, never twice across later ticks.
- **C43** A `proc_seen` that persists `orphan_grace_s` past the last turn's end in `ENDED`, `WAITING`, `ESCALATED` or `CLOSED` emits one `orphan` per (`pid`, `start`); level `info` for `idle`, `act` for `busy` and `zombie`; a recycled pid with a new `start` is a new orphan. The grace runs from the latest turn end, also for a process first seen during the turn.
- **C44** Processes in `P` never count as liveness, and a stall action names them.
- **C45** After `parent_gone`, every `notify` of that session carries `to = fallback`.

Adapters and I/O

- **C46** Eight parallel `deliver()` workers, bypassing `scan.lock`, over one outbox run each action's command exactly once (an exclusive claim, created with its decision in it).
- **C46a** A second `scan` started while one holds `scan.lock` exits 0 without polling or delivering.
- **C46b** An outbox action emitted more than `[exec] max_age_s` (600) before delivery is claimed and recorded as a failed `action_result`, never run; after a policy edit the whole log is refolded under the new policy, with every timer that falls due in the hour before the edit held and fired at the edit; one due earlier fires at its due, as history, only at a later event of its own session (a tick or another session's event never decides it, so the scan cadence changes nothing), and otherwise at the edit; an action the refold makes goes to the outbox (and stdout) only when it is not there already and was decided within that hour, and a notify about an action the refold dropped as history is dropped with it, so neither a newly set `[exec]` nor a policy edit sends old decisions, and a decision the edited policy makes due now (a `hung` past a lowered `silent_s`, a `continue` past a lowered `idle_s`, however far past) is sent at the edit, with its recovery deadline counted from the edit. `scan` prints and delivers in the same pass what the action results decide (`retry_undelivered`). A `notify` `no_restart` names the recovery action it is about (`action`); when that action was recorded without running (stale or superseded), the notify is recorded failed and never sent, also under parallel workers. A `retry`, `continue` or `resend` whose session has moved on before delivery (its id no longer in that session's recovery) is recorded as failed and never run.
- **C46c** New actions reach the outbox before the fold cache is saved, and an outbox whose last line is torn is closed off before the next append; a complete outbox gets no blank line.
- **C47** A `state.json` that is truncated, invalid JSON or stale against the log (including a cache from another log of the same length, whatever bytes differ: the check hashes the whole folded prefix) is rebuilt by folding the log and yields the same state as a clean fold.
- **C48** A torn final line in `events.jsonl` is skipped and counted, and the fold of the rest is unchanged.
- **C49** An invalid config (including a bad regex under `[policy]` or `[classifier]`, or a NaN or infinite `[policy]` number) exits 2 and runs no adapter; an unwritable state directory, or an existing `events.jsonl` or `outbox.jsonl` that cannot be appended to, exits 75.
- **C50** `deadturn hook claude` and `deadturn hook codex` exit 0 and append exactly one event for each mapped payload from the captured fixtures, and exit 0 appending nothing for an unmapped or malformed payload.
- **C50a** `deadturn ingest` appends valid lines and rejects (exit 2, nothing appended) a batch containing a line missing `v`, `eid`, `t` or `kind`, a `v` other than the integer 1, or a field outside section 3's enums and types (`source`, `wkind`, `pstate`, `probe`; string ids, integer `pid`, boolean `ok`, `oom`, `vanished`). Also checked: `turn_refused` `reason` is `busy`, `exit` an integer, `signal` an integer or a name, `cmd` a string, and `timer` work carries `due`.
- **C50b** `deadturn status` prints one line per session with state, breaker state, `W` size and next timer, from a fixture log; while a scan holds `scan.lock` it reads the saved cache, even one folded under a since-edited policy, and writes nothing.
- **C50c** `deadturn replay LOG --diff P2` prints exactly the actions present under one policy and not the other; identical policies print nothing.
- **C50d** An `exec.command` that sleeps past 30 s is killed, and its action gets `action_result` `ok = false`.
- **C50e** A `detail` over 400 chars is cut to 397 plus `...`.
- **C50f** A `jsonl` source that is truncated, replaced (a new inode) or rewritten in place (its first 4 KiB, or the 4 KiB before the cursor, changed) is read again from its start; no event written after the change is lost.
- **C51** `proc` adapter: a killed agent pid yields `run_failed` with `vanished = true`, `error = "process vanished"`, no `run` and no `exit` field, which the core applies in `RUNNING` under the in-flight turn's `run` (two vanishings in turns `r1` and `r2` yield two distinct action ids) and ignores in `ENDED`; with a fixture `memory.events` whose `oom_kill` rose, `oom = true`; with a fixture journal line from `systemd-oomd` naming the agent's cgroup, `oom = true`; with neither readable, no `oom` field. An unreadable pidfile keeps the last seen pid while that process lives with the same start, so it never reports a live agent as vanished.
- **C52** `proc` adapter: a child burning CPU (`cpu_min_s` per poll) yields `progress` `cpu`; a sleeping child yields none.
- **C53** `proc` adapter: a detached process with cwd in the workdir appears as `proc_seen`; the agent runtime's own tree, its ancestors (the shell that launched it) and the watching process with its ancestors do not; a zombie child is `pstate = zombie`. A symlinked workdir matches its processes; a pass that reads no cwd emits `probe_failed` `proc`.
- **C54** `t3` adapter, against a fixture database: a failed run yields `run_failed` with the whole error text; a run failed with the background-work refusal text yields `turn_refused`, then `turn_ended` `wait` when it was seen queued or started; a first poll reports nothing for a run that finished more than 600 s before it; work events of a poll precede its run events; a re-poll with no changes yields no events.
- **C55** `t3` adapter: a fixture missing a required table yields no events, one log line and exit 0.

## 13. Red-first test plan and mutation plan

The mutant table below is the design-time plan. Mutants added from review findings (M36 onward) are listed with the claims that kill them in `tests/mutate.py` and `docs/CLAIMS.md`.

Order (build slices, each red first):

1. **Walking skeleton:** event and action schemas, `step` with `NEW`, `RUNNING`, `ENDED`, `BACKOFF`, `ESCALATED`, the classifier, `replay`. Tests C1, C2, C4, C9 to C16. Then the full table and breaker (C5 to C8, C17 to C29).
2. **Liveness slice:** `SUSPECT`, `WAITING`, `RECOVERING`, work, refused, orphans (C30 to C45).
3. **I/O slice:** state directory, scan, deliver, hook shims (C3, C46 to C50).
4. **Adapters:** `proc` on a Linux CI runner and macOS (C51 to C53), then `deadturn-t3` against a fixture database built from a schema dump with no rows from any real install (C54, C55).

Golden vectors in `tests/vectors/*.jsonl` (events in, actions expected), shared by C2, C29, C39 and the mutation run. No vector carries a real session id, text or path: the wave and roll vectors are rebuilt from FORENSICS counts with synthetic ids.

`tests/mutate.py`, after the psi-slot pattern: the unmutated suite passes first, then each mutant must fail it.

| # | Mutant | Must be killed by |
|---|---|---|
| M1 | fail-closed rules checked after retryable | C11 |
| M2 | transient-first Cloudflare rule removed | C10 |
| M3 | error text cut to 200 chars before classify | C12 |
| M4 | structured `oom` checked after text | C9 |
| M5 | unknown text classified fail-closed | C13 |
| M6 | breaker `<` turned to `<=` | C16 |
| M7 | healthy run ignored | C17 |
| M8 | window ignored (attempts never age out) | C18 |
| M9 | `HALF_OPEN` lets two probes through | C19 |
| M10 | storm guard counts deaths instead of retries | C22 |
| M11 | storm-dropped retry spends a breaker attempt | C19a, C21 |
| M12 | jitter from `random.random()` | C1, C2 |
| M13 | attempt spent on delivery instead of emission | C26 |
| M14 | `turn_started` does not cancel a pending retry | C24 |
| M15 | `turn_refused` spends a breaker attempt | C31 |
| M16 | liveness ignores `child` work | C39 |
| M17 | `W` emptying does not re-arm the stall timer | C34 |
| M18 | `probe_failed` ignored (continue on unknown liveness) | C35 |
| M19 | auto-continue streak check removed | C36 |
| M20 | `require_marker` default flipped | C38 |
| M21 | runaway notify not deduped by work id | C42 |
| M22 | processes counted as liveness | C44 |
| M23 | `now` follows a backwards `t` | C5 |
| M24 | a claim overwrites an existing claim | C46 |
| M25 | duplicate `eid` processed | C4 |
| M26 | a newer death in `BACKOFF` resets `due` to its own time | C25 |
| M27 | `resend` allowed in `ESCALATED` | C32 |
| M28 | timers of one session fired in insertion order, not key order | C6a |
| M29 | `OPEN` moves to `HALF_OPEN` at the death, not at emission | C19, C19a |
| M30 | stuck timer leaves `queued` set | C30b |
| M31 | `turn_refused` runs the resend check | C32 |
| M32 | `continue` emitted beside a `resend` on one event | C34a |
| M33 | stuck timer allowed in `ESCALATED` | C34b |
| M34 | `run_queued` accepted in `ESCALATED` | C34b |
| M35 | `turn_ended` for the queued run leaves `queued` set | C30c |

Measurements for the README, each from a committed script (`scripts/bench.py`): replay throughput (events per second) on a 100,000-event vector; one `scan` pass with 50 sessions and the `proc` adapter, p50 and p99 wall time on the Linux VPS and on Apple silicon; C29 and C39 vectors before and after. No README number without its script.

## 14. Implementation notes (v0.1.0)

Where the code fixes a detail the sections above leave open:

1. **Stuck with work pending.** A stuck timer that fires while `W` is non-empty does nothing; when `W` next empties it re-arms at `max(queued.t, left_running_at, W emptied at) + stuck_s`.
2. **Hung with work pending.** Awaited work pauses the silence clock: when `W` empties in `RUNNING`, silence is measured from that moment, not from the last progress before the work began.
3. **Process ids in the `proc` adapter.** The descendant tree is built from the parent pid of every process (one read of `/proc` or `ps` per pass), which equals the `task/*/children` walk. A `proc_seen` whose `pstate` changes carries the poll time in its `eid`, so each change is a new event. The agent pid comes from a pidfile or a `cmdline` regex; Claude Code hook payloads carry no pid.
4. **Classifier rules** are part of the policy (`[classifier]` replaces the `transient`, `fail_closed` and `retryable` lists), so a replay under another policy can also replay another rule table.
5. **Claude Code turns** carry no turn id, so the shim numbers prompts per session under the state directory; `Stop` and `StopFailure` take the current number.
6. **Delivery** runs `exec.command` in its own process group and kills the group at 30 s.
