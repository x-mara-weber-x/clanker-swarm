# Token metrics, a herdr-free host, and FeatureBench as the swarm's validator — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or
> superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** clankerswarm records every agent's tokens, cost and timing (OpenTelemetry into SQLite), runs without herdr
(a `process` host), and `clankerswarm bench` runs and scores the swarm on FeatureBench's seaborn tasks in a container.

**Architecture:** `clankerswarm run` hosts an OTLP/HTTP-JSON receiver writing a `usage` table; agents are launched
through a `Host` (herdr as today, or plain `claude -p` subprocesses). The bench driver on the host uses FeatureBench
as a library (dataset, `/testbed` preparation, patch extraction, evaluation) and runs the swarm inside one layer image
over the seaborn image, where a bench orchestrator module drives the task and enforces the caps.

**Tech Stack:** Python ≥ 3.11 (bench extra ≥ 3.12), SQLite, stdlib `http.server`, `subprocess`, pytest, ruff;
featurebench + datasets (optional extra); Docker.

**Spec:** `docs/superpowers/specs/2026-12-03-coding-benchmark-swarm-validator-design.md` (the record; where the two
disagree, the record wins).

## Global Constraints

- Only `api_request` and `tool_result` events are stored; never `user.email`, `user.account_*`, `user.id`,
  `organization.id`.
- Agent env: `CLAUDE_CODE_ENABLE_TELEMETRY=1`, `OTEL_LOGS_EXPORTER=otlp`, `OTEL_METRICS_EXPORTER=none`,
  `OTEL_EXPORTER_OTLP_PROTOCOL=http/json`, `OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:<port>`,
  `OTEL_LOGS_EXPORT_INTERVAL=1000`, `OTEL_RESOURCE_ATTRIBUTES=clankerswarm.member=<id>,clankerswarm.role=<role>`.
- Task status values exactly `open | in_progress | done`.
- Host choice: `TERM_PROGRAM=herdr` → herdr, else process; `--host herdr|process` overrides; `--host herdr` outside
  herdr or without `herdr` on PATH is refused.
- Image: only `libercoders/featurebench-specs_seaborn-instance_52738fbb`; dataset `LiberCoders/FeatureBench`,
  revision `v1.1`, split `fast`; eval with `--split fast --data-version v1.1`, a fresh output dir per run.
- Default slice: `mwaskom__seaborn.7001ebe7.test_algorithms.1f0181c2.lv1`,
  `mwaskom__seaborn.7001ebe7.test_regression.ce8c62e2.lv1`, `mwaskom__seaborn.7001ebe7.test_statistics.0f2ae277.lv1`.
- Caps: `--max-cost 15` (USD), `--max-minutes 45` per task; `--jobs 1`.
- Container user `swarm` uid 1001; root stays the image's default user; credentials copied (tar stream), never
  mounted.
- No test in `check` pulls an image, starts a container or spends tokens; e2e tests carry the `e2e` marker.
- ruff line length 100, target py311.

## Review Focus

1. OTLP/JSON encodes 64-bit ints as strings (`{"intValue": "310"}`) and doubles as `doubleValue`; a missing or
   oddly typed attribute must store null, never fail the whole batch → test in Task 2.
2. An existing database from before this branch (no `usage`, no new columns) must open and work → test in Task 1.
3. A cap reached mid-turn: the swarm stops, yet the work already on the task branch is still extracted and scored,
   marked `capped` → test in Task 6.
4. `bench run` with no `~/.claude/.credentials.json`, no Docker, a task id not of the seaborn image, or Python 3.11:
   refused with one clear line before any container exists → test in Task 7.
5. The receiver gets a batch whose `clankerswarm.member` is unknown to the DB, or events after `run` stopped the
   member: stored with the member as reported, task/item null → test in Task 2.

---

### Task 1: Task status, item timing and the schema migration

Complexity: medium

**Files:**
- Modify: `src/clankerswarm/db.py` (schema, `connect` migration)
- Modify: `src/clankerswarm/work.py` (`add_item`, `claim_next`, new `task_done`)
- Modify: `src/clankerswarm/cli.py` (`task done <id>`)
- Modify: `clankerswarm/roles/architect.md`
- Test: `tests/test_db.py`, `tests/test_work.py`, `tests/test_cli_messaging.py`

**Interfaces:**
- Produces: `db.migrate(conn) -> None` (called by `connect`); table `usage` with the columns of record §5;
  `tasks.status/started_at/done_at`; `items.created_at`;
  `work.task_done(conn, root: Path, member: Member, task_id: int) -> None` (raises `Refused` naming open items);
  `work.Task` gains `status: str`.

- [x] **Step 1: Write the failing tests**
  - `test_connect_migrates_old_db`: create a DB with today's `SCHEMA` only (copy the old CREATE statements into the
    test), `connect` it, assert `PRAGMA table_info(tasks)` has `status`, `started_at`, `done_at`, `items` has
    `created_at`, table `usage` exists with indexes on `task`, `member`, `ts`; existing task row has `status='open'`.
  - `test_add_item_sets_created_at`, `test_first_claim_starts_task` (status `in_progress`, `started_at` set; a second
    claim leaves `started_at` unchanged).
  - `test_task_done_refused_while_items_open` (message contains each open item id), `test_task_done_sets_done`
    (`done_at` set), `test_task_done_idempotent`.
  - CLI: `clankerswarm task done <id> --json` prints `{"task": <id>, "status": "done"}`; refused → exit `EXIT_REFUSED`.
- [x] **Step 2: Run** `uv run pytest tests/test_db.py tests/test_work.py tests/test_cli_messaging.py -q` — FAIL.
- [x] **Step 3: Implement.** `migrate` adds missing columns via `ALTER TABLE … ADD COLUMN` after reading
  `PRAGMA table_info`, inside `connect`'s transaction; `status TEXT NOT NULL DEFAULT 'open' CHECK (status IN
  ('open','in_progress','done'))`; bump `SCHEMA_VERSION` to `2` (update the `meta` row). The claim sets
  `tasks.status='in_progress', started_at=claimed_at WHERE id=? AND status='open'` in the same transaction.
  Architect role file gains one paragraph: once the reviewer approved the last item and no work is left,
  `clankerswarm task done <task id>`.
- [x] **Step 4: Run** the same tests — PASS; `uv run ruff check src tests` clean.
- [x] **Step 5: Commit** `feat: task status, item created_at and the usage table`.

### Task 2: Telemetry receiver, attribution and `clankerswarm stats`

Complexity: medium

**Files:**
- Create: `src/clankerswarm/telemetry.py`, `src/clankerswarm/stats.py`
- Create: `tests/fixtures/otlp_logs.json` (one `resourceLogs` batch: resource attrs `clankerswarm.member=coder-1`,
  `clankerswarm.role=coder`, `user.email`, `user.account_uuid`, `organization.id`; records `api_request` ×2,
  `tool_result` ×1, `user_prompt` ×1; ints as `intValue` strings, `cost_usd` as `doubleValue`)
- Modify: `src/clankerswarm/cli.py` (`stats [--task N] [--json]`)
- Test: `tests/test_telemetry.py`, `tests/test_stats.py`

**Interfaces:**
- Consumes: Task 1's `usage` table.
- Produces:
  - `telemetry.UsageEvent` (dataclass: the `usage` columns except `id`, `task`, `item`).
  - `telemetry.parse_logs(body: dict) -> list[UsageEvent]`.
  - `telemetry.attribute(conn, member: str, ts: str) -> tuple[int | None, int | None]` (task, item), per record §5.
  - `telemetry.store(conn, events: list[UsageEvent]) -> int`.
  - `telemetry.Receiver(root: Path)` with `.start() -> int` (the port; binds `127.0.0.1:0`), `.close()`.
  - `telemetry.otel_env(port: int, member: str, role: str) -> dict[str, str]`.
  - `stats.collect(conn, task: int | None = None) -> dict` with keys `since`, `totals`, `by_task`, `by_item`,
    `by_role`, `by_member`; each total holds `input_tokens`, `output_tokens`, `cache_read_tokens`,
    `cache_creation_tokens`, `cost_usd`, `request_ms`, `tool_ms`, `wall_seconds`.
  - `stats.render(data: dict) -> str`.

- [x] **Step 1: Write the failing tests**
  - `test_parse_logs_keeps_two_kinds`: 3 events; the `user_prompt` dropped; `input_tokens == 2` as int;
    `cost_usd` float; no attribute named `email`/`account`/`organization` anywhere in the dataclass values.
  - `test_parse_logs_bad_attribute_is_null`: an `api_request` with `input_tokens: {"stringValue": "x"}` stores null,
    the other events intact.
  - `test_attribute_open_claim`, `test_attribute_most_recent_claim_after_done` (item None, task set),
    `test_attribute_released_claim_falls_back`, `test_attribute_unknown_member_is_null`.
  - `test_receiver_roundtrip`: start, POST the fixture to `/v1/logs`, POST `{}` to `/v1/metrics` (200, nothing
    stored), the `usage` table holds 3 rows; `close()` frees the port.
  - `test_otel_env_values`: exact keys and values of the Global Constraints.
  - `test_stats_collect_by_role_and_task`, `test_stats_json_cli` (`clankerswarm stats --json` keys as above).
- [x] **Step 2: Run** `uv run pytest tests/test_telemetry.py tests/test_stats.py -q` — FAIL.
- [x] **Step 3: Implement.** `ThreadingHTTPServer` on a daemon thread, one SQLite connection per request thread via
  `db.connect`; any parse error answers 400 and stores nothing for that body. `wall_seconds` of a task:
  `done_at − started_at` (now when not done); of an item: `done_at − claimed_at`.
- [x] **Step 4: Run** — PASS; ruff clean.
- [x] **Step 5: Commit** `feat: OpenTelemetry usage receiver and clankerswarm stats`.

### Task 3: The `Host` protocol, the process host and `run` without herdr

Complexity: high

**Files:**
- Create: `src/clankerswarm/hosts.py` (`Host` Protocol, `ProcessHost`, `choose_host`)
- Modify: `src/clankerswarm/runner.py` (parameter `herdr` → `host`; start/stop the `Receiver`; OTel env into every
  agent's and the orchestrator's env; refusals per record §7; on exit `host.shutdown()` when it has one)
- Modify: `src/clankerswarm/cli.py` (`run [--host herdr|process]`)
- Modify: `tests/fakes.py` (a fake `claude` script for the process host)
- Test: `tests/test_hosts.py`, `tests/test_runner.py`, `tests/test_e2e.py`

**Interfaces:**
- Consumes: Task 2's `Receiver`, `otel_env`.
- Produces:
  - `hosts.Host` (Protocol): the ten methods of `herdr.Herdr` with today's signatures (record §7).
  - `hosts.ProcessHost(root: Path, claude: str = "claude")`: workspace ids `proc:<role>`, tab and pane ids
    `proc:<agent-name>`; `agent_start(name, kind, pane, args)` runs
    `[claude, "-p", "--output-format", "stream-json", "--verbose", *args]` with stdin `DEVNULL`, cwd the root,
    the env given at `create_workspace`/`create_tab`, stdout to `.cache/clankerswarm/log/<name>.jsonl`, stderr to
    `<name>.err`; `agents()` lists live processes with `agent_status: "working"`; `close_tab` and `shutdown()`
    SIGTERM, SIGKILL after 10 s; `rename_tab`/`notify` append to `.cache/clankerswarm/log/host.log`.
  - `hosts.choose_host(env: Mapping[str, str], choice: str | None) -> Host | str` (a `str` is the refusal text).
  - `runner.run(root, env, *, host, poll=3.0, orchestrator_cmd=None, provider_for=get_provider) -> int`.

- [x] **Step 1: Write the failing tests**
  - `test_choose_host`: herdr env → `Herdr`; plain env → `ProcessHost`; `--host herdr` without `TERM_PROGRAM=herdr`
    → refusal text; `--host herdr` with no `herdr` on PATH → refusal text.
  - `test_process_host_spawn_and_gone` (fake claude sleeps; listed as working; kill it → absent),
    `test_process_host_argv` (fake claude writes its argv: begins `-p --output-format stream-json --verbose`),
    `test_process_host_shutdown_kills` (a fake ignoring SIGTERM is gone within 11 s).
  - `test_run_process_host_relaunches_gone_agent` (fake host, fake provider: a gone agent gets `Relaunch`).
  - `test_run_sets_otel_env`: the env passed to `create_tab`/`create_workspace` and to the orchestrator contains
    `OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:<receiver port>` and the member/role attributes.
  - Existing `tests/test_runner.py` tests keep passing with `host=FakeHerdr()`.
  - `tests/test_e2e.py`: a second test `test_e2e_swarm_roundtrip_process_host` (marker `e2e`) running the same
    script with `--host process` outside herdr; skipped when `claude` is not on PATH.
- [x] **Step 2: Run** `uv run pytest tests/test_hosts.py tests/test_runner.py -q` — FAIL.
- [x] **Step 3: Implement.** Rename `herdr`→`host` through `runner` (keep `herdr_view` as `host_view`);
  the `TERM_PROGRAM` refusal moves into `choose_host`; the orchestrator without a scripted command runs in the
  foreground under either host, as today.
- [x] **Step 4: Run** `uv run pytest -m "not e2e" -q` — PASS; ruff clean.
- [x] **Step 5: Commit** `feat: Host protocol and the process host; run without herdr`.

### Task 4: The bench orchestrator (runs inside the container)

Complexity: medium

**Files:**
- Create: `src/clankerswarm/bench/__init__.py`, `src/clankerswarm/bench/orchestrate.py`
- Test: `tests/test_bench_orchestrate.py`

**Interfaces:**
- Consumes: `work.add_task`, `work.add_item`, `stats.collect`, the task status of Task 1.
- Produces:
  - `python -m clankerswarm.bench.orchestrate --instruction-file PATH --max-cost USD --max-minutes N`
    (the value of `CLANKERSWARM_ORCHESTRATOR_CMD` inside the container).
  - `orchestrate.watch(conn, task_id: int, *, max_cost: float, max_minutes: float, now, sleep, live_agents)
    -> Iterator[dict]` yielding progress events, each one JSON line on stdout:
    `{"event": "item_added"|"item_claimed"|"item_done"|"task_status"|"heartbeat"|"end", "item": int|null,
    "member": str|null, "status": str|null, "tokens": int, "cost_usd": float, "elapsed_s": int, "reason": "done"|"cost"|"time"|
    "no_agents"|null}`; `end` is last.

- [x] **Step 1: Write the failing tests** (a temp repo with `clankerswarm.yaml`, fake clock and sleep):
  - `test_starts_task_and_architect_item`: one task with the instruction as description, one queued `architect` item.
  - `test_emits_item_events_once`, `test_heartbeat_every_30s`.
  - `test_ends_on_task_done`, `test_ends_on_cost_cap` (insert `usage` rows summing > cap → `reason: "cost"`),
    `test_ends_on_time_cap`, `test_ends_when_no_live_agent` (`live_agents` returns 0 after the first item claim).
- [x] **Step 2: Run** `uv run pytest tests/test_bench_orchestrate.py -q` — FAIL.
- [x] **Step 3: Implement.** Poll every 2 s; `live_agents` defaults to counting active agent members whose
  `herdr_pane` is listed by the process host's live processes (record §15: the runner's liveness).
- [x] **Step 4: Run** — PASS; ruff clean.
- [x] **Step 5: Commit** `feat: the bench orchestrator with progress events and caps`.

### Task 5: Bench tasks and the layer image

Complexity: medium

**Files:**
- Create: `src/clankerswarm/bench/tasks.py`, `src/clankerswarm/bench/image.py`,
  `src/clankerswarm/bench/Dockerfile`
- Modify: `pyproject.toml` (extra `bench = ["featurebench; python_version >= '3.12'", "datasets; python_version >=
  '3.12'"]`; the Dockerfile as package data)
- Test: `tests/test_bench_tasks.py`, `tests/test_bench_image.py`

**Interfaces:**
- Produces:
  - `tasks.SEABORN_IMAGE`, `tasks.LITE_IDS` (the three ids of the Global Constraints).
  - `tasks.select(rows: list[dict], spec: list[str]) -> list[dict]` (`["lite"]`, `["all"]` or ids; refuses an id
    not in the seaborn image's `fast` rows with `BenchError`); each row gains `level` from the `.lv<n>` suffix.
  - `tasks.load_rows() -> list[dict]` (datasets, `LiberCoders/FeatureBench`, `v1.1`, split `fast`).
  - `image.layer_tag(base_digest: str, source_dir: Path, dockerfile: Path) -> str` (`clankerswarm-bench:<12 hex>`).
  - `image.ensure_layer(docker: DockerLike, source_dir: Path) -> str` (builds only when the tag is missing; pulls
    the seaborn image only when missing, after printing its 10.4 GB compressed size).
  - `image.DockerLike` (Protocol: `image_digest(name) -> str | None`, `pull(name)`, `build(context, tag)`,
    `has_image(tag) -> bool`).

- [x] **Step 1: Write the failing tests**
  - `test_select_lite_all_ids`, `test_select_refuses_foreign_id`, `test_level_from_suffix`.
  - `test_layer_tag_stable_and_changes_with_source`, `test_ensure_layer_builds_once` (fake docker records calls; no
    pull when the base is present).
  - `test_dockerfile_contents`: `FROM` the seaborn image, `useradd -m -u 1001 swarm`, the native Claude installer run
    as `swarm`, a venv on `/opt/miniconda3/bin/python` with clankerswarm installed, the `.bashrc` conda line,
    no `USER` line (root stays default).
- [x] **Step 2: Run** `uv run pytest tests/test_bench_tasks.py tests/test_bench_image.py -q` — FAIL.
- [x] **Step 3: Implement.** `layer_tag` hashes the digest, every tracked file under `src/` and `pyproject.toml`,
  and the Dockerfile bytes (sha256). The build context is a temp dir under `.cache/bench/` holding the Dockerfile and
  an sdist-free copy of the source (`src/`, `pyproject.toml`, `README.md`).
- [x] **Step 4: Run** — PASS; ruff clean.
- [x] **Step 5: Commit** `feat: bench task selection and the layer image`.

### Task 6: The bench driver: one task, the baseline, live output, scoring

Complexity: high

**Files:**
- Create: `src/clankerswarm/bench/driver.py`, `src/clankerswarm/bench/live.py`
- Test: `tests/test_bench_driver.py`, `tests/test_bench_live.py`

**Interfaces:**
- Consumes: Task 4's orchestrator command and events; Task 5's `select`, `ensure_layer`.
- Produces:
  - `driver.FeatureBenchLike` (Protocol: `create_container(row) -> Container`, `initialize(container, row) -> bool`,
    `exec(container, cmd: str, user: str = "root", stream: Callable[[str], None] | None = None) -> tuple[int, str]`,
    `put_tar(container, path: str, tar: bytes)`, `complete(container, row) -> str | None`, `remove(container)`,
    `instruction(row) -> str`, `evaluate(preds: Path, out_dir: Path) -> dict[str, dict]`).
  - `driver.run_task(fb, row, *, mode: Literal["swarm", "baseline"], caps: Caps, roles_dir: Path,
    credentials: Path, on_line: Callable[[str], None]) -> TaskResult`.
  - `driver.Caps(max_cost: float, max_minutes: float)`; `driver.TaskResult` (dataclass: the fields of one `tasks[]`
    entry of record §8 "Results", plus `patch: str`).
  - `live.format(index: int, total: int, short_id: str, event: dict) -> str` (the record's lines, e.g.
    `[1/3] test_algorithms · item 2 done by coder-1 · 1.2M tok · $3.10 · 12m`).

- [x] **Step 1: Write the failing tests** (a fake `FeatureBenchLike` recording calls):
  - `test_swarm_task_steps_in_order`: create → initialize (as root) → `chown -R swarm /testbed` → write
    `clankerswarm.yaml` (base = the prepared branch, `permission_mode: bypassPermissions`) and roles, append them and
    `.cache/` to `.git/info/exclude` → credentials tar owned by 1001 into `/home/swarm/.claude/` → `run --host process`
    as `swarm` with `CLANKERSWARM_ORCHESTRATOR_CMD` → `chown -R root /testbed` → fast-forward base to the task branch
    → remove worktrees → `stats --json` → complete → remove.
  - `test_capped_task_still_scored`: orchestrator's `end` has `reason: "cost"` → result `capped: "cost"`, patch
    still extracted.
  - `test_baseline_reads_result_line`: baseline mode runs `claude -p` with `--permission-mode bypassPermissions
    --output-format stream-json --verbose`; tokens and cost come from the stream's `result` line.
  - `test_container_removed_on_failure`: `initialize` returns False → `remove` still called, result marked failed.
  - `test_live_format_lines`: the five example lines of record §8 "Live output".
- [x] **Step 2: Run** `uv run pytest tests/test_bench_driver.py tests/test_bench_live.py -q` — FAIL.
- [x] **Step 3: Implement.** The real `FeatureBenchLike` wraps `ContainerManager`, `RuntimeHandler`,
  `TaskInstance.from_dict` and the evaluator (`fb eval` as a subprocess, `--split fast --data-version v1.1`, its own
  fresh output dir); `instruction(row)` reuses FeatureBench's own instruction builder (record §15). `--jobs N` runs
  `run_task` in a thread pool of N.
- [x] **Step 4: Run** — PASS; ruff clean.
- [x] **Step 5: Commit** `feat: the bench driver, baseline and live output`.

### Task 7: Results, `bench compare` and the `bench` commands

Complexity: medium

**Files:**
- Create: `src/clankerswarm/bench/results.py`, `src/clankerswarm/bench/cli.py`, `bench/results/.gitkeep`
- Modify: `src/clankerswarm/cli.py` (`bench run`, `bench compare` dispatch), `README.md` (metrics, hosts, bench)
- Test: `tests/test_bench_results.py`, `tests/test_bench_cli.py`

**Interfaces:**
- Consumes: Task 6's `run_task`, `TaskResult`; Task 5's `select`, `ensure_layer`.
- Produces:
  - `results.write(dir: Path, kind: str, meta: dict, tasks: list[TaskResult]) -> Path`
    (`<YYYYMMDD-HHMMSS>-<short-sha>.json`, the schema of record §8).
  - `results.compare(dir: Path) -> str` (one row per file: date, commit, roles hash, resolved, mean F2P, cost, time;
    the newest baseline per task and model beside).
  - `clankerswarm bench run [--tasks …] [--baseline] [--max-cost USD] [--max-minutes N] [--jobs N]`,
    `clankerswarm bench compare`.

- [x] **Step 1: Write the failing tests**
  - `test_write_schema` (every key of record §8 present; `roles_hash` is the sha256 of the role files' bytes in
    name order), `test_compare_rows_and_baseline`.
  - `test_bench_refusals`: no credentials file, no `docker` on PATH, Python 3.11 (monkeypatched `sys.version_info`),
    featurebench not importable, a foreign task id — each exit `EXIT_REFUSED` with one line, no container created.
  - `test_bench_run_defaults`: fake driver; caps 15 and 45, jobs 1, tasks the three lite ids.
- [x] **Step 2: Run** `uv run pytest tests/test_bench_results.py tests/test_bench_cli.py -q` — FAIL.
- [x] **Step 3: Implement.** README gains three short sections: `stats` and the telemetry, `--host`, `bench run`
  with its costs and caps.
- [x] **Step 4: Run** `uv run pytest -m "not e2e" -q` — PASS; ruff clean.
- [x] **Step 5: Commit** `feat: bench results, compare and the bench commands`.
