# Recursive pipeline, P1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Calls with return values between Claude sessions, nesting to any depth and fanning out, run by
clankerswarm's own engine, with the owner's session as lead and the brainstorm's primer fanned out to specialists.

**Architecture:** A TLA+ model settles the call protocol first. The SQLite store (`.cache/clankerswarm/swarm.sqlite`)
gains calls, waits, questions and side-effect marks; CLI verbs (`call`, `await`, `return`, `ask`, `answer`, `effect`)
act on it; one background engine per project launches workers through the existing `Host` (herdr tabs, or the
process host), resumes them, enforces budgets and runs the watchdog; Claude hooks hold a waiting worker and re-inject
its state. A Claude Code plugin in this repo carries the skills (`invoke`, `brainstorm`, `primer`).

**Tech Stack:** Python ≥ 3.11, SQLite, pytest, ruff, Claude Code CLI, herdr 0.9.5, TLA+ (tla2tools 1.7.4, Java 21),
Docker (container and live tiers).

**Spec:** `docs/superpowers/specs/2026-12-05-recursive-pipeline-design.md` (§9 P1, §10 testing). Where the plan and
the record disagree, the record wins.

## Global Constraints

- Every worker runs `--permission-mode auto`; never `--dangerously-skip-permissions` on the owner's machine.
- No Haiku-class model anywhere: a tier or model whose name contains `haiku` is refused (exit 4).
- Tiers map to models from the project's `omc/config.yaml` `models` (`low`, `medium`, `max`); absent: `low` = sonnet,
  `medium` = opus, `max` = opus.
- Budget per call tree: default `budget_usd: 20` in `clankerswarm.yaml`, overridable per root call; 80 % asks, 100 %
  stops the tree and asks.
- Everything clankerswarm writes stays in the project's `.cache/clankerswarm/`; Claude Code's transcripts and herdr's
  session folders are the only exception. No systemd unit, no database server.
- An interactive `--resume` keeps the old system prompt: a worker needing new context is started fresh.
- CLI exit codes stay: 0 ok, 1 other, 2 usage, 3 shut down, 4 refused; `--json` on every verb that prints a result.
- The old roster runner (`run`, roles, items, topics) keeps working untouched (retired in P4).

## Review Focus

1. **A child closes before its parent's wait is registered** (the lost wake-up): the wait is satisfied at once and the
   parent still gets the outcome. Test in Task 3.
2. **`return` twice, or after the watchdog failed the call**: the second is refused (exit 4) and the stored outcome
   does not change. Test in Task 2.
3. **Two design runs in one project**: a question goes to the lead of its own tree, never the other's. Test in Task 2.
4. **A skill that resolves nowhere** (neither the worktree's `clankerswarm/agents/` nor the plugin): `call` refuses
   (exit 4) before writing anything. Test in Task 2.
5. **The host fails to start a worker** (herdr down, tab creation fails): the call fails with the host's error as
   reason and the lead is asked; nothing stays `starting`. Test in Task 3.

---

### Task 1: The protocol model and its traces

Complexity: high

**Files:**
- Create: `spec/Calls.tla`, `spec/MCCalls.tla`, `spec/MCCalls.cfg`, `spec/tla2tools.jar.sha256`
- Create: `src/clankerswarm/tla.py` (fetch, TLC run, simulation, trace conversion)
- Create: `tests/traces/*.ndjson` (generated, committed), `spec/tlc-report.json` (generated, committed)
- Modify: `justfile` (`tla-check`), `omc/bin/check` (runs `python -m clankerswarm.tla check`, which skips TLC when the
  inputs' hash is unchanged)
- Test: `tests/test_tla.py`

**Interfaces:**
- Produces: the model's variables, which name the store's projection every later task matches:
  `calls[c] = [status ∈ {"queued","starting","running","waiting","closed"}, parent, root, key, outcome ∈ {"none","ok","failed"}, restarts]`,
  `waits[w] = [waiter, on, mode ∈ {"all","any"}, satisfied, delivered]`, `questions[q] = [asker, root, answered, delivered]`,
  `effects[c] = [state ∈ {"none","started","done"}]`, `alive[p] ∈ BOOLEAN` for each process, `spent[root]`.
- Produces: `tla.check() -> int` (exit code), `tla.traces(seed: int, count: int) -> list[Path]`,
  trace line format `{"step": n, "action": "<Action>", "args": {...}, "state": {<the projection above>}}`.

- [x] **Step 1:** Write `spec/Calls.tla`: processes `Lead`, `Worker(c)`, `Engine`; actions `Call`, `Start`,
  `Await`, `Wake`, `Return`, `Fail`, `Ask`, `Answer`, `Crash(p)`, `Resume(c)`, `EffectStart`, `EffectDone`,
  `Spend`, `StopTree`. Safety invariants, one per record §10.3 item: `AllClosedWhenDone`, `NoDuplicateChild`
  (no two open calls share `(parent, key)`), `NoEffectTwice`, `AnswerDeliveredOnce`, `BudgetHeld` (spent ≤ budget +
  one turn's cost), `NoSilentKill` (every crash-loop quarantine has a question). Liveness under `WF_vars` of Engine
  and Lead: `<>[](∀ c: closed)` for finite trees, `Wake` eventually after satisfaction, each question eventually
  answered or its tree stopped.
- [x] **Step 2:** `spec/MCCalls.tla` / `.cfg`: one lead, three workers, depth ≤ 2, one crash per process, budget 2
  units, symmetry on workers.
- [x] **Step 3: Write the failing tests** in `tests/test_tla.py`: `test_jar_checksum_refuses_mismatch` (a jar whose
  sha256 is not `spec/tla2tools.jar.sha256` is refused), `test_conversion_of_a_tlc_trace` (a fixture TLC trace text →
  ndjson lines with `step`, `action`, `state.calls`), `test_skips_when_inputs_unchanged` (content hash of model,
  cfg and converter stored in `.cache/tla/inputs.sha256`; unchanged → TLC not invoked).
- [x] **Step 4:** Implement `src/clankerswarm/tla.py`: the jar from
  `https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar` into `.cache/tla/`, checked against
  `spec/tla2tools.jar.sha256` (copy apuntalo.co's `src/packages/books/spec/tla2tools.jar.sha256`); TLC exhaustive on
  `MCCalls.cfg`; then simulation with a fixed seed, converted to `tests/traces/<n>.ndjson` and `spec/tlc-report.json`.
  Adapt the converter from apuntalo.co's `src/tools/tla-traces/tla_traces.py`, which works on 1.7.4 (no `TLCExt!Trace`).
- [x] **Step 5:** Run `uv run pytest tests/test_tla.py -q` → pass; run `just tla-check` → TLC reports no error, traces
  written; commit `spec/`, `tests/traces/`, `src/clankerswarm/tla.py`, `tests/test_tla.py`, `justfile`, `omc/bin/check`.

### Task 2: The call store and the call verbs

Complexity: high

**Files:**
- Modify: `src/clankerswarm/db.py` (tables, `SCHEMA_VERSION = "3"`, `usage.call` in `ADDED_COLUMNS`)
- Create: `src/clankerswarm/calls.py`, `src/clankerswarm/skills.py`
- Modify: `src/clankerswarm/cli.py` (verbs), `src/clankerswarm/config.py` (`budget_usd`, tiers)
- Test: `tests/test_calls.py`, `tests/test_cli_calls.py`, `tests/test_skills.py`

**Interfaces:**
- Consumes: Task 1's projection names (status values, `key`, `restarts`).
- Produces (all in `calls.py`, raising `CallError` → exit 4):
  - `@dataclass Call: id: int; root: int; parent: int | None; depth: int; skill: str; inputs: dict[str, str]; context: list[str]; worktree: str; tier: str; lead: str; status: str; outcome: dict | None; session_id: str | None; restarts: int`
  - `create_call(conn, *, skill, inputs, context, parent: int | None, lead: str, worktree: Path, tier: str, budget_usd: float | None) -> Call`
    (idempotent: an open call with the same `parent` and `key = sha256(skill, sorted inputs, context)` is returned)
  - `return_call(conn, call_id: int, outcome: dict) -> None`, `fail_call(conn, call_id: int, reason: str) -> None`
  - `ask(conn, call_id: int, text: str, options: list[str], recommended: int | None) -> int`, `answer(conn, question_id: int, text: str) -> None`
  - `register_wait(conn, *, waiter: int | None, lead: str | None, on: list[int], mode: str) -> int`, `ready(conn, wait_id: int) -> dict | None`
    (`{"closed": [{"call", "outcome"}], "questions": [{"id", "text", "options", "recommended", "call"}]}`)
  - `mark_effect(conn, call_id: int, what: str, state: str) -> None`, `tree_cost(conn, root: int) -> float`
- Produces: `skills.resolve(worktree: Path, name: str) -> Path` (`<worktree>/clankerswarm/agents/<name>/SKILL.md`, then
  `<plugin>/skills/<name>/SKILL.md`; else `CallError`); `config.model_for(root: Path, tier: str) -> str`.
- Produces CLI: `call <skill> [--input k=v|k=@file]… [--context ref]… [--tier T] [--budget USD] [--json]`;
  `await <call>… [--any] [--timeout S] [--json]`; `return '<json>'`; `ask "<q>" [--option O]… [--recommended N]`;
  `answer <question> "<text>"`; `effect start|done <what>`. A worker is identified by env `CLANKERSWARM_CALL`; the lead
  by `CLAUDE_CODE_SESSION_ID` (or `--lead`).

- [x] **Step 1: Write the failing tests** in `tests/test_calls.py`: `test_identical_call_reattaches` (same parent,
  skill, inputs, context while open → same id), `test_closed_call_does_not_reattach`, `test_return_twice_refused`
  and `test_return_after_fail_refused` (Review Focus 2), `test_input_file_frozen` (`k=@file` stores the text at call
  time; editing the file after changes nothing), `test_question_routes_to_its_trees_lead` (two leads, Review Focus 3),
  `test_wait_any_and_all`, `test_wait_on_already_closed_is_ready_at_once`, `test_tree_cost_sums_usage_of_every_call_in_tree`,
  `test_depth_is_parent_depth_plus_one`, `test_schema_2_database_migrates_in_place`.
- [x] **Step 2:** `tests/test_skills.py`: worktree agent wins over plugin skill; unknown name refused and no call row
  written (Review Focus 4); `tests/test_cli_calls.py`: each verb's `--json` shape and exit codes; `await` for the lead
  returns as soon as one awaited call closes (`--any`) or a question arrives; a worker's `await` registers the wait
  and prints the end-your-turn line; `--tier` with a Haiku model refused.
- [x] **Step 3:** Run `uv run pytest tests/test_calls.py tests/test_skills.py tests/test_cli_calls.py -q` → FAIL.
- [x] **Step 4:** Implement the tables in `db.py`: `calls` (columns as `Call`, plus `key`, `budget_usd`, `handoff`,
  `host_tab`, `reason`, `created_at`, `started_at`, `closed_at`; partial unique index on `(parent, key) WHERE status
  != 'closed'`), `waits`, `questions`, `effects(call, what, state, at, PRIMARY KEY(call, what))`; then `calls.py`,
  `skills.py`, the config additions and the CLI verbs. The lead's `await` polls the store once a second.
- [x] **Step 5:** Run the three test files → PASS; `uv run pytest tests/test_db.py -q` → PASS; commit.

### Task 3: The engine, worker launch and resume, the hooks, and the scripted agent

Complexity: high

**Files:**
- Create: `src/clankerswarm/engine.py`, `src/clankerswarm/callhooks.py`
- Modify: `src/clankerswarm/providers/claude.py` (call hook settings: `Stop`, `SessionStart`, `PreCompact`, the
  `AskUserQuestion` denial), `src/clankerswarm/telemetry.py` (`call` attribution), `src/clankerswarm/cli.py`
  (`engine run|status|stop`, `hook call-stop|call-start|call-compact`)
- Create: `tests/agent/claude` (shim), `tests/agent/scripted_claude.py`, `tests/agent/README.md`
- Test: `tests/test_engine.py`, `tests/test_callhooks.py`, `tests/test_scripted_agent.py`

**Interfaces:**
- Consumes: Task 2's `calls.*`, `skills.resolve`, `config.model_for`; `hosts.choose_host`, `Host`, `herdr.Herdr`,
  `tests/fakes.FakeHerdr`.
- Produces: `Engine(root: Path, host: Host, provider: ClaudeProvider, clock: Callable[[], float] = time.monotonic)`
  with `tick() -> None` and `run(interval: float = 1.0) -> None`; `engine.ensure_running(root: Path) -> int` (an
  `fcntl.flock` on `.cache/clankerswarm/engine.lock`; spawns `clankerswarm engine run` detached when free; called by
  `call` and `design`); `callhooks.stop(payload, env, root, *, now, sleep, give_up_after) -> str`,
  `callhooks.session_start(payload, env, root) -> str`, `callhooks.pre_compact(payload, env, root) -> str`.
- Produces: the scripted agent's script format (JSON, env `SCRIPTED_AGENT_SCRIPT`): `{"<skill>": [{"call": skill,
  "inputs": {...}}, {"await": "all"|"any"}, {"ask": text, "options": [...]}, {"effect": "start"|"done", "what": w},
  {"return": {...}}, {"crash": true}, {"stall": seconds}, {"end": true}]}`.

- [x] **Step 1:** Build the scripted agent first: `tests/agent/claude` (first on `PATH`) records argv, cwd, env and
  first message; follows the script for its skill (read from `--append-system-prompt-file`'s path) by running the real
  `clankerswarm` verbs; writes a JSONL transcript in Claude Code's shape under `$CLAUDE_CONFIG_DIR/projects/…`; after
  an `await` it ends its turn by running the `Stop` hook command from `--settings` with Claude's payload and takes the
  block reason as its next input; on `--resume` it continues from the last step its transcript records.
  `tests/test_scripted_agent.py`: script → expected verb calls, resume continues mid-script.
- [x] **Step 2: Write the failing tests** in `tests/test_engine.py` (FakeHerdr and the process host, scripted agent):
  `test_queued_call_launches_one_worker_in_a_tab` (argv has `--session-id <stored>`, `--append-system-prompt-file
  <skill>`, `--permission-mode auto`, `--model <tier's model>`; env `CLANKERSWARM_CALL`, OTEL attrs with the call),
  `test_child_closed_before_wait_registered_still_wakes_parent` (Review Focus 1), `test_ended_waiter_resumed_with_outcomes`
  (`--resume <same id>`), `test_ended_without_return_fails_call`, `test_closed_call_closes_its_tab`,
  `test_host_error_fails_call_and_asks_lead` (Review Focus 5), `test_engine_restart_resumes_from_store`,
  `test_second_engine_refused_by_lock`.
- [x] **Step 3:** `tests/test_callhooks.py`: Stop holds a waiting worker and delivers `ready()` as the block reason;
  Stop blocks once with "return first" for an open call that has not returned, then allows; SessionStart injects the
  call's inputs, awaited calls, answers and hand-off note; PreCompact stores the hand-off note (the last assistant
  text and the call state) in `calls.handoff`; non-call sessions are untouched.
- [x] **Step 4:** Run the three test files → FAIL; implement `engine.py`, `callhooks.py`, the provider and telemetry
  changes (`usage.call` from resource attribute `clankerswarm.call`; the engine hosts `telemetry.Receiver`); run →
  PASS; commit.

### Task 4: Bounds, side effects and the watchdog

Complexity: medium

**Files:**
- Create: `src/clankerswarm/bounds.py`
- Modify: `src/clankerswarm/engine.py` (call `bounds.check(conn, now)` every tick), `src/clankerswarm/config.py`
  (`watchdog:` thresholds)
- Test: `tests/test_bounds.py`

**Interfaces:**
- Consumes: Task 2's `tree_cost`, `ask`, `fail_call`, `mark_effect`; Task 3's `Engine`.
- Produces: `bounds.check(conn, *, now: str, host: Host, config: Config) -> list[int]` (the question ids it created);
  config keys `watchdog.max_open_per_tree` (default 12), `watchdog.idle_minutes` (20), `watchdog.crash_loop`
  (`restarts: 3`, `window_minutes: 10`).

- [x] **Step 1: Write the failing tests:** `test_budget_80_percent_asks_once`, `test_budget_100_percent_stops_tree_and_asks`
  (tabs closed, open calls failed `budget`, one question), `test_root_budget_overrides_default`,
  `test_effect_started_not_done_on_resume_asks_and_holds_resume` (no relaunch until answered),
  `test_open_calls_over_limit_asks`, `test_idle_call_asks` (no usage events for `idle_minutes`),
  `test_crash_loop_quarantined_and_asked`, `test_watchdog_never_kills_without_a_question`.
- [x] **Step 2:** Run `uv run pytest tests/test_bounds.py -q` → FAIL; implement; run → PASS; commit.

### Task 5: The chaos runs, the invariants and the trace replay

Complexity: high

**Files:**
- Create: `src/clankerswarm/chaos.py` (fault points, active only with `CLANKERSWARM_CHAOS`), `tests/chaos/run.py`,
  `tests/chaos/invariants.py`, `tests/chaos/traces/` (regressions), `tests/test_chaos.py`, `tests/test_trace_replay.py`
- Modify: `src/clankerswarm/engine.py`, `callhooks.py`, `calls.py` (`chaos.point("<name>")` at the seams),
  `justfile` (`chaos run|replay`)

**Interfaces:**
- Consumes: Task 1's traces and projection; Task 3's scripted agent and Engine; Task 4's bounds.
- Produces: `chaos.point(name: str) -> None` (raises or kills per the active plan); fault names
  `worker.mid_turn`, `worker.between_effect_marks`, `engine.tick`, `hook.stop.deliver`, `parent.while_children_run`,
  `worker.stall`, `worker.no_return`; `invariants.check(conn) -> list[str]` (the six of record §10.3, one message per
  break); trace file `{"seed": n, "faults": [...], "events": [...]}`.

- [x] **Step 1: Write the failing tests:** `tests/test_chaos.py::test_each_fault_kind_keeps_invariants` (one seeded
  run per fault kind over a scenario of a lead, a parent calling three children, one asking, one marking an effect);
  `test_replay_is_exact` (replaying a trace reproduces its event list); `test_regression_traces_green` (every file in
  `tests/chaos/traces/`); `tests/test_trace_replay.py::test_every_tlc_trace_matches_the_store` (each
  `tests/traces/*.ndjson`: actions mapped to scripted-agent steps and fault points; after each step the store's
  projection equals the trace's `state`).
- [x] **Step 2:** Run both test files → FAIL; implement the fault points, `run.py` (seed from
  `CLANKERSWARM_CHAOS_SEED`, trace into `.cache/chaos/traces/`), `invariants.py`, the replayer; run → PASS.
- [x] **Step 3:** Run `just chaos run --seeds 50` once; every red trace becomes a fix plus a regression file in
  `tests/chaos/traces/`; commit.

### Task 6: The plugin skills, `clankerswarm design` and the testbed

Complexity: medium

**Files:**
- Create: `plugin/.claude-plugin/plugin.json` (name `clankerswarm`), `plugin/skills/invoke/SKILL.md`,
  `plugin/skills/brainstorm/SKILL.md`, `plugin/skills/primer/SKILL.md`, `plugin/specialists/rules-and-doubts/SKILL.md`
  (+ `agent.toml`)
- Create: `src/clankerswarm/design.py`; Modify: `src/clankerswarm/cli.py` (`design <brief>`)
- Create: `tests/e2e/testbed/` (a tiny app, three theme files with rule ids, two stories, a decision log, briefs
  `tasks/add-tags.md` and `tasks/rename-field.md`, specialists `clankerswarm/agents/rules-and-doubts/` and
  `clankerswarm/agents/tests/`, fault folders `faults/deep-call/`, `faults/doubt/`, `faults/budget/`)
- Test: `tests/test_design.py`, `tests/test_plugin.py`

**Interfaces:**
- Consumes: Task 2's verbs; Task 3's `ensure_running`; `gitops` (worktrees); `hosts.choose_host`.
- Produces: `design.start(root: Path, brief: str) -> int`: the slug (kebab-case, three to six words, from `claude -p`,
  asked once more, then refused, as omc v2's `omc/tools/design.py`), branch `feature/<slug>` from `origin/<base>`, its
  worktree, `.cache/omc/brief.md`, the engine ensured, then the lead in a herdr tab (or the foreground):
  `claude -n <slug> --plugin-dir <repo>/plugin --permission-mode auto '/clankerswarm:brainstorm .cache/omc/brief.md'`.
- Produces: the specialist contract every `clankerswarm/agents/<name>/` follows: `SKILL.md` (role, job, inputs it
  expects, the outcome JSON `{"findings": [{"claim", "cite", "why"}], "doubts": [...], "scope_questions": [...],
  "logs": [...]}`) and `agent.toml` (`tier`, `effort`, `phase = "primer"`).

- [x] **Step 1:** Write `plugin/skills/invoke/SKILL.md` (when and how to `call`, `await`, `return` exactly once, `ask`,
  `effect`; a worker never uses `AskUserQuestion`), `plugin/skills/primer/SKILL.md` (omc v2's
  `omc/terminals/primer/SKILL.md` adapted: returns its report as `return` JSON), `plugin/skills/brainstorm/SKILL.md`
  (omc v2's `omc/pipeline/brainstorm/SKILL.md` adapted: its `primer` step calls every worktree agent with
  `phase = "primer"` plus `primer`, in parallel, `await`s them all and shows their findings; its questions from any
  depth come through `await`; never starts `/design`), and the rules-and-doubts specialist template.
- [x] **Step 2: Write the failing tests:** `tests/test_plugin.py` (the manifest loads; every skill has a name and
  description; the brainstorm skill names `clankerswarm call`, `await` and the primer phase); `tests/test_design.py`
  (with the `claude` shim: slug asked, worktree and branch created from `origin/main`, brief written, engine ensured,
  the lead's argv exactly as above; an invalid slug twice refused).
- [x] **Step 3:** Run → FAIL; implement `design.py`, the CLI verb and the testbed; run → PASS; commit.

### Task 7: The container and live tiers, the ratchet

Complexity: high

**Files:**
- Create: `tests/e2e/Dockerfile`, `tests/e2e/versions.env`, `tests/e2e/run.py`, `tests/e2e/harness/` (`auth.py`,
  `container.py`, `owner.py`, `transcript.py`, `report.py`, adapted from omc v2's `tests/e2e/harness/`),
  `tests/e2e/scenarios/test_container.py`, `test_live.py`, `test_live_slow.py`, `tests/e2e/baseline.json`
- Modify: `justfile` (`e2e-image`, `e2e`, `e2e-slow`), `omc/bin/verify` (the container and live tiers), `pyproject.toml`
  (pytest marker `e2e_live`)
- Test: `tests/e2e/test_harness.py`

**Interfaces:**
- Consumes: everything above; the testbed of Task 6.
- Produces: scenario ids `C1…` (container), `L1…` (live), `S1…` (live slow); `summary.json` per run in
  `.cache/e2e/<run-id>/`; `baseline.json` `{"<id>": "passed" | "open"}`.

- [x] **Step 1: Write the failing tests** in `tests/e2e/test_harness.py`: the image tag hashes `versions.env` and the
  Dockerfile; the auth copy holds the access token, `hasCompletedOnboarding` and `oauthAccount` only, never the refresh
  token; the redaction of tokens and account ids; the ratchet (`passed` → fail red; `open` → pass written `passed`);
  the FLAKY rule (live green only after two consecutive passes; a fail then a pass reported `FLAKY`, both transcripts
  kept); the footprint check (a file written outside `.cache/clankerswarm/` and the work tree fails the scenario).
- [x] **Step 2:** Run → FAIL; implement the harness, adapting omc v2's `harness/auth.py` (and its `SPIKE-auth.md`
  pre-flight), `owner.py` (`Owner`: regex script, then a Sonnet persona with no tools outside the project), and its
  report and transcript parsing; run → PASS.
- [x] **Step 3:** Write the scenarios, each with a docstring saying what it does not prove: `C1`–`C4` the t0 protocol
  scenarios and one chaos seed per fault kind in a fresh container with the footprint check; `L1` a call that calls a
  child and gets its outcome; `L2` three calls fanned out and awaited at once; `L3` a question from depth 2 answered by
  a scripted lead; `L4` a worker killed mid-turn resumed on its own conversation; `L5` a budget stop (live total capped
  at $3 per run); `S1` the brainstorm on the testbed with a scripted owner: the primer fans out, findings shown,
  questions put, the design doc committed, `/design` never started.
- [x] **Step 4:** Wire `omc/bin/verify` to run the container and live tiers after the pytest suite; `just e2e-slow`
  runs `S1`; build the image and run `just e2e C1 C2 C3 C4 L1 L2 L3 L4 L5`, record the results in `baseline.json`;
  commit.

## Choices the plan made (the record left them)

- The skills ship as a Claude Code plugin in `plugin/` (the owner's `/clankerswarm:invoke`), loaded with
  `--plugin-dir`; a project's specialists live in its `clankerswarm/agents/<name>/`.
- `clankerswarm design` reimplements `just design`'s branch, worktree and slug steps (omc v2's `design.py` as the
  model) rather than calling omc, since this pipeline must run in projects without omc.
- The lead's `await` polls the store once a second; the engine ticks once a second.
- The rules-and-doubts specialist ships as a template in `plugin/specialists/`; the apuntalo.co pilot with the owner
  (record §6.7) copies it into an apuntalo.co worktree uncommitted after this branch is merged.
- The watchdog's "back-edge taken repeatedly" rule waits for P2's graph; P1 has no back-edges.
