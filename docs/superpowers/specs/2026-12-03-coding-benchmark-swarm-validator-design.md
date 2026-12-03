# clankerswarm: token metrics, a herdr-free host, and a coding benchmark as the swarm's validator — design

Date: 2026-12-03 · Branch: `feature/coding-benchmark-swarm-validator` · Status: brainstorm, approved approach

Builds on `2026-12-02-own-swarmchat-implementation-design.md` (the "first design record" below); where the two
disagree, this one wins (§7 supersedes its §3 "herdr ≥ 0.9.5 is required for `run`" and its §11 refusal of `run`
outside herdr).

## 1. Intent

The owner wants a benchmark that validates the swarm: something that runs today, that the current swarm (short
starter roles, no tuning) does badly on, and whose score rises as proper roles are added and the system is optimized.
Each run must also say what it cost: **token use and timing become first-class in clankerswarm itself**, not only in
the benchmark harness. And clankerswarm must run without herdr: herdr is the owner's UI, never a requirement.

The owner cannot afford an expensive loop: a benchmark run is small, capped and runs on their Claude subscription.
Everything foreign (the benchmark's repos and tests, the agents with permissions bypassed) runs in a container,
never on the owner's machine directly.

## 2. Goals, non-goals, anti-goals

Goals:

- Every agent's API requests and tool calls are recorded (tokens, cost, durations), joined to member, role, task and
  item; `clankerswarm stats` shows them.
- Tasks have a status (`open | in_progress | done`) and an explicit end, `clankerswarm task done`.
- `clankerswarm run` works with no herdr: a `process` host starts the agents as plain subprocesses.
- `clankerswarm bench run` runs the swarm on FeatureBench tasks of **one** image (seaborn), inside a container, prints
  progress live, scores with FeatureBench's own evaluator and writes a committed results file; `bench compare` shows
  the trend, swarm against a single-agent baseline.

Non-goals (this branch):

- A tmux host; a live token view in tab titles or the sidebar; more FeatureBench images or other benchmarks
  (NL2Repo-Bench, SWE-bench); the benchmark as a gate; providers other than Claude.

Anti-goals (a failure even if it technically works):

- Pulling more than the one benchmark image, or any per-run image downloads.
- A benchmark run without a hard cost cap, or one that silently eats the owner's quota.
- Foreign code, or an agent with permissions bypassed, running outside a container.
- The owner's credentials file writable from a container, or personal data (email, account ids) stored from
  telemetry.
- A score that can be produced without the swarm doing the work (the agents never see the reference solution).
- herdr becoming required again anywhere.

## 3. Constraints

- Claude only; the subscription login (owner's ruling), so cost figures are API-equivalent (`cost_usd`), quota is
  not observable.
- One image: `libercoders/featurebench-specs_seaborn-instance_52738fbb` (28.5 GB on disk, 10.4 GB compressed; already
  pulled on this machine). Tasks of other images are refused.
- FeatureBench's `fast` split settings (no GPU); dataset `LiberCoders/FeatureBench`, revision `v1.1`.
- Host: Docker, uv, 16 cores, about 300 GB free disk.
- The existing herdr path keeps working unchanged for the owner.

## 4. Approaches

**Metrics source.** (a) Claude Code's OpenTelemetry, received by `clankerswarm run` — **picked**: per-request cost
and duration from Claude itself, subagents included, our own tags on every event, a standard stream that can later be
forwarded. (b) The transcript read by the Stop hook: no new process, but no cost, no tool timings, subagent
transcripts separate. (c) Both: more code for little.

**Running without herdr.** (a) A `Host` interface; herdr is today's code behind it, `process` is new and runs
`claude -p` subprocesses that keep looping through our Stop hook — **picked**, tmux later. (b) Interactive `claude`
on a pty: screen-scraping dialogs and prompts. (c) tmux now as well: larger branch, the benchmark does not need it.

**Benchmark.** FeatureBench (feature-level tasks in real repos, low scores, an evaluator that takes any patch) —
**picked**, restricted to one image after the owner rejected per-task 28 GB images. Considered and dropped:
SWE-bench Verified/Pro (saturated, small bug fixes), Terminal-Bench (shell work, not roles), NL2Repo-Bench (own image
possible, but the owner chose FeatureBench), self-written coordination drills (the owner wants the benchmark).

**Bench driver.** (A) Our own driver, FeatureBench used as a library for the dataset, `/testbed` preparation, patch
extraction and evaluation — **picked**: we own live output, credentials, caps and cleanup. (B) A clankerswarm adapter
inside FeatureBench's inference framework: less code, but output, credentials and stats squeezed through their hooks
and a fork of their repo.

## 5. Metrics: OpenTelemetry into SQLite

**Receiver.** `clankerswarm run` starts an OTLP/HTTP receiver thread on `127.0.0.1`, a free port, for its lifetime:
`POST /v1/logs` is parsed (JSON encoding only), `POST /v1/metrics` is accepted and dropped (answers `200 {}`). It
writes to the swarm's SQLite database through its own connection.

**Agent environment.** Every agent and the orchestrator `run` launches gets:

```text
CLAUDE_CODE_ENABLE_TELEMETRY=1
OTEL_LOGS_EXPORTER=otlp
OTEL_METRICS_EXPORTER=none
OTEL_EXPORTER_OTLP_PROTOCOL=http/json
OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:<port>
OTEL_LOGS_EXPORT_INTERVAL=1000
OTEL_RESOURCE_ATTRIBUTES=clankerswarm.member=<id>,clankerswarm.role=<role>
```

**Stored events** (the spike's observed names and fields, Claude Code 2.1.335):

- `api_request`: `model`, `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_creation_tokens`, `cost_usd`,
  `duration_ms`, `ttft_ms`, `session.id`, `query_source`, `event.timestamp`.
- `tool_result`: `tool_name`, `duration_ms`, `success`, `event.timestamp`.
- Nothing else; in particular never `user.email`, `user.account_*`, `user.id`, `organization.id`.

**Table `usage`:** `id`, `ts` (the event timestamp), `kind` (`api_request | tool_result`), `member`, `role`, `task`,
`item`, `model`, `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_creation_tokens`, `cost_usd`,
`duration_ms`, `ttft_ms`, `tool_name`, `success`, `session_id`. `task`/`item` are joined at insert time: the item the
member held a claim on at `ts` (`claimed_at ≤ ts < done_at`, or still claimed); else the task of the member's most
recent claim before `ts`, item null (so the architect's turns after its split item, including the one that calls
`task done`, and every agent's turns after `item done` count toward the task); else null (the orchestrator, an agent
before its first claim). A claim is read from the `items` rows as they stand (`claimed_by`, `claimed_at`,
`done_at`): `item release` clears `claimed_by` and `claimed_at` (`work.item_release`), so a released claim is
forgotten and its events fall to the fallbacks; no claim history table is added. The events carry no cwd and a
member has no worktree outside a claim, so no worktree fallback. An event whose member is unknown is stored with
`member` as reported.

**Loss.** Events in flight when an agent is killed, or sent while no `run` is up, are lost; acceptable, and `stats`
says "telemetry since <first event>".

**Items' timing.** `items` keep `claimed_at` and `done_at`; they gain `created_at` (they have none today; null on
the rows of an existing database), so queue time (created → claimed) and work time (claimed → done) are both known.

**`clankerswarm stats [--task N] [--json]`.** Totals of tokens (four kinds), cost, request time and tool time, plus
wall time, by task, item, role and member. Plain output is a table; `--json` is the harness's input.

## 6. Task status

- `tasks` gains `status` (`open | in_progress | done`, default `open`), `started_at`, `done_at`.
- `in_progress` and `started_at` are set by the first claim of any of the task's items.
- `clankerswarm task done <id>`: sets `done` and `done_at`; refused while any item of the task is `queued` or
  `claimed` (the message names them). Idempotent on a done task.
- The architect's role file gains one instruction: call `task done` once the reviewer approved the last item and no
  work is left. Nothing else in the roles changes in this branch: the benchmark measures the starter roles.

## 7. Hosts

`runner` talks to a `Host`, never to herdr directly:

```text
Host
  spawn(member, role, argv, env, cwd, label) -> handle
  status(handle) -> working | idle | blocked | gone
  rename(handle, label)
  notify(title, body)
  close(handle)
```

The five operations are carried by the surface `runner` and `reconcile` already use (decided while planning, so
that `reconcile.plan` and its tests stay as they are): a `Host` protocol with `workspaces()`, `tabs(workspace)`,
`agents()`, `create_workspace(...)`, `create_tab(...)`, `rename_tab(...)`, `close_tab(...)`, `close_workspace(...)`,
`agent_start(...)`, `notify(...)`, the signatures of `herdr.Herdr` today. spawn is `create_workspace`/`create_tab` then
`agent_start`; status is `agents()` (a pane's `agent_status`, absent when gone); rename is `rename_tab`; close is
`close_tab`/`close_workspace`. The process host gives each role a synthetic workspace id and each agent a synthetic
tab and pane id, stored in the same `members` columns.

- **herdr**: today's `herdr.py` calls behind the interface (workspace per role, tab per agent); behaviour unchanged.
- **process**: `claude -p --output-format stream-json --verbose` plus the arguments the provider already builds
  (`ClaudeProvider.launch_args`: `--session-id`/`--resume`, `--append-system-prompt-file`, `--settings`, `--model`,
  `--permission-mode`, and last the first prompt, or "The swarm resumed. End your turn to receive work." on a
  resume), as a subprocess with stdin closed; its stdout goes to `.cache/clankerswarm/log/<agent>.jsonl`,
  stderr to `<agent>.err`. `status`: running → `working`, exited → `gone` (the reconciler relaunches it as it does a
  vanished herdr agent: `--resume` when its transcript exists, `ClaudeProvider.session_exists`, else a fresh
  session). There is no `blocked`: in print mode a tool outside the allow-list is denied and
  the agent sees the denial. `rename` and `notify` only log. `close` sends SIGTERM, then SIGKILL after 10 s.
  When `run` exits, it closes every process-host agent this way: the handles do not outlive `run`, so survivors would
  be orphans, and a cost or time cap must really stop spending. The next `run` finds them `gone` and relaunches them
  with `--resume`. The first record's "nothing is killed" (its §11) holds for herdr only.
- The orchestrator under `process`: the scripted orchestrator (`CLANKERSWARM_ORCHESTRATOR_CMD`) as today; without
  it, the owner's interactive orchestrator runs in the foreground of the terminal `run` was started from.
- Choice: `TERM_PROGRAM=herdr` → herdr, otherwise process; `clankerswarm run --host herdr|process` overrides. The
  "run it in a herdr pane" refusal goes; `--host herdr` outside herdr, or with no `herdr` on PATH, is still refused
  (the process host needs no `herdr` binary).
- The Stop-hook loop is unchanged: the spike showed a `-p` session blocked by the hook continues with the reason as
  its next input and ends when the hook allows the stop.

## 8. The benchmark

### Tasks and the image

- Dataset `LiberCoders/FeatureBench` `v1.1`, split `fast`, only rows whose `image_name` is the seaborn image: 9 tasks,
  all level 1. The default slice is the 3 of them also in `lite`:
  `mwaskom__seaborn.7001ebe7.test_algorithms.1f0181c2.lv1`, `…test_regression.ce8c62e2.lv1`,
  `…test_statistics.0f2ae277.lv1`. `--tasks all` runs the 9; `--tasks <id>…` picks.
- FeatureBench is an optional dependency: `clankerswarm[bench]` (featurebench, datasets). `bench` without it says how
  to install it. featurebench (0.3.0 in the spike) requires Python ≥ 3.12 while clankerswarm's `requires-python` is
  ≥ 3.11: the extra carries that marker, and `bench` on 3.11 says so. Only the driver on the host needs it; nothing of
  FeatureBench is installed in the container.
- The layer image `clankerswarm-bench:<hash>`: `FROM` the seaborn image, a user `swarm` (uid 1001; uid 1000 is taken
  in the image, `nonroot`), Claude Code via the native installer, clankerswarm installed from the current checkout
  into a virtualenv of its own on the image's Python 3.11 (`/opt/miniconda3/bin/python`; the conda env `testbed` is
  Python 3.10, below `requires-python`, and is never touched). `swarm`'s `~/.bashrc` gets the line root's has
  (`source /opt/miniconda3/etc/profile.d/conda.sh && conda activate testbed`), so the agents' shells see the
  environment FeatureBench's own agents see. The layer leaves root the image's default user: FeatureBench's
  `ContainerManager.exec_command` runs as the default user (no `user` argument) and sources its `~/.bashrc`, and the
  preparation and the patch extraction need root; `swarm` is only ever reached by `docker exec -u swarm`. The tag is a
  hash of the base image digest, clankerswarm's source tree and the Dockerfile; rebuilt only when it changes. Never
  pulls anything but the seaborn image (once, if missing, after saying its size).

### One task, step by step

1. Build the task with `TaskInstance.from_dict`, `level` set from the id's suffix (`.lv1` → 1: the dataset rows have
   no `level` column), and create a container from the layer (FeatureBench's `ContainerManager`, the task's
   `get_docker_runtime_config()`).
2. Prepare `/testbed` with FeatureBench's `RuntimeHandler.initialize_runtime` (as root): `apt-get install` tmux and
   asciinema (it needs the network, every task), restore the repo, apply the mask patch, delete the FAIL_TO_PASS test
   files, environment fixes, remove stale bytecode, a fresh git repo with one commit.
3. Make `/testbed` the swarm root: `chown -R swarm`, write `clankerswarm.yaml` (`base`: the branch the preparation
   committed, read as `swarm` since root's git refuses the chowned repository; each role with its `count`, its `model` and `permission_mode: bypassPermissions`) and copy the
   configured roles' files from this checkout's `clankerswarm/roles/` (not `orchestrator.md`: the orchestrator in
   the container is the scripted bench one), and list them and `.cache/` in `.git/info/exclude`, so neither they nor the
   task worktrees (under `.cache/clankerswarm/tasks/`) ever enter the patch.
4. Copy the owner's `~/.claude/.credentials.json` in as a fresh file owned by `swarm` (a tar stream into
   `/home/swarm/.claude/`); never a mount.
5. `docker exec -u swarm` `clankerswarm run --host process` with `CLANKERSWARM_ORCHESTRATOR_CMD` set to the bench
   orchestrator (a module of clankerswarm). It adds one task whose description is the instruction FeatureBench's
   inference gives its agents for this task (built from the problem statement the same way) and queues one item of
   it for the `architect` to split (a task alone starts nothing: agents only ever claim items), then watches: it prints
   one JSON progress line per change (item added, claimed, done; task status; running tokens and cost from `usage`)
   and every 30 s a heartbeat, and exits when the task is `done`, the cost cap or the time cap is reached, or the swarm
   has no live agent. Exiting ends `run`, which shuts the swarm down.
6. Afterwards, the agents' own logs are fetched beside the task's log, best effort (the swarm's
   `/testbed/.cache/clankerswarm/log/` as `<id>.swarm/`, the baseline's stream, teed to `/tmp/baseline.jsonl`, as
   `<id>.baseline`); then, as root in `/testbed`: `chown -R root` it back first (the image's git, 2.34.1, refuses a repository
   another user owns, "detected dubious ownership", and `complete_runtime` runs git as root there), then
   fast-forward the base branch to the task branch (only work that reached the
   task branch counts), remove the worktrees, `stats --json`, then `RuntimeHandler.complete_runtime` extracts the
   patch. The container is removed.
7. Score: one `output.jsonl` line `{instance_id, model_patch, model_name_or_path, n_attempt: 1}` per task, then
   FeatureBench's evaluator (`--split fast --data-version v1.1`) into a fresh output directory per run (it caches by
   directory). Read per task: resolved, F2P pass rate, P2P pass.

### Caps and cost

- `--max-cost` (default 15, USD API-equivalent) and `--max-minutes` (default 45) per task; reaching one stops the
  swarm and the task is scored as it stands, its result marked `capped: cost|time`.
- A default run (3 tasks) therefore costs at most about $45 API-equivalent. `--jobs N` (default 1) runs tasks in
  parallel containers.

### Baseline

`bench run --baseline` runs, per task, one plain `claude -p "<the same instruction>"` with `bypassPermissions` in an
identical container (steps 1–4), no clankerswarm. Its tokens and cost come from the stream-json `result` line
(`usage`, `total_cost_usd`, `duration_ms`); scored the same way. Its caps: `timeout <max-minutes·60>` around it
(exit 124: `capped: time`) and `--max-budget-usd <max-cost>` (the result subtype `error_max_budget_usd`:
`capped: cost`); a run without a result line, or one ending `is_error`, carries an `error`, unless a cap ended it (then it is
only `capped`, scored as it stands). Its `models` is
`{"claude": "default"}` (no `--model`). The baseline result is stored like any run, tagged
`baseline`, and `compare` reuses the newest one per task and model.

### Live output

One line per event on the owner's terminal, e.g.:

```text
[1/3] test_algorithms · prepared /testbed (41s)
[1/3] test_algorithms · item 2 claimed by coder-1 · 210k tok · $0.62 · 3m
[1/3] test_algorithms · item 2 done by coder-1 · 1.2M tok · $3.10 · 12m
[1/3] test_algorithms · task done · 1.9M tok · $4.80 · 19m · scoring…
[1/3] test_algorithms · RESOLVED (F2P 100%)
```

### Results

`bench/results/<YYYYMMDD-HHMMSS>-<short-sha>.json`, written by `bench run`, committed by the owner when they want the
data point:

```json
{
  "kind": "swarm | baseline",
  "clankerswarm_commit": "…", "roles_hash": "…", "models": {"architect": "…", "coder": "…"},
  "claude_code_version": "…", "dataset": "LiberCoders/FeatureBench@v1.1", "image": "…",
  "caps": {"max_cost": 15, "max_minutes": 45},
  "tasks": [{"id": "…", "resolved": false, "f2p_pass_rate": 0.4, "p2p_pass": true, "capped": null,
             "tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0}, "cost_usd": 0.0,
             "wall_seconds": 0, "items": 0, "items_done": 0, "by_role": {"coder": {"cost_usd": 0.0}},
             "error": null}],
  "totals": {"resolved": 0, "f2p_pass_rate": 0.0, "cost_usd": 0.0, "wall_seconds": 0}
}
```

`clankerswarm bench compare` prints one row per results file (date, kind, commit, roles hash, resolved, mean F2P,
cost, time), then a section with the newest baseline per task and model. A task's `error` says why it failed (a
step that broke, a baseline that ended in error), null otherwise.

## 9. CLI summary (new and changed)

```text
clankerswarm run [--host herdr|process]
clankerswarm task done <id>
clankerswarm stats [--task N] [--json]
clankerswarm bench run [--tasks lite|all|<id>…] [--baseline] [--max-cost USD] [--max-minutes N] [--jobs N]
clankerswarm bench compare
```

## 10. Data model changes (SQLite)

- `usage` (§5), new, indexed on `(task)`, `(member)`, `(ts)`.
- `tasks`: `status`, `started_at`, `done_at`.
- `items`: `created_at` (new; null on existing rows).
- The schema migrates in place on `db.connect` (columns added when missing), as existing databases must keep working;
  today `connect` only runs `CREATE TABLE IF NOT EXISTS` (`meta.schema_version` is `1`), so the column additions are
  new code there.

## 11. Testing and gates

- `check`: unit tests for the OTLP log parsing (a fixture shaped like the spike's events, with the PII fields present
  and asserted absent from the table), the claim-time join, `stats`, task status and `task done`'s refusal, the
  `Host` selection, the process host against a fake `claude` script (spawn, exit → `gone`, close), the bench
  orchestrator's progress lines and caps against a fake database, the results file and `compare`.
- The bench driver's Docker and FeatureBench steps are behind small seams and tested with fakes; no test pulls an
  image, starts a container or spends tokens in `check`.
- `verify`: the existing end-to-end test also runs under the process host (it spends tokens as the herdr one does).
- `bench run` is never a gate: manual, costly, nondeterministic.

## 12. The spike (2026-12-03, `.cache/spike/`, not committed)

Showed, on this machine:

- In a thin layer over the seaborn image, as a non-root user with `bypassPermissions`: the copied subscription login
  works; `claude -p` blocked twice by a Stop hook did both follow-ups and ended when allowed; a subagent ran.
- OTel over `http/json` to a local receiver: 9 `api_request` events, the resource attributes
  `clankerswarm.member`/`clankerswarm.role` on each, the summed `cost_usd` equal to Claude's own `total_cost_usd`
  ($0.2521384, so subagent requests are included); all events arrived within 4 s of exit. Events also carry the
  account email and ids.
- FeatureBench as a library: `RuntimeHandler.initialize_runtime` prepared `/testbed`, reversing the mask patch and
  `complete_runtime` produced a patch that `fb eval --split fast` resolved (100%), as did the gold patch; no GPU. With
  the `lite` split's settings eval asks for a GPU and fails; eval reuses earlier results in the same output directory.
- `TaskInstance.from_dict` needs `level` set (1 for these tasks, the suffix `.lv1`).

Did not cover: clankerswarm itself in the container (the process host does not exist yet), the agents running the
task's tests as `swarm` in the `testbed` env, the preparation run in the layer image itself, several agents at once
against the plan's rate limits, the real cost of a task, token refresh during a long run.

## 13. Calls made by the session (the owner may overrule)

- A task becomes `in_progress` at the first claim of one of its items.
- `task done` refuses while items are open; the architect's role file gains only the `task done` instruction.
- FeatureBench as an optional extra `clankerswarm[bench]`.
- Our injected files kept out of the patch through `.git/info/exclude`; only work on the task branch counts.
- The baseline through our own driver (FeatureBench's Claude Code adapter needs an API key), its numbers from the
  stream-json result.
- Default caps $15 and 45 min per task; `--jobs` default 1.
- The process host's logs and the foreground interactive orchestrator when no scripted one is set.
- Metrics export off (`OTEL_METRICS_EXPORTER=none`); only `api_request` and `tool_result` stored.

## 14. The owner's rulings in the brainstorm

- Token metrics and timing are first-class in clankerswarm; source OpenTelemetry; recorded plus `clankerswarm stats`,
  live view later.
- Benchmark: FeatureBench; then restricted to one image, seaborn, 3 lite tasks by default, all 9 optional, $15 cap.
- A single-agent baseline, run with `--baseline`, stored and reused.
- Task status `open | in_progress | done` and an explicit `task done`.
- herdr is not a requirement: a `Host` interface, herdr and process now, tmux later.
- The benchmark runs in a container; authentication by a copy of the subscription login.
- A manual `bench run`, results committed as JSON, `bench compare`; live CLI output while it runs.

## 15. Left to the builder

- The exact FeatureBench function that builds the agent instruction from a task (reuse it rather than copy the text).
- How the bench orchestrator detects "no live agent" (the members' liveness the runner already tracks).
- The layout of `stats`' table output.

## 16. Later

A tmux host; live totals in titles; more FeatureBench images when disk allows; NL2Repo-Bench in one own image;
self-written coordination drills; telemetry forwarding to an external collector.
