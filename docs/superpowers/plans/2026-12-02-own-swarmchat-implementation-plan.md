# clankerswarm Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build `clankerswarm`, a Python prototype that runs a swarm of Claude Code agents in herdr, coordinated through
topics, an atomic work-item queue and per-agent git sub-worktrees, all state in one SQLite file.

**Architecture:** Every command opens `<root>/.cache/clankerswarm/swarm.sqlite` directly (WAL, `BEGIN IMMEDIATE`
writes); `clankerswarm run` is the only long-lived process (liveness flock, herdr reconcile, orchestrator). Pure logic
(checkpoint, claim, reconcile planning, hook decisions) is separated from the side-effect adapters (git, herdr,
provider CLI) so it is unit-tested with fakes.

**Tech Stack:** Python ≥ 3.11, stdlib + PyYAML, `uv`, pytest, ruff; herdr 0.9.5 CLI; Claude Code CLI.

**Spec:** `docs/superpowers/specs/2026-12-02-own-swarmchat-implementation-design.md` (the record; where the plan and
the record disagree, the record wins).

## Global Constraints

- The command and the package are `clankerswarm`; never "CS" in code, output or docs.
- Runtime: standard library plus PyYAML only. Dev: pytest, ruff.
- No Haiku-class model anywhere; titles use `title_model` (default `sonnet`).
- Workspace root = parent of `git rev-parse --path-format=absolute --git-common-dir`.
- State: `<root>/.cache/clankerswarm/swarm.sqlite`; lock `<root>/.cache/clankerswarm/run.lock`; hooks file
  `<root>/.cache/clankerswarm/claude-settings.json`; logs `<root>/.cache/clankerswarm/log/<agent>.log`.
- Task worktree `<root>/.cache/clankerswarm/tasks/<slug>-<id>`, branch `swarm/<slug>-<id>`, topic `<slug>-<id>`;
  sub-worktree `<task wt>/.cache/clankerswarm/worktrees/<agent>-item-<id>`, branch `swarm/<slug>-<id>--<agent>-item-<id>`.
- Agent IDs `{role}-{n}`, never reused; `orchestrator` reserved; guests `guest-<sha256(...)[:12]>`.
- Topic names `[a-z0-9][a-z0-9._-]*`, written `#name`, stored without `#`; builtins `topics`, `global`.
- Env: `CLANKERSWARM_AGENT=1`, `CLANKERSWARM_ROLE`, `CLANKERSWARM_AGENT_ID`, `CLANKERSWARM_ORCHESTRATOR_CMD` (test seam).
- Exit codes: 0 ok, 1 other, 2 usage, 3 swarm shut down, 4 refused.
- Shut-down text: `The swarm is shut down. End your turn.`; retired text: `You are retired. End your turn.`
- Stop hook `timeout: 3600`, gives up with `Nothing new. End your turn to keep waiting.` after 3300 s.
- Nothing of the swarm runs in the root's working tree; a bare `send` from the root is refused.

## Review Focus

1. Two agents of one role checkpointing at the same instant: exactly one claims the item (Task 3,
   `test_concurrent_claim_one_winner`, two processes).
2. `item done` after another worker already fast-forwarded the task branch: refused with "task branch moved", nothing
   removed (Task 3, `test_item_done_refuses_when_task_branch_moved`).
3. A message sent while the swarm is shut down: exit 3, nothing stored (Task 2, `test_send_refused_when_shut_down`).
4. Editing `clankerswarm.yaml` to lower a count while the highest agent is busy: idle agents retire first, highest
   number down; a busy one is only marked retiring when too few are idle (record §11, §19; Task 5,
   `test_plan_retire_busy_highest_marks_retiring`, `test_plan_marks_busy_retiring_when_not_enough_idle`).
5. A hook run from the owner's own session (no `CLANKERSWARM_AGENT`): prints nothing, exit 0 (Task 4,
   `test_hooks_noop_without_agent_env`).

---

### Task 1: Package, workspace paths, config, DB schema, identity, provider layer

Complexity: medium

**Files:**
- Create: `pyproject.toml` (package `clankerswarm`, `src/` layout, console script `clankerswarm = clankerswarm.cli:main`,
  dependency `pyyaml`, dev group `pytest`, `ruff`; pytest marker `e2e`)
- Create: `src/clankerswarm/__init__.py`, `paths.py`, `config.py`, `db.py`, `identity.py`, `cli.py`,
  `providers/__init__.py`, `providers/base.py`, `providers/claude.py`
- Create: `tests/conftest.py` (fixture `repo(tmp_path)`: a git repo with one commit on `main`, returns its path)
- Create: `tests/test_paths.py`, `tests/test_config.py`, `tests/test_db.py`, `tests/test_identity.py`
- Modify: `omc/bin/check` → `uv run ruff check src tests && uv run pytest -m "not e2e" -q`; `omc/bin/build` →
  `uv build`; `omc/bin/verify` → `uv run ruff check src tests && uv run pytest -q`
- Modify: `omc/config.yaml` `paths.product: [src/**, pyproject.toml]`

**Interfaces (Produces):**
- `paths.workspace_root(cwd: Path) -> Path`; `paths.checkout_root(cwd: Path) -> Path | None` (git toplevel);
  `paths.state_dir(root: Path) -> Path` (creates `.cache/clankerswarm/`); `paths.ensure_checkout_cache(cwd: Path) -> None`.
- `config.Role(name, count, provider="claude", model=None, permission_mode=None)`;
  `config.Config(base="main", title_model="sonnet", roles: dict[str, Role])`; `config.load_config(root) -> Config`
  (raises `ConfigError` on `orchestrator` role, count < 0, provider ≠ `claude` → "provider <p> not supported yet");
  `config.config_hash(root) -> str` (sha256 of bytes, `""` when absent); `config.bump_count(root, role) -> int` (edits
  the role's `count:` value in the text, appends `  <role>: { count: 1 }` under `roles:` when absent; returns new count).
- `db.connect(root) -> sqlite3.Connection` (WAL, `busy_timeout` 10000, `row_factory` Row, schema of record §15 created
  idempotently, `meta.schema_version = 1`, builtin topics `topics` and `global`); `db.write_tx(conn)` context manager
  (`BEGIN IMMEDIATE` … commit/rollback).
- `providers.base.Detected(provider: str, session_id: str | None, version: str | None)`; protocol `Provider` with
  `name`, `herdr_kind`, `detect(env) -> Detected | None`, `launch_args(*, role_file, settings_file, session_id, resume:
  bool, model, permission_mode, first_prompt) -> list[str]`, `hook_settings(command: str) -> dict`,
  `one_shot(model, prompt, timeout: float) -> str`; `providers.get_provider(name) -> Provider`;
  `providers.detect_any(env) -> Detected` (falls back to `Detected("unknown", None, None)`; recognizes Codex best-effort
  by any `CODEX_*` env var, never launching it).
- `identity.Source` dataclass (member, provider, provider_session, provider_version, worktree, branch, cwd, herdr_pane,
  created_at ISO UTC); `identity.source_for(env, cwd, member_id) -> Source`;
  `identity.resolve_member(conn, env, cwd, root) -> Member` (`Member(id, kind, role)`; agents/orchestrator from
  `CLANKERSWARM_AGENT_ID`, else guest keyed `sha256(worktree root + provider + session id or parent pid)[:12]`,
  registered and subscribed to `topics`, `global` on first use).
- `cli.main(argv=None) -> int` with subcommand `whoami` (prints member and source; `--json`).

- [x] **Step 1: Write the failing tests**

`test_workspace_root_from_worktree` (a `git worktree add` checkout resolves to the primary checkout path);
`test_state_dir_created`; `test_load_config_roles` (yaml from record §7 → three roles, `code-reviewer.permission_mode
== "default"`); `test_config_rejects_orchestrator_role`, `test_config_rejects_codex` (message contains
`not supported yet`); `test_bump_count_keeps_comments` (a `# keep me` comment survives, `coder` 3 → 4, a new role
appended with count 1); `test_connect_creates_schema_and_builtins` (topics `topics`, `global` exist; WAL mode);
`test_detect_claude` (env `CLAUDECODE=1`, `AI_AGENT=claude-code_2-1-332_agent`, `CLAUDE_CODE_SESSION_ID=s1` →
`Detected("claude", "s1", "claude-code_2-1-332_agent")`); `test_guest_identity_stable` (same env+cwd twice → same
`guest-` id, subscribed to `topics` and `global`); `test_agent_identity_from_env`
(`CLANKERSWARM_AGENT_ID=coder-2` → `Member("coder-2", "agent", "coder")` when the member row exists).
`test_claude_launch_args` (resume=False → contains `--session-id <id>`, `--append-system-prompt-file`, `--settings`,
first prompt last; resume=True → `--resume <id>` instead).

- [x] **Step 2: Run them and see them fail** — `uv run pytest -q` → FAIL (module not found).
- [x] **Step 3: Implement the modules and `pyproject.toml`; `uv sync`; gates' scripts as listed.**
- [x] **Step 4: Run** `uv run pytest -q && uv run ruff check src tests` → all pass.
- [x] **Step 5: Commit** the files listed above by name, `feat: clankerswarm package, config, schema, identity`.

### Task 2: Topics, subscriptions, the checkpoint, send and receive, liveness

Complexity: medium

**Files:**
- Create: `src/clankerswarm/liveness.py`, `src/clankerswarm/messaging.py`, `src/clankerswarm/render.py`
- Modify: `src/clankerswarm/cli.py` (subcommands `send`, `receive`, `topic create|list`, `subscribe`, `unsubscribe`)
- Test: `tests/test_messaging.py`, `tests/test_liveness.py`, `tests/test_cli_messaging.py`

**Interfaces:**
- Consumes: Task 1 `db`, `identity`, `paths`.
- Produces: `liveness.is_live(root) -> bool` (tries `LOCK_EX|LOCK_NB` on `run.lock`; failure = live);
  `liveness.hold_run_lock(root) -> IO` (raises `AlreadyRunning`);
  `messaging.Delivery(kind: "message"|"work_item"|"notice", text: str, message_id: int | None, topic: str | None)`;
  `messaging.create_topic(conn, name, summary, kind, created_by) -> None` (posts
  `New topic #<name> created with summary: <summary>` to `topics`; no-op if it exists);
  `messaging.ensure_worktree_topic(conn, member, cwd, root) -> str | None` (task worktree or sub-worktree → task topic;
  other checkout → its folder name, summary `worktree <folder>`; root → None);
  `messaging.subscribe(conn, member_id, topic, from_start=False)`, `unsubscribe(...)` (refuses `topics`);
  `messaging.post(conn, source: Source, text, *, topic=None, to=None, reply_to=None) -> int`;
  `messaging.checkpoint(conn, member, root, *, claim=None) -> list[Delivery]` (`claim` is a callable Task 3 plugs in:
  `claim(conn, member) -> Delivery | None`, called first for agents; then unseen subscribed and direct messages, not
  own, oldest first, marked seen in the same write transaction);
  `messaging.receive(conn, member, root, *, timeout=None, poll=1.0, claim=None, now=time.monotonic, sleep=time.sleep)
  -> list[Delivery]` (blocks while `not is_live(root)` or nothing to deliver; `[]` on timeout);
  `render.text(deliveries) -> str` (`[#topic] coder-2 (12:04:31) #msg 812: text`), `render.json(...)`.
- CLI rule: state-changing commands from an agent while `not is_live(root)` → stderr
  `The swarm is shut down. End your turn.`, exit 3 (guests and the orchestrator are not refused).

- [x] **Step 1: Write the failing tests** — `test_create_topic_announces` (a `topics` message with the exact announcement
  text); `test_bare_send_targets_worktree_topic` (from a sibling worktree `repo.feat`, topic `repo.feat` created and
  used); `test_bare_send_from_root_refused` (exit 4); `test_send_returns_unseen_not_own` (A posts, B sends → B's
  output holds A's message, not B's own); `test_checkpoint_marks_seen` (second checkpoint empty);
  `test_subscribe_from_start_sees_history`; `test_unsubscribe_topics_refused`; `test_direct_message_only_to_target`;
  `test_receive_blocks_until_message` (fake `now`/`sleep`, a post injected after two polls → delivered);
  `test_receive_blocks_while_shut_down` (lock not held → keeps polling until a fake `is_live` turns true);
  `test_send_refused_when_shut_down` (agent env, no lock held → exit 3, no row in `messages`);
  `test_is_live_when_lock_held` (lock held by a child process → `True`; released → `False`); `--json` round-trip.
- [x] **Step 2: Run** `uv run pytest tests/test_messaging.py tests/test_liveness.py tests/test_cli_messaging.py -q` → FAIL.
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the same** → PASS; `uv run ruff check src tests` clean.
- [x] **Step 5: Commit** by name, `feat: topics, checkpoint, send and receive`.

### Task 3: Tasks, work items, the atomic claim, sub-worktrees, titles

Complexity: high

**Files:**
- Create: `src/clankerswarm/gitops.py`, `src/clankerswarm/work.py`, `src/clankerswarm/titles.py`
- Modify: `src/clankerswarm/cli.py` (`task add|list|remove`, `item add|done|release|list`; `send`/`receive` pass
  `work.claim_next` as `claim`)
- Test: `tests/test_work.py`, `tests/test_gitops.py`, `tests/test_titles.py`

**Interfaces:**
- Consumes: Task 1 `config.load_config`, `providers.get_provider`; Task 2 `messaging.create_topic`, `subscribe`,
  `post`, `Delivery`.
- Produces: `titles.make_title(text, *, model, one_shot) -> str` (prompt exactly record §12; 30 s timeout; on any
  failure or empty answer the first five words); `titles.slugify(title) -> str` (`[a-z0-9-]`, ≤ 40 chars);
  `gitops.add_worktree(repo: Path, path: Path, branch: str, start: str)`, `gitops.is_clean(path) -> bool`,
  `gitops.is_ancestor(repo, a, b) -> bool`, `gitops.ff_merge(worktree, branch)`, `gitops.remove_worktree(repo, path,
  branch)`; `work.add_task(conn, root, description, *, slug=None, creator, titler) -> Task`;
  `work.add_item(conn, task_id, role, text, creator) -> int` (announced in the task topic);
  `work.claim_next(conn, member, *, root, titler) -> Delivery | None` (agents without an open item; oldest queued item
  of their role in one `BEGIN IMMEDIATE`; then sub-worktree, `subscribe(..., from_start=True)` to the task topic,
  member `title` set; Delivery text = record §10's two lines verbatim with values filled);
  `work.item_done(conn, root, member, item_id, summary)`, `work.item_release(conn, root, member, item_id, why)`,
  `work.remove_task(conn, root, task_id)` — refusals raise `Refused(message)` (CLI exit 4):
  `task branch moved: merge it again`, `sub-worktree has uncommitted changes`, `task worktree has uncommitted changes`,
  `item <id> is not yours`, `task <id> has claimed items`.

- [x] **Step 1: Write the failing tests** — `test_add_task_creates_worktree_branch_topic` (path under
  `.cache/clankerswarm/tasks/`, branch `swarm/<slug>-<id>`, `#topics` announcement, cut from local `main`);
  `test_claim_delivers_item_and_subworktree` (path under the task worktree's `.cache/clankerswarm/worktrees/`,
  branch with `--`, title stored); `test_claim_only_own_role`; `test_no_second_claim_while_open`;
  `test_concurrent_claim_one_winner` (two `multiprocessing` processes, two agents, one item → exactly one Delivery);
  `test_item_done_fast_forwards_and_cleans` (a commit in the sub-worktree → task branch at that commit, sub-worktree
  and branch gone, summary in task topic, member title `idle`); `test_item_done_refuses_when_task_branch_moved`
  (another commit landed on the task branch first → `Refused("task branch moved: merge it again")`, nothing removed);
  `test_item_done_refuses_dirty_subworktree`; `test_item_release_requeues`; `test_remove_task_refused_while_claimed`;
  `test_send_from_subworktree_targets_task_topic`; `test_make_title_falls_back` (one_shot raises → first five words);
  `test_make_title_uses_answer` (fake one_shot returns `Refresh Token Endpoint\n` → stripped).
- [x] **Step 2: Run** `uv run pytest tests/test_work.py tests/test_gitops.py tests/test_titles.py -q` → FAIL.
- [x] **Step 3: Implement** (git through `subprocess.run([... ], check=True)`; the fast-forward inside `db.write_tx` so
  two `item done` serialise).
- [x] **Step 4: Run the same** → PASS; ruff clean.
- [x] **Step 5: Commit** by name, `feat: tasks, work items, atomic claim, sub-worktrees`.

### Task 4: The Claude hooks

Complexity: medium

**Files:**
- Create: `src/clankerswarm/hooks.py`
- Modify: `src/clankerswarm/providers/claude.py` (`hook_settings`), `src/clankerswarm/cli.py` (`hook stop`, `hook ask`)
- Test: `tests/test_hooks.py`, `tests/fixtures/transcript_question.jsonl`, `tests/fixtures/transcript_plain.jsonl`

**Interfaces:**
- Consumes: Task 2 `messaging.receive`, `render.text`; Task 3 `work.claim_next`.
- Produces: `hooks.last_assistant_text(transcript_path: str) -> str` (last `assistant` entry's text blocks joined;
  `""` when unreadable); `hooks.stop_hook(payload: dict, env, root, *, now=time.monotonic, sleep=time.sleep,
  give_up_after=3300.0) -> str` (the JSON to print, or `""`); `hooks.ask_hook(payload, env) -> str`;
  `ClaudeProvider.hook_settings(command) -> dict` = `{"hooks": {"Stop": [{"hooks": [{"type": "command", "command":
  "<command> hook stop", "timeout": 3600}]}], "PreToolUse": [{"matcher": "AskUserQuestion", "hooks": [{"type":
  "command", "command": "<command> hook ask"}]}]}}`.
- Each hook run appends one line (time, decision, delivered message ids) to `<root>/.cache/clankerswarm/log/<agent>.log`.
- Decisions (record §13, texts verbatim): retired → `""`; question and `stop_hook_active` false → block with the
  "There is no user. …" reason; else `receive` with timeout `give_up_after` → block with `render.text`, or the
  "Nothing new. …" reason on timeout. `ask_hook` → `{"hookSpecificOutput": {"hookEventName": "PreToolUse",
  "permissionDecision": "deny", "permissionDecisionReason": "<record §13 text>"}}`.

- [x] **Step 1: Write the failing tests** — `test_hooks_noop_without_agent_env` (both hooks → `""`);
  `test_stop_blocks_on_question` (fixture ending `Should I use Postgres?`); `test_stop_question_not_repeated_when_active`
  (`stop_hook_active: true` → falls through to receive); `test_stop_delivers_message` (a message posted → `decision
  == "block"`, reason contains it); `test_stop_gives_up_with_nothing_new` (fake clock past 3300 s);
  `test_stop_allows_retired`; `test_ask_hook_denies`; `test_hook_settings_shape` (exact dict above).
- [x] **Step 2: Run** `uv run pytest tests/test_hooks.py -q` → FAIL.
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the same** → PASS; ruff clean.
- [x] **Step 5: Commit** by name, `feat: Claude stop and ask hooks`.

### Task 5: herdr adapter, reconcile planning, add-agent

Complexity: high

**Files:**
- Create: `src/clankerswarm/herdr.py`, `src/clankerswarm/reconcile.py`
- Modify: `src/clankerswarm/cli.py` (`add-agent --role`)
- Test: `tests/test_reconcile.py`, `tests/test_herdr.py`, `tests/fakes.py` (`FakeHerdr`)

**Interfaces:**
- Consumes: Task 1 `config`, `db`; Task 2 `liveness`.
- Produces: class `herdr.Herdr(bin="herdr")` with `workspaces() -> dict[str, str]` (id → label),
  `tabs(workspace) -> list[dict]`, `agents() -> list[dict]` (pane_id, name, agent_status, agent_session value),
  `create_workspace(cwd, label, env: dict) -> (workspace_id, tab_id, pane_id)`,
  `create_tab(workspace, cwd, label, env) -> (tab_id, pane_id)`, `rename_tab(tab, label)`, `close_tab(tab)`,
  `close_workspace(ws)`, `agent_start(name, kind, pane, args: list[str], timeout_ms=90000)`,
  `notify(title, body)` (`herdr notification show <title> --body <text>`); each parses the CLI's JSON `result`;
  errors raise `HerdrError`.
  `reconcile.Action` variants (dataclasses): `CreateRoleWorkspace(role)`, `Hire(role, agent_id)`,
  `Relaunch(agent_id)`, `MarkRetiring(agent_id)`, `Retire(agent_id)`, `CloseTab(agent_id)`,
  `CloseRoleWorkspace(role)`, `Rename(agent_id, label)`, `NotifyBlocked(agent_id)`;
  `reconcile.plan(config, agents: list[AgentRow], herdr_view: HerdrView) -> list[Action]` (pure);
  `reconcile.next_agent_id(conn, role) -> str` (from `roles.next_n`, increments).
  `AgentRow(id, role, state, has_open_item, title, herdr_tab, herdr_pane, session_id, blocked_notified)`;
  `HerdrView(workspaces: set[str], tabs: set[str], agents_by_pane: dict[str, status])`.
- `add-agent` refuses with exit 4 when `CLANKERSWARM_AGENT=1` (`agents never hire`); otherwise
  `config.bump_count` and prints the new count.

- [x] **Step 1: Write the failing tests** — `test_plan_fresh_creates_workspace_and_hires` (coder: 2 → one
  `CreateRoleWorkspace`, `Hire coder-1`, `Hire coder-2`); `test_plan_noop_when_converged`;
  `test_plan_relaunch_when_tab_gone`; `test_plan_retire_idle_highest_first` (count 3 → 2, all idle → retire
  `coder-3`); `test_plan_retire_busy_highest_marks_retiring` (coder-3 busy → `MarkRetiring coder-3`, `coder-2` not
  retired); `test_plan_role_removed_retires_all_then_closes_workspace`; `test_plan_rename_on_title_change`
  (label `coder-2 · Refresh Token Endpoint`, `idle` when none); `test_plan_notify_blocked_once`;
  `test_next_agent_id_never_reused` (after retiring coder-3, next hire is coder-4); `test_herdr_parses_workspace_create`
  (fake `subprocess.run` returning the spike's recorded JSON); `test_add_agent_refused_in_agent`.
- [x] **Step 2: Run** `uv run pytest tests/test_reconcile.py tests/test_herdr.py -q` → FAIL.
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the same** → PASS; ruff clean.
- [x] **Step 5: Commit** by name, `feat: herdr adapter, reconcile planning, add-agent`.

### Task 6: `clankerswarm run`

Complexity: high

**Files:**
- Create: `src/clankerswarm/runner.py`
- Modify: `src/clankerswarm/cli.py` (`run`)
- Test: `tests/test_runner.py`

**Interfaces:**
- Consumes: Tasks 1–5 (`hold_run_lock`, `load_config`, `config_hash`, `reconcile.plan`, `Herdr`/`FakeHerdr`,
  provider `launch_args`/`hook_settings`).
  As built by Task 5: `reconcile.plan(..., role_workspaces=<role → stored roles.herdr_workspace>)` and
  `HerdrView.tab_labels` (tab id → label, from `Herdr.tabs()`) must both be passed, or every pass re-creates
  workspaces and renames every tab; `AgentRow.blocked_notified` has no column, so the runner tracks it (in memory, or
  a `members.blocked_notified` column added idempotently in `db.connect`); `herdr tab create` returns
  `result.tab.tab_id` and `result.root_pane.pane_id` (checked against herdr 0.9.5).
- Produces: `runner.apply(actions, *, conn, root, herdr, provider_for, settings_file)`;
  `runner.run(root, env, *, herdr, poll=3.0, orchestrator_cmd=None) -> int` — refuses (exit 4) inside an agent, when
  `TERM_PROGRAM != "herdr"`, or when `AlreadyRunning`; writes `claude-settings.json` from
  `provider.hook_settings(<absolute path of the running clankerswarm command>)`; reconciles; starts the orchestrator
  (`orchestrator_cmd` or `CLANKERSWARM_ORCHESTRATOR_CMD` split with `shlex`, else Claude with
  `clankerswarm/roles/orchestrator.md`, env `CLANKERSWARM_AGENT_ID=orchestrator` without `CLANKERSWARM_AGENT`, session
  id stored in the `orchestrator` member and resumed next time); renames the current tab `orchestrator · <repo>`; loops
  every `poll` s while the orchestrator lives (config hash change → re-plan; title changes; dead Claude → relaunch;
  `blocked` → `notify` + direct message to `orchestrator`; retired with tab → close); on orchestrator exit, SIGINT or
  SIGTERM releases the lock and returns 0. First prompts and labels exactly as record §11.

- [x] **Step 1: Write the failing tests** (FakeHerdr, orchestrator replaced by `sh -c 'sleep 0.5'`):
  `test_run_refuses_inside_agent`; `test_run_refuses_outside_herdr`; `test_run_refuses_second_instance`;
  `test_run_starts_role_workspaces_and_agents` (FakeHerdr records `create_workspace` label `coder · <repo>`, tabs
  with all three env vars, `agent_start` args contain `--session-id`, `--settings <state>/claude-settings.json`);
  `test_run_resumes_existing` (second run: no new workspace, a vanished tab → `agent_start` with `--resume <stored id>`
  and the resume prompt); `test_run_live_resize` (config rewritten during the loop → a `Hire coder-2`);
  `test_run_releases_lock_on_exit` (`is_live` false afterwards); `test_settings_file_written`.
- [x] **Step 2: Run** `uv run pytest tests/test_runner.py -q` → FAIL.
- [x] **Step 3: Implement.**
- [x] **Step 4: Run the same** → PASS; ruff clean.
- [x] **Step 5: Commit** by name, `feat: clankerswarm run`.

### Task 7: Starter roles, this repo's swarm config, the end-to-end test

Complexity: medium

**Files:**
- Create: `clankerswarm.yaml` (base `main`, title_model `sonnet`, roles `architect: 1`, `coder: 2`,
  `code-reviewer: 1`)
- Create: `clankerswarm/roles/orchestrator.md`, `architect.md`, `coder.md`, `code-reviewer.md` (each ≤ 40 lines: the
  role's job; "there is no user; your channel is `clankerswarm send`; every send is a checkpoint"; for workers "work
  only in your sub-worktree; commit, merge the task branch in, then `clankerswarm item done`"; the architect splits
  tasks into `item add`s; the orchestrator's says it acts on the swarm only when the owner asks it to)
- Create: `README.md` (install `uv tool install -e .`, the commands of record §16, one paragraph each on run, tasks
  and items)
- Create: `tests/test_e2e.py` (marker `e2e`)

**Interfaces:**
- Consumes: everything; `CLANKERSWARM_ORCHESTRATOR_CMD`.

- [x] **Step 1: Write the e2e test** `test_e2e_swarm_roundtrip`: skip with `pytest.skip("needs a herdr pane")` when
  `TERM_PROGRAM != "herdr"`; in a temp git repo with a `clankerswarm.yaml` of one role `coder: 1` (model `sonnet`) and
  a minimal role file; the orchestrator command is a Python script that `task add`s, `item add`s "create hello.txt
  containing hi and commit it", waits (≤ 300 s) until `item list` shows it done, asserts `hello.txt` on the task
  branch, and exits; then asserts after `run` returns: `is_live` false, the agent's tab still exists; a second `run`
  with an orchestrator that exits at once reuses the workspace (no new one). Finally closes the workspace it created.
- [x] **Step 2: Write the role files, `clankerswarm.yaml` and `README.md`.**
- [x] **Step 3: Run** `uv run pytest -m e2e -q` in a herdr pane → PASS (or skipped outside herdr); `uv run pytest -q
  -m "not e2e"` → PASS.
- [x] **Step 4: Commit** by name, `feat: starter roles, swarm config, end-to-end test`.
