# Prior art

Scan date 2026-12-04. Every row was read from the cited page; anything taken only from a search title, or from memory, is marked **unverified**. Readmes only, no code read: a gap claim from READMEs is a lead, not proof.

## 1. The question each tool answers

The tool we want watches agent sessions it did **not** start and answers five questions: did the run die, and can a retry fix it; has this session retried too often; is a quiet session stalled or waiting on real work; is a command it awaits hung; did it leave anything behind. Then it emits one deduplicated action.

| Tool | Death cause classified | Per-session breaker | Host-wide storm cap | Stall vs long work | Agent turn semantics | Must spawn the agent |
|---|---|---|---|---|---|---|
| supervisord [1] | exit code expected or not | `startretries` before RUNNING only | no | no | no | yes |
| systemd [2][3] | coarse exit status; `OOMPolicy` gives an `oom-kill` result | `StartLimitIntervalSec` / `StartLimitBurst` | no | `WatchdogSec` + `sd_notify`, agent must ping | no | yes |
| Kubernetes [4] | no | CrashLoopBackOff (10 s doubling to 300 s, **unverified** in fetched text) | no | liveness probe, generic | no | yes |
| Temporal [5][6] | Non-Retryable Errors by type, written by you | Maximum Attempts per activity | no | Heartbeat Timeout, activity must heartbeat | no | yes, as an activity |
| LangGraph [7] | `retry_on` predicate, in-process | `RetryPolicy` per node | no | no | graph nodes only | yes, in-process |
| tenacity [8], pybreaker [9] | exception predicate | pybreaker: closed, open, half-open | no | no | no | in-process call wrapper |
| Claude Code hooks [10] | `StopFailure` fires on an API-error turn end | no | no | `Notification` `idle_prompt` | yes | no, but a SIGKILL runs no hook |
| Codex CLI [11] | `PostModelRequest` outcome `failed` | no | no | no | `agent-turn-complete` notify | no |
| claude-squad, ccmanager, vibe-kanban, Crystal [12] | no | no | no | ccmanager shows Busy / Waiting / Idle | partial | yes, in tmux |
| AgentOps, Langfuse [13] | records errors | no | no | no (alerts on metric thresholds) | traces | no, SDK in-process |
| claude-code-api-watchdog [14] | transient API errors from the pane | 10 attempts per episode | no | no | screen scrape | no, reads tmux |
| nonya [15] | ERROR / RATE_LIMIT / STALLED from transcripts | **unverified** | **unverified** | `--idle`, `--grace`, `--hang-cap` | transcript + done marker | no, but resumes into tmux |
| codexmon [16] | slow / stalled, exit 124 | no retry | no | tool, idle and wall timeouts | partial | yes, wrapper |
| agent-deck WATCHDOG [17] | session in error status | 3 per 300 s per session | 1 per 60 s global | pane hash, child `waiting` over 10 min | partial | yes, its own tmux sessions |

## 2. What is already solved, and we must not reinvent

1. **Restarting a process you own.** systemd, supervisord and Kubernetes do this well, with start-rate limits. If the agent runs as a unit, `Restart=on-failure` plus `StartLimitBurst` is the right answer for the process; our tool never spawns or restarts a process.
2. **Retrying a call inside your own program.** tenacity and pybreaker. In-process, so they cannot see a sibling's death, an OOM kill, or orphans.
3. **Durable workflow retries.** Temporal's Non-Retryable Errors plus Heartbeat Timeout is the closest conceptual match to our F1 to F3 plus stall detection. It requires the work to run as a Temporal activity that heartbeats. A coding agent is a long interactive LLM session on someone else's runtime; it does not heartbeat and cannot be made into an activity without rewriting the harness.
4. **Per-session breaker plus global storm cap.** agent-deck's watchdog has exactly this shape (3 per 300 s per session, 1 per 60 s global). We cite it and do not claim the pattern. Its global cap is sized like the one our production wave broke (FORENSICS 1.2): one per minute across all sessions leaves a six-session OOM wave dead for six minutes, then restarts it into the same pressure.

## 3. The whitespace

Read across the table, three properties never appear together:

1. **Observe, never own.** Every tool that classifies and retries also spawns the agent (supervisord, systemd, k8s, Temporal, codexmon, agent-deck, claude-squad) or lives inside it (LangGraph, tenacity). Every tool that only observes (hooks, AgentOps, Langfuse) records and does not decide. A harness that already exists (T3 Code, Claude Code's own CLI, Codex, a CI runner) needs a decider it can bolt on from outside.
2. **Liveness from pending work, measured.** Screen-hash and idle-timeout stall rules (agent-deck, nonya, codexmon, the api-watchdog) cannot tell "quiet because waiting on a 40 min build" from "quiet because dead." In production that distinction mattered 98 times out of 105 (FORENSICS 1.3). None of the tools above publishes a false-positive rate for its stall rule.
3. **Deterministic replay of the decision.** None of the tools exposes its decision logic as a pure function you can feed a recorded incident log and get byte-identical actions back. That is what lets a user tune thresholds against their own history before turning anything on, and what lets a test pin every incident class as a golden vector.

Not whitespace, and the spec does not claim it: transient vs permanent classification (Temporal, LangGraph, the api-watchdog), breakers (pybreaker, agent-deck), transcript-based stall states (nonya).

## 4. Why a small Unix primitive, not an orchestrator

- **The failure lives between the harness and the OS.** An OOM kill, a stuck queue, a refused turn and an orphaned `docker compose` are visible in a cgroup file, a process table and a runtime's own event log. A primitive reading those three is a few hundred lines; an orchestrator wants to own the whole run.
- **Zero daemon by default.** `<tool> scan` is one idempotent pass that a systemd timer, launchd, cron or a hook can call. State is one directory of small files with `O_EXCL` claims and atomic renames, the same discipline as `psi-slot`'s `flock` slots. A long-running `watch` mode is a loop around `scan`, not a second code path.
- **Actions, not side effects.** The core emits `retry`, `escalate`, `notify`, `hold`, `resend`. The adapter that knows the harness carries them out. The core never sends a message, never kills a process, never reads a database.
- **Harness-agnostic by contract.** One JSONL event schema in, one JSONL action schema out. Any runner that can print a line when a turn ends, a run fails, or a background task starts can be watched.

## Sources

1. supervisord, Configuration File, `[program:x]` section. https://supervisord.org/configuration.html
2. systemd.service(5), `Restart=`, `WatchdogSec=`, `OOMPolicy=`. https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html
3. systemd.unit(5), `StartLimitIntervalSec=`, `StartLimitBurst=`; systemd-oomd.service(8). https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html, https://www.freedesktop.org/software/systemd/man/latest/systemd-oomd.service.html
4. Kubernetes, Configure Liveness, Readiness and Startup Probes; Pod Lifecycle. https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/
5. Temporal, Retry Policies. https://docs.temporal.io/encyclopedia/retry-policies
6. Temporal, Detecting Activity Failures (Heartbeat Timeout). https://docs.temporal.io/encyclopedia/detecting-activity-failures
7. LangGraph, Graph API nodes (`RetryPolicy`); Durable execution. https://docs.langchain.com/oss/python/langgraph/durable-execution
8. tenacity. https://github.com/jd/tenacity
9. pybreaker. https://github.com/danielfm/pybreaker
10. Claude Code, Hooks reference (`Stop`, `StopFailure`, `SubagentStop`, `Notification`, `SessionEnd`). https://code.claude.com/docs/en/hooks
11. Codex CLI, advanced config (`notify`, `agent-turn-complete`) and hooks. https://learn.chatgpt.com/docs/config-file/config-advanced, https://learn.chatgpt.com/docs/hooks
12. claude-squad https://github.com/smtg-ai/claude-squad; ccmanager https://github.com/kbwo/ccmanager; vibe-kanban https://github.com/BloopAI/vibe-kanban; Crystal https://github.com/stravu/crystal
13. AgentOps https://docs.agentops.ai/; Langfuse https://langfuse.com/docs
14. claude-code-api-watchdog. https://github.com/palios-taey/claude-code-api-watchdog
15. nonya. https://github.com/ezbuilder/nonya
16. codexmon. https://github.com/tigercosmos/codexmon
17. agent-deck, WATCHDOG.md. https://github.com/asheshgoplani/agent-deck/blob/main/documentation/WATCHDOG.md

Seen only as search titles, not opened (**unverified**): `claude-watchdog` on PyPI, amux, `bfly123/codex_stuck`, `oguztecimer/claude-auto-continue`. The README makes no "no tool does X" claim from them.
