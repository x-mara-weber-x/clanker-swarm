# clankerswarm: a recursive, fanned-out development pipeline — design

Date: 2026-12-05 · Branch: `feature/recursive-pipeline` · Status: brainstorm, approved approach

Replaces the direction of `2026-12-02-own-swarmchat-implementation-design.md` (a fixed roster of role agents talking
over a work queue) and keeps `2026-12-03-coding-benchmark-swarm-validator-design.md`'s telemetry and benchmark. Where
this record and those disagree, this one wins.

## 1. Intent

The owner runs feature work through oh-my-clanker v2 (omc), a single-agent Claude Code pipeline: `just design` →
`/brainstorm` → `/design` → `/implement` → `/audit` → push. It fails in three ways that get worse as a project grows
(apuntalo.co: 1,644 rule ids, 581 screen pages, 80 specs, PRs up to 1,450 files):

1. **The agent loses track** of where it is in a long skill, above all after a compaction.
2. **The orchestrator's context fills** with work it no longer needs.
3. **A straight pipeline cannot go back**: the audit must rebase, review, verify, then rebase again when the base has
   moved, and a single agent loses the loop.

The owner's model is **recursion**: a skill's step is a call to a fresh agent (its own context, its own herdr tab),
which may call further agents, to any depth, and returns only its findings; calls fan out in parallel where the work
splits (the brainstorm's primer becomes project-specific specialists: tests, protected documents, screens, data and
sync, a library hunter, …); every call is durable, so any level resumes after a crash or a compaction. Intelligence
lives in prompts, plumbing in code.

The research behind it (2026): parallel *writers* on one task lose to a single agent on focused coding; centralized
control with verification and one writer at a time does not, and orchestration matters most on long tasks. A call
tree has one writer at a time by construction and a parent that checks each child's result. clankerswarm's own
benchmark agreed: a parallel role swarm cost 5× a single agent for the same score.

**Our own engine, Gas City's ideas.** Gas City (gastownhall/gascity) was analysed and spiked (§4). It is about a
million lines of Go plus `bd` and Dolt; we would use a few percent of it, the parts that worked are small, and the
parts that failed (the owner's conversation, herdr, resuming a crashed conversation) are this design's core. The owner
ruled: build the engine in clankerswarm, borrowing Gas City's proven designs (MIT-licensed ideas, no code). This work
lives in this repository; omc v2 is a source to copy from and nothing here is merged back into it.

## 2. Goals, non-goals, anti-goals

Goals:

- **Calls with return values.** Any session (the lead or a worker) calls an agent by reference (§6.2) and gets its
  outcome back as JSON; calls nest to any depth and fan out in parallel; a parent waits without spending turns.
- **The lead is the owner's own Claude session**, started by `clankerswarm design <brief>`: the brainstorm stays a
  conversation exactly as today (questions one at a time, sketches, the design shown and approved), while its reading
  fans out to specialists whose findings alone reach the lead.
- **Questions from any depth reach the lead**, and through it the owner, without passing through the levels between.
- **Every agent in its own herdr tab** wherever herdr is the host (the owner's runs), watchable and typeable;
  elsewhere (containers, the benchmark) the process host, so herdr stays a choice, never a requirement.
- **Durable**: every call, wait, question and outcome is in the store; any session resumes after a crash or a
  compaction where it was.
- **Bounded**: a budget per call tree, loop caps that escalate to the lead, no blind rerun of a step that already had
  side effects, a watchdog for runaway recursion.
- **Later (P2)**: from `/design` to push, a graph of steps (formulas, §6.8) run by the engine.

Non-goals (this record's first build, P1, §9):

- The graph engine and the `/design`→push run (P2), the full set of project specialists (P3), retiring the old runner
  (P4).
- Providers other than Claude; more than one machine; a web dashboard.

Anti-goals (a failure even if it technically works):

- **A Gas City dependency**, a port of its code, or any database server: the store is SQLite.
- **`--dangerously-skip-permissions`** for any agent on the owner's machine. The benchmark's agents keep
  `bypassPermissions` inside their container, as the 2026-12-03 record ruled and the baselines were measured.
- **The cheap/fast (Haiku-class) model tier** for any agent (project rule).
- Single-agent skills changed for this: omc v2 and the projects' omc copies stay as they are; the swarm way of running
  a pipeline is clankerswarm's own and opt-in.
- Anything clankerswarm writes outside the project's `.cache/clankerswarm/` and the herdr tabs it opens. The one
  exception is the tools' own state: Claude Code's transcripts under `~/.claude/projects/` and herdr's session
  folders, which `--resume`, the hooks and the log links depend on.

## 3. Constraints

- Python ≥ 3.11 and SQLite, as clankerswarm today; herdr ≥ 0.9.5 (the tabs); Claude Code ≥ 2.1.33x; the owner's NixOS
  host.
- Every agent runs with `--permission-mode auto`; model and effort set per call, from the project's tiers
  (`omc/config.yaml`), never Haiku-class.
- Gate concurrency follows the project's `concurrency` (absent: 1) over every checkout, as omc enforces today.
- An interactive `--resume` keeps the system prompt of the life it resumes (Gas City's herdr adapter, confirmed in its
  source): a session that needs new context is started fresh, never resumed.
- Scratch files under `.cache/<task>/`; the spike stays in `.cache/spike/gascity/`, never committed.

## 4. What the Gas City spike showed

Gas City 1.5.1 in a scratch city, 2026-12-05 (`.cache/spike/gascity/FINDINGS.md`, list-price cost ≈ $0.95):

| Check | Result |
|---|---|
| Claude agent with our permission mode | ✅ `--permission-mode auto`, hooks via `--settings`, role prompt via a SessionStart hook |
| Two parallel lanes, outputs read back | ✅ each bead's JSON output readable; one lane stalled ~4 min unclaimed |
| A check loop driven by a script's exit code | ✅ round 1 failed → round 2 → passed (tmux backend) |
| A human gate | ✅ blocks until closed; nobody was told it was waiting |
| **A worker calls a child and waits** | ✅ child started, durable wait, woken on close, child's output read, own output returned |
| A question from depth reaches the lead | ⚠️ mail and nudges only queue until a prompt is submitted; `gc session submit` delivered at once |
| Resume after a kill | ⚠️ a planned restart resumed; a crash started a new conversation |
| A conversation in a Gas City-managed lead | ❌ routed work invisible to it; idle lead killed and restarted fresh; messages lost |

Also: work routing needs `bd` and Dolt; the herdr backend's dispatcher never stayed up; `gc start` installed a systemd
unit and Dolt wrote `~/.dolt`. Gas City's size: ≈ 1.0 M lines of Go (≈ 2.1 M of tests), against clankerswarm's 5,200
lines of Python.

**Borrowed from Gas City** (as ideas): every unit of work a durable record with a parent; the agent is its record, the
process is disposable; outputs as JSON on the record; durable waits that wake the waiter when records close; a check
loop's exit codes (0 passes, 75 retries without spending an attempt, 78 holds, anything else goes round again, capped);
gates that block until closed; the role prompt injected at session start; a hand-off note before compaction; crash-loop
quarantine.

## 5. Approaches

1. **Gas City as the engine, a thin layer on it, the lead outside it.** Reuses durable work, sessions and pools, but
   carries ≈ 1 M lines, `bd`, Dolt, a systemd unit and a maintenance agent, and works around exactly the parts this
   design needs (the conversation, herdr, crash resume). Was the pick before the spike; dropped after it.
2. **Gas City with everything in it, the conversation too.** Ruled out by the spike: its managed interactive session
   loses its conversation and the messages sent to it.
3. **Picked: our own engine in clankerswarm**, on what it already has (the SQLite store, herdr tabs, the subprocess
   host, Stop-hook checkpoints, telemetry, worktrees), with Gas City's designs. Estimated 3,000–5,000 more lines of
   Python. Its risk is session lifecycle (restarts, crashes, sessions dying mid-turn); kept small by the narrow scope:
   one machine, one owner, Claude only, herdr only.

## 6. Design

### 6.1 Pieces

```text
 OWNER ⇄ LEAD — the owner's own interactive Claude session in a herdr tab (clankerswarm design <brief>)
           │     clankerswarm call / await / answer
           ▼
   ENGINE — clankerswarm, one store per project (.cache/clankerswarm/swarm.sqlite in the primary checkout)
           │  calls, waits, questions, outcomes, usage; launches and resumes workers; the watchdog
           ▼
   WORKERS — a fresh Claude session per call, each in its own herdr tab, primed with the called skill;
             each may call deeper (clankerswarm call / await / return / ask)
```

- **This repo** ships the engine and CLI, the worker's skill `clankerswarm:invoke` (how to call, await, return, ask),
  and its **own pipeline skills** (brainstorm first; design, implement, audit in P2), copied from omc v2 and adapted.
- **A project** keeps its own specialists in its repo: `clankerswarm/agents/<name>/SKILL.md` (the role, the job, the
  inputs it expects, the outcome it returns) plus an optional `agent.toml` (model tier, effort). Never shipped.
- **One store per project**, shared by all its worktrees and design runs; every call carries the worktree it works in
  as the worker's working directory.

### 6.2 A call

```bash
clankerswarm call <skill> --input brief=@.cache/omc/brief.md --input focus="tests" \
                          --context file:docs/design/T13-sync.md --context outcome:<call> \
                          [--tier low|medium|max] [--budget <usd>] [--json]
→ {"call": 42, "root": 7, "depth": 2}
```

- **By reference.** The call record holds the skill, the named inputs (literal text, or `@file` read at call time and
  frozen into the record), the context references (files, earlier calls' outcomes, links into session logs), the
  caller, the root of the call tree, the depth, the worktree, the budget. The callee never sees its caller's
  conversation.
- **The callee** is a fresh Claude session the engine launches in a new herdr tab: the skill's text unchanged as its
  appended system prompt, the call's inputs and context list as its first message, a fixed session id stored on the
  call. It works, then `clankerswarm return '<json>'`: the outcome is stored and the call closes. A worker whose
  session ends without returning has failed; the engine records `{"outcome":"failed","reason":"no return"}`.
- **Waiting.** `clankerswarm await <calls…> [--any]`:
  - for a worker, it registers a durable wait and the worker ends its turn; the Stop hook holds the live session (as
    clankerswarm's checkpoint does today) and hands it the awaited outcomes as its next input the moment they arrive;
    if its process has ended meanwhile, the engine resumes it (`--resume <its session id>`) with the outcomes as the
    prompt;
  - for the lead, it blocks: a long poll returning as soon as any awaited call closes or a question for the lead
    arrives, so the lead hands off several calls and polls them all in one call.
- **Idempotent per parent**: a call identical to an open one from the same parent (skill, inputs, context) re-attaches
  to it instead of starting a second, so a restarted parent never pays for, or repeats the side effects of, children
  it already started.
- **Recursion** is a worker calling and awaiting in turn; the depth is unbounded, guarded by budgets and the watchdog
  (§6.4), never by a fixed limit.

### 6.3 Questions to the owner

- A worker at any depth runs `clankerswarm ask "<question>" [--option "<what it produces>"]… [--recommended N]`: a
  question record addressed to its root's lead, linked to the asking call; the worker then awaits it like a call.
  Questions go **straight to the lead**, never up through the levels between.
- The lead's `await` returns questions with the call outcomes. The lead puts them to the owner in the conversation, as
  today (one at a time, what each option produces, the recommended one named, a long message ending with the numbered
  list), then `clankerswarm answer <question> "<text>"`, which wakes the asker.
- From `/design` on (P2), omc's rules for doubts hold unchanged (two independent answers; agreeing: recorded and acted
  on; disagreeing: acted on, recorded `disagreed`, put to the owner after the screenshot review; the sixth open
  disagreement stops the run). Those answers are calls like any other.

### 6.4 Bounds, escalation, side effects, the watchdog

- **Budget per call tree**: USD, API-equivalent, measured by clankerswarm's telemetry (every worker's OpenTelemetry
  events, joined to its call). Default **$20 per tree** from the project's config, overridable per root call. At 80 %
  the engine asks the lead; at 100 % it stops the tree: every open call of it fails with reason `budget`, and in the same step the lead is
  asked (the model's `StopTree`, checked by TLC). Raising means calling the work again as a new tree with a higher
  `--budget`; holding the workers and raising in place is P2 (it needs a new action in the model).
- **Loops**: every loop has a cap. Exhaustion never only fails: it becomes a question to the lead, with the last
  round's evidence.
- **Side effects**: a skill that does something irreversible (a commit, a push, a recorded decision) marks it on its
  call before and after (`started`, `done`). A call resumed after a crash that finds `started` without `done` asks the
  lead before going on; it never repeats the effect blindly.
- **The watchdog** (in the engine; the Sonnet tier where it needs a model): calls that keep opening without closing, a
  back-edge taken repeatedly with the same outcome, a call idle past its expected time, a worker crash-looping
  (quarantined after N restarts in a window). Each becomes a question to the lead, never a silent kill.

### 6.5 Sessions and herdr

- Workers start through clankerswarm's existing `Host` interface (`src/clankerswarm/hosts.py`). On the owner's runs
  the host is herdr: every worker is an interactive Claude session in its own herdr tab, in a herdr workspace per
  project, labelled with its call (skill, depth, call id), its tab closed when the call closes
  (`src/clankerswarm/herdr.py` already creates tabs and starts agents in them). In containers, the live tiers and the
  benchmark the host is the process host (`ProcessHost`).
- A worker's session id is fixed at launch and stored, so a crash resumes the same conversation (`--resume`), unlike
  Gas City's restart; the Stop hook re-reads the call's state on every turn, so a resumed worker sees what changed.
- Before compaction, a hook writes the worker's hand-off note to its call (Gas City's `PreCompact` idea); at session
  start a hook injects where the call stands (inputs, awaited calls, answers), so a compacted or resumed worker never
  loses track.

### 6.6 Footprint

Everything clankerswarm writes lives in the project's `.cache/clankerswarm/` (the store, logs, settings files) and in
the herdr tabs it opens; no systemd unit, no database server. Claude Code's transcripts and herdr's session folders in
the owner's home are the tools' own state, the one exception (§2).

**The engine process.** One background process per project: the telemetry receiver, the watchdog, the launch and
resume of workers, the budget stop. `clankerswarm design` (or the first `call`) starts it when none runs; it lives
while a call tree is open; the next command that finds it gone starts it again (it resumes from the store, as the
chaos runs kill and restart it, §10.3). It is what `clankerswarm run` hosts today.

### 6.7 The lead and the brainstorm (P1)

- `clankerswarm design <brief>` does what `just design` does for the branch, the worktree and the tab (not its other
  steps: the primary checkout's clean-and-not-diverged check, the lock, the herdr sidebar and notification wiring),
  and starts the lead:
  the owner's Claude session running clankerswarm's brainstorm skill, with `clankerswarm:invoke` available. The lead is
  never a worker: the engine does not launch, restart or resume it.
- The brainstorm's **primer fans out**: the lead calls the project's specialists in parallel, each with the brief and
  its own context, and awaits them all; their outcomes (findings with file and heading, links to the session logs for
  depth) are all that enters the lead's context. A specialist that needs more calls deeper. Until more specialists
  exist, the rest of today's primer (the code, the related open work, the open questions) runs as one more parallel
  call, a general primer worker.
- The conversation, the design doc and its approval are as today. The lead never starts `/design` on its own; the owner
  types it.
- **Pilot first** (project rule for many units of one kind): one specialist, **rules and doubts** for apuntalo.co (the
  theme files' rule ids, the stories, the decision log, the doubts the brief raises), run with the owner on
  apuntalo.co's brief `tasks/time-zone-display-only.md` before any other specialist is built. During the pilot it lives
  uncommitted in an apuntalo.co worktree; once settled it is committed through apuntalo's own pipeline, and the
  specialist shape and outcome format the pilot settled are written into this record before the rest are built.
- **The pilot runs after the merge** (the plan's order): P1 ships the engine, the plugin and a *template* of the
  specialist (`plugin/specialists/rules-and-doubts/`, the shape the plan fixed), which no project runs as its own; the
  apuntalo.co specialist itself stays uncommitted in its worktree until the pilot settles it, and the live-slow
  brainstorm scenario (S1) stays `open` until then.

### 6.8 The autonomous run (P2, outline)

A graph of steps in a small formula file (Gas City's shape): steps with `needs`, parallel steps, check loops with the
exit-code contract of §4, gates the lead closes. `/design` starts `omc-run` for the branch: harden → plan → implement
(the plan's tasks in order, each with its gate as a check loop; exit 75 for a known flake) → audit (rebase → reviews in
parallel → verify, then a check "the base moved?" sending it round again, capped) → the review gate → describe → push.
omc v2's terminals become its step skills. The lead awaits the run and surfaces its questions; at the review gate the
owner reviews with the lead (or a fresh lead seeded from the run's records), which closes the gate.

## 7. What changes in clankerswarm

- **Kept and reused**: the SQLite store and its migrations, `herdr.py`, the process host, the Stop-hook checkpoint
  (now the worker's wait), the telemetry receiver and `stats` (now per call and per tree), worktree handling, the
  benchmark (`bench run|compare`, rewired to a call tree in P2).
- **Retired in P4**: the role roster (`clankerswarm.yaml` roles, `clankerswarm/roles/`), the work-item queue, topics,
  and `run`'s roster loop. Until then they stay and keep working.

## 8. The owner's rulings in this brainstorm

- Recursion over a parallel role swarm; the existing single-agent skills stay unchanged.
- Our own engine in clankerswarm, borrowing Gas City's ideas (reversing the earlier "build on Gas City" after the
  spike); this lives in clankerswarm, never merged into omc v2.
- Project-specific specialist agents, called like subskills from a skill, returning findings, run in parallel.
- Context passed by reference; nodes keep their logs; loops capped and escalating; no blind rerun of side effects;
  budgets per call tree.
- The owner talks to the lead (their own session) from the brainstorm through the review; questions reach them from
  any depth; every agent in a herdr tab.
- A TLA+ model of the call protocol, checked by TLC and bound to the code by replayed traces, in P1.
- The pilot: rules and doubts on apuntalo.co, uncommitted until settled (brief picked by the session:
  `time-zone-display-only`).
- In implementation (2026-12-06): `/implement`'s task-review fix rounds go on while each makes progress, up to
  `fix_rounds: 10` of `omc/config.yaml`; changed in oh-my-clanker-v2 too (branch `feature/fix-rounds-on-progress`), so
  this project's omc copy differs from its installed commit only until that lands. The anti-goal on the omc copies
  is about the swarm, not this.

## 9. Order of work

- **P1 (this record's first plan)**: the call store and `call`, `await`, `return`, `ask`, `answer` (§6.2–6.3); worker
  launch, waits, resume and the hooks in herdr tabs (§6.5); budgets and the watchdog's first rules (§6.4);
  `clankerswarm design` and the primer fan-out with the piloted rules-and-doubts specialist (§6.7). The test harness
  is built first and grows with them: the protocol model and its traces, the scripted agent and fake herdr, the chaos
  runs and their invariants, the testbed, the container and live tiers (§10); the live-slow brainstorm scenario lands
  with the pilot.
- **P2**: the graph engine and `omc-run` with omc's terminals; the benchmark on a call tree.
- **P3**: apuntalo.co's remaining specialists (object model and generator, E2E scenarios, screens, data and sync,
  books, test planner, deploy, library hunter, gate-red triager).
- **P4**: retire the old roster runner.

## 10. Testing

Modelled on omc v2's Docker end-to-end suite (`~/Projects/oh-my-clanker-v2/tests/e2e/`) and apuntalo.co's scenario
ratchet and chaos monkey (`test/e2e/baseline/`, `src/tools/chaos/`). The engine's risk is the session lifecycle
(§5), so most of the testing goes there, and most of it runs without a model.

### 10.1 Tiers

| Tier | What runs | Model calls | Where | Gate |
|---|---|---|---|---|
| **unit** | the engine's logic on a fake clock: call, await, return, ask, answer; idempotency per parent; budget sums; the watchdog's rules; side-effect marks; the store's migrations | none | pytest, local | `check` |
| **model** | TLC over the protocol model, exhaustive, when the model changed (§10.4) | none | Java, local | `check` |
| **t0** | the real engine, CLI and hooks with a **scripted agent** in place of `claude` and a fake `herdr` (below); the protocol scenarios, the replayed TLC traces (§10.4) and the chaos runs (§10.3) | none | pytest, local, a temp project per scenario | `check` |
| **container** | the t0 scenarios again in a fresh Docker container per scenario, from a pinned image, plus the footprint check | none | Docker | `verify` |
| **live** | short scenarios with real Claude sessions (Sonnet; never Haiku-class): a call that calls a child and gets its outcome back; three calls fanned out and awaited at once; a question from depth 2 answered by a scripted lead; a worker killed mid-turn and resumed on its own conversation (`--resume`); a budget stop | real, capped at **$3 per run** | Docker | `verify` |
| **live slow** | the brainstorm with a **scripted owner** on the testbed project (§10.4): the lead fans out the specialists, puts their questions, writes and commits the design doc, never starts `/design`; the pilot specialist's scenario | real | Docker | by hand (`just e2e-slow`) |

### 10.2 The scripted agent and the fakes

- **The scripted agent** is a small program first on `PATH` as `claude`: it records its argv, working directory,
  environment and first message (omc v2's shim, `tests/e2e/shims/claude`, records the argv, the working directory and
  one variable, and starts nothing), then follows a script the scenario gives it (call these skills with these inputs,
  await them, ask this, return this, crash here, stall here) by running the real `clankerswarm` commands. It writes a
  transcript in Claude Code's JSONL shape, so the hooks and the log links see what they would see. On `--resume` it
  continues its script from the last step it recorded.
- **The fake herdr** records every tab created, labelled, closed and every agent started, and answers with the JSON
  shapes recorded from herdr 0.9.5.
- **The scripted lead** (t0 and live) is a script of `(pattern, reply)` pairs that drives `await` and `answer`;
  **the scripted owner** (live slow) is omc v2's `Owner`: regex replies, then a persona model call (Sonnet, no tools,
  outside the project) for a question the script does not cover, and a failure on a question neither answers.

### 10.3 The chaos runs (t0)

A seeded plan (`CLANKERSWARM_CHAOS_SEED`) fires faults at the engine's seams during the protocol scenarios: a worker
killed mid-turn; killed between a side effect's `started` and `done`; the engine killed and restarted; a Stop-hook
delivery dropped; a parent restarted while its children run; a worker that stalls; a worker that ends without
returning. Every run writes a **trace** (the seed, the faults fired, the order of events); `just chaos replay <trace>`
replays one exactly, and a red trace that was fixed is kept as a regression in `tests/chaos/traces/`, replayed in
every `check`.

Every chaos run checks the **invariants**, not a script's exact path:

1. Every call ends closed, with an outcome or with `failed` and a reason; none stays open once the tree is done.
2. No identical call from the same parent starts a second child.
3. No side effect runs twice; a `started` without `done` was asked about, never redone silently.
4. Every answered question reaches its asker, once.
5. A tree never spends past its budget by more than the turn in flight when it was stopped.
6. Every crash-loop is quarantined and asked about; nothing is killed without a question to the lead.

### 10.4 The protocol model (TLA+)

The call protocol is concurrent and crash-prone: the lead, the workers, the engine and the hooks act at once and any of
them can die between two steps. Its worst bugs are orderings (a child closing between its parent's `await` and the end
of the parent's turn: a lost wake-up; a restarted parent re-issuing a call while the first child is still starting; an
answer arriving while its asker is crashed; a crash between a side effect's `started` and `done`). The chaos runs
sample orderings; a model checks all of them.

- **The model** `spec/Calls.tla` (with `MCCalls.tla` and `MCCalls.cfg`): the lead, workers, the engine and the store as
  processes; actions for call, start, await, wake, return, ask, answer, crash and resume, the side-effect marks, the
  budget. It is written **first in P1**, with the store's schema, and settles the protocol before the code commits to
  one.
- **TLC checks it exhaustively** on a small configuration (a lead, three workers, depth 2, one crash per process):
  the six invariants of §10.3 as safety properties, and liveness under weak fairness: every call eventually closes,
  no wait sleeps forever, every question is eventually answered or its tree stopped.
- **Traces bind the model to the code** (apuntalo.co's `src/tools/tla-traces/`): TLC's simulation mode, with a fixed
  seed, writes behaviours that a converter turns into t0 scenarios (`tests/traces/*.ndjson`); the scripted agent plays
  each against the real engine and every state of the trace must match the store. The model and the engine cannot
  drift apart without `check` going red.
- **Tools**: Java 21 (on the host) and `tla2tools.jar`, pinned and fetched once into `.cache/tla` (checksum-verified).
  `check` reruns TLC and the conversion only when the model, its configuration or the converter changed (by content
  hash); the committed traces replay every time.
- It proves the protocol, not the code: the replayed traces are the bridge, and the chaos runs still cover what the
  model abstracts (real processes, hooks, the file system).

### 10.5 The testbed project

A small project committed under `tests/e2e/testbed/` (omc v2 keeps its testbed as a separate repository; here one
folder is enough): a tiny app with a few theme files and rule ids, two stories, a decision log, two briefs, and two
specialists of its own (rules and doubts, as piloted; and tests). The live and live-slow scenarios run on a fresh copy
in each container. Fault branches (omc v2's idea) are folders of the testbed applied over it: a brief whose
specialist must call deeper, a brief that raises a doubt, a brief that blows the budget.

### 10.6 Verdicts, flakes and the ratchet

- **Verdicts rest on the store, files, exit codes and parsed transcripts**, never on the wording of a reply and never
  on a judge model (omc v2). A report-form miss that a transcript cannot settle is a `FormMiss`, retried once.
- **Each scenario has an id** (`P1`, `C3`, `L2`, …) and a docstring that says what it does **not** prove.
- **The ratchet** (apuntalo.co): `tests/e2e/baseline.json` holds each scenario id's last result, `passed` or `open`.
  A `passed` that goes back fails the gate; an `open` that passes is written `passed` when `verify` runs it green.
- **FLAKY** (omc v2): a live scenario is green only after passing on two consecutive runs; a fail then a pass is
  reported `FLAKY` with both transcripts kept. A t0 or container scenario never flakes: a flaky one is a bug.
- **Several attempts** only where a measured rate says the model misses an explicit rule, with the rate in the
  method's comment.

### 10.7 Containers, login and artifacts

- One image, `clankerswarm-e2e:<hash>`, from a vanilla base with the pinned versions in `tests/e2e/versions.env`
  (Python, uv, Claude Code, herdr, git); the hash covers the pins and the Dockerfile. One container per scenario,
  CPU, memory and wall-clock limits, four at once by default.
- **The login** is the owner's (live tiers only): the container gets a minimal copy of the access token, never the
  refresh token, and of the host's `~/.claude.json` only the onboarding flag and the account block; a pre-flight
  checks the token outlives the container (omc v2's `harness/auth.py` and `SPIKE-auth.md`, reused). Nothing of the
  harness writes the host's `~/.claude`.
- **The footprint check** (container tier): after a scenario, nothing was written outside the project's
  `.cache/clankerswarm/` and the scenario's work tree.
- **Artifacts** in `.cache/e2e/<run-id>/`: `summary.json` (result, seconds, tokens, cost, attempts per scenario), and
  per scenario the store's dump, the chaos trace, the transcripts (redacted of tokens and account ids), the scripted
  lead's or owner's `conversation.md`, `container.log`.

### 10.8 Later

The benchmark (`bench run`, FeatureBench) rewired to run a call tree in P2, as the long-term score against the
single-agent baseline.

## 11. Left to the builder

- The store's schema for calls, waits, questions and side-effect marks (extending today's migrations).
- How the lead's blocking `await` watches the store (polling interval or a notification).
- How `clankerswarm design` reuses `just design`'s branch and worktree code or calls it.
- The tab labels and the workspace naming.
- The watchdog's thresholds (idle time, crash-loop window), within §6.4.
