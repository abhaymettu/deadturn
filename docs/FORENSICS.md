# Forensics: what the production failure detector actually catches

Source: a private lane-event daemon (3,541 lines, 212 unit tests) that watches every agent lane on two machines (a Linux VPS and a macOS laptop) through T3 Code's SQLite projection, and its own append-only logs. Window: 2026-11-25 to 2026-12-04, 9 days. Counts below are from those logs, re-read on 2026-12-04; no thread ids, titles, error texts, paths or names are carried over.

## 1. Incident counts

Linux host (the always-on server, where nearly all lanes run):

| Log | Rows | What a row is |
|---|---|---|
| `died.jsonl` | 137 | one death, stuck queue or refused message, over 31 distinct lanes |
| `stranded.jsonl` | 51 | one background command past its limit (all 51 woke a coordinator) |
| `suppressed.jsonl` | 1,246 | 650 suppressed wakes plus 596 outcomes of the post-roll net |
| `auto.jsonl` | 129 | one automatic message into a lane (128 accepted, 1 refused) |
| `sent.jsonl` | 719 | one wake delivered to a coordinator |
| `held.jsonl` | 5 | one duplicate wake held back |
| `claims/` | 4,979 | one exactly-once delivery key (`O_CREAT|O_EXCL`) |

macOS host, same window: 4 death rows (2 restarted, 1 second death, 1 refused), 1 stranded, 102 suppressed.

### 1.1 Deaths (`died.jsonl`, `kind`)

| Kind | Rows | Meaning |
|---|---|---|
| refused | 97 | host refused a new turn because the agent still ran background work; the agent was alive |
| died | 28 | the run ended `failed` |
| stuck | 12 | the newest run sat `queued`/`starting` past 300 s with nothing else busy |

The 28 `died` rows, re-classified with the current classifier (`classify()`, first match wins, fail-closed before retryable):

| Class | Rows | Retry? |
|---|---|---|
| oom | 10 | yes, fast backoff |
| rate_limit | 9 | yes, slow backoff |
| quota | 7 | no, fail-closed |
| provider | 2 | yes, slow backoff |
| auth, config, cancelled, connection, restart, unknown crash | 0 | |

21 of 28 retryable, 7 fail-closed. Deaths per lane: one lane died 7 times; ten lanes twice; thirteen once.

### 1.2 The wave that rewrote the breaker

2026-12-03, one hour: 6 lanes died (5 `oom`, 1 `provider`) when the host's memory slice hit its cap. The policy then was "one automatic restart per lane, 3 restarts per hour across all lanes." It restarted 1 lane and left 5 dead: 4 by the global cap, 1 as a second death. The fix, live since that night:

- per-lane breaker: 2 retries inside a 30 min window, reset by a completed run of at least 120 s;
- backoff by class: fast `15, 60` s (oom, connection, restart, crash), slow `60, 300` s (rate_limit, provider), each step times `1 + U(0, 0.5)`;
- storm guard across lanes raised to 20 restarts per hour, high enough for a whole wave, low enough to stop a crash loop on a broken host.

Lesson for the spec: **a global cap sized for one lane is a wave amplifier.** The per-session breaker and the host-wide storm guard are two different mechanisms with two different thresholds.

### 1.3 Silent stall after a context roll (`suppressed.jsonl`)

| Suppression reason | Rows |
|---|---|
| context roll (the lane's turn ended because it rolled to a fresh context) | 583 |
| a repeat `done` after its landing was already sent | 54 |
| context roll after a new landing (landing sent) | 13 |

Each roll arms a net that looks again 300 s later. 596 nets resolved:

| Net outcome | Rows | |
|---|---|---|
| running again | 252 | healthy |
| a later turn end or question came first | 233 | healthy |
| settled, parked or archived | 6 | healthy |
| not idle: background task or subagent pending | 86 | **alive, not running** |
| not idle: child thread running | 10 | **alive, not running** |
| not idle: native subagent running | 2 | **alive, not running** |
| stall caught: automatic continue sent | 4 | true stall |
| stall: coordinator told | 3 | true stall |

105 lanes were not running 300 s after a roll. **98 of them (93%) held live work** the agent was waiting on. A detector that says "not running for N seconds means stalled" would have fired falsely 98 times to catch 7. This is the single most important number for the stall detector: liveness must be judged from pending work (background tasks, child sessions, subagents, scheduled wakes), never from run state alone.

### 1.4 Runaway background command (`stranded.jsonl`)

51 commands passed the 45 min limit; median age at report 45 min (the limit itself, so the scan catches them on time), max 120 min. The incident that motivated it: a `docker compose up` waiting forever on a container runtime that never started. Each command is reported once (claim key per task) and never killed: killing is a deadline's job, not the watcher's.

### 1.5 Automatic messages into lanes (`auto.jsonl`)

| Kind | Rows |
|---|---|
| resent (a message the host refused because of background work, resent once the work ended) | 94 |
| died retry ("your process stopped under you; continue from PROGRESS.md") | 21 |
| idle continue (turn ended with no landing and no `Stop:` line) | 14 |

### 1.6 Delivery

719 wakes went out: `done` 547, `asking` 60, `stranded` 51, `died` 28, `stuck` 12, `held` 11, `failed` 10. Every event goes through a claim file created with `O_CREAT|O_EXCL`, so two concurrent scans (systemd timer every 15 s, plus the per-turn hook) never deliver the same event twice; 4,979 claims in 9 days. A done wake that repeats the last one (same landing, result file, Stop line and reply after normalizing clock times and case) is held, never dropped, and rides on the next real wake.

## 2. Taxonomy: universal semantics vs T3 glue

Every detector, with the part any harness has and the part that only exists because the source reads T3 Code's database.

| # | Failure mode | Universal semantics | T3-specific glue (stays out of the OSS core) |
|---|---|---|---|
| F1 | **Run died, transient** (oom, 429, 5xx, network reset, provider overload, Cloudflare challenge, host restart) | a run ended with an error whose cause clears by itself; retry after a class-dependent backoff | reading `orchestration_v2_projection_runs.status = 'failed'` and the last `turn_items.type = 'error'` payload |
| F2 | **Run died, permanent** (auth, quota, bad model, user cancel) | retrying burns a turn and cannot help; escalate with the exact error (fail-closed) | the same rows |
| F3 | **Unknown crash** | no pattern matches: retry anyway, bounded by the breaker (fail-open). A lane left dead costs more than one more bounded turn | |
| F4 | **Stuck queue** | a session's newest run never started (queued/starting past 300 s) and nothing else is busy: the message sits behind a dead run | T3's run statuses `queued`, `preparing`, `starting` |
| F5 | **Refused, not dead** | the host rejected a new turn because the agent is still busy with background work. Alive. Hold the message and resend once the work ends; never spend a retry | T3's error text "still running background agents or commands" |
| F6 | **Silent stall, idle** | a turn ended with no completion marker, no declared wait and nothing scheduled to wake it | the `Landing:` / `Stop:` line convention, `RESULT.md` |
| F7 | **Silent stall, post-roll** | a session rolled to a fresh context and the fresh context never started | a roll cue file |
| F8 | **Liveness exemption** | a quiet session with pending background tasks, running child sessions, running subagents or a scheduled wake is alive | `pendingBackgroundTasks`, the `subagents` table, `scheduled_tasks`, `lineage.parentThreadId` |
| F9 | **Runaway background command** | a command the agent awaits has run past a limit; report once, name it | `turn_items.type = 'command_execution'` and its `startedAt` |
| F10 | **Orphaned process** | after a session's turn ended, a process is still running with its cwd inside the session's workdir and is not the agent runtime's own helper | `lsof -d cwd` plus a parent walk that stops at the `--input-format stream-json` provider process |
| F11 | **Orphaned session** | a session's coordinator (the thread it reports to) is gone, archived, settled, parked, out of quota or logged out; re-route its events to a fallback reader for good | per-session routing files and a resolver |
| F12 | **Dead child of a coordinator** | a delegated checker session that failed without writing its result; settle it after a grace period | a checker's failure file |
| F13 | **Duplicate delivery** | at most one delivery per (event, session); a repeat of the last delivered state is held and attached to the next | claim files, `held.jsonl` |
| F14 | **Unanswered question** | a session asked its operator and nobody answered: re-notify at 10 and 30 min, escalate to a phone | `AskUserQuestion`, phone polls, quiet hours |

F14 and most of F11 are delivery and routing, not failure detection. They stay out of v0.1.0 (see DESIGN section 11).

## 3. What the source gets right, and what it gets wrong

Right, and carried into the OSS core:

1. Fail-closed vs fail-open is decided per class, in one ordered table, with the fail-closed table checked first and a Cloudflare challenge checked before both (a challenge page arrives as "403" and would otherwise read as auth).
2. Classification reads the **whole** error text; a truncated text once hid a Cloudflare page past character 200.
3. Liveness is "pending work exists", not "a process is running" (section 1.3).
4. Every detector is idempotent per event key and survives two concurrent scanners.
5. A torn line in a log never zeros a counter (the storm guard once read an unparseable row as "no restarts").
6. The watcher never kills anything.

Wrong, and fixed in the spec:

1. **State is implicit.** A lane's recovery state lives in a JSON dict with optional keys (`retry_pending`, `retries`, `auto_at`, `auto_log`, `flusher_due`, `landing_sent`); half-updated states are representable. The OSS core uses an explicit state machine with a transition table.
2. **The breaker has no half-open state.** Retries simply age out of a rolling window, so after 30 min a lane gets a full budget of 2 again with no probe. The OSS breaker goes `closed -> open -> half_open` and lets exactly one trial through.
3. **Time and I/O are woven through the logic.** `time.time()`, `random.random()`, SQLite and `subprocess` are called inside decisions, so a past incident cannot be replayed. The OSS core is a pure function `step(state, event) -> (state, actions)` with the clock and the jitter seed carried in the event stream.
4. **OOM is detected only from error text.** On a cgroup v2 host the kernel and `systemd-oomd` record the kill directly (`memory.events` `oom_kill`, the journal); the OSS process adapter reads that signal, so an OOM kill whose agent printed nothing is still classified.
5. **One 3,541-line file** mixes detection with routing, phone texts, project trackers and settle policy. The OSS cut keeps detection and recovery decisions only.
