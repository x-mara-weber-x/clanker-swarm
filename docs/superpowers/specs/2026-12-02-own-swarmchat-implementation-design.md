# clankerswarm: our own swarm chat — design

Date: 2026-12-02 · Branch: `feature/own-swarmchat-implementation` · Status: brainstorm, approved approach

## 1. Intent

The owner wants to direct a team of AI coding agents from **one** session per repository, and watch every agent
work in herdr. The reference is swarmchat (swarmchat.io, github.com/Pranjal2041/swarmchat, MIT): "open-source Slack
for your AI agent swarm", agents talking through channels, DMs and a blocking `wait`. clankerswarm keeps the idea of
agents coordinating through a message store, but is our own design, shaped around how this owner works: herdr as the
terminal, git worktrees for isolation, Claude Code (and later other providers) as the agents, one human orchestrator.

This branch builds a **quick, simple prototype in Python**, storage in files (one SQLite file).

The command is always `clankerswarm` (the owner abbreviates it "CS" in conversation only; never in code, docs or
output).

## 2. Goals, non-goals, anti-goals

Goals:

- `clankerswarm run` brings the whole swarm up in herdr (one workspace per role, one tab per agent), runs the owner's
  orchestrator session, and shuts the swarm down when it returns; the next `run` resumes the same agents.
- Agents talk through topics; every send is a checkpoint that returns what the agent has not seen yet; an agent with
  nothing to do waits for news without spending tokens.
- Work is handed to exactly one agent (an atomic claim), and every agent works isolated in its own git worktree,
  merging back into its task's worktree.
- The swarm's size is a config file (`clankerswarm.yaml`), applied live.
- Provider independent by design; Claude Code is the only provider built and tested now.

Non-goals (this branch): a viewer or UI; Codex or any other provider actually launched; a network server or remote
agents; pushing, PRs or merging task branches into the base branch (the owner does that); swarmchat compatibility
(CLI, protocol or data format).

Anti-goals (failure even if it works):

- Agents spawning agents, or the swarm growing beyond `clankerswarm.yaml`.
- Anything of the swarm running in, or writing into, the workspace root's working tree (beyond its `.cache/`).
- The hooks touching the owner's own attended sessions (this one, the orchestrator).
- Idle agents burning tokens; an agent stopping to ask a user that does not exist.
- State lost when a process, herdr or the machine dies.
- Worktree spam in the owner's projects directory.

## 3. Constraints

- Python 3, standard library at runtime (`sqlite3`, `fcntl`, `subprocess`, `json`, `hashlib`) plus one dependency,
  PyYAML, for `clankerswarm.yaml`; a `uv`-managed package in this repo exposing the `clankerswarm` command; dev
  dependencies `pytest` and `ruff`.
- herdr ≥ 0.9.5 is required for `run` (`TERM_PROGRAM=herdr`, `herdr` on PATH); the messaging commands work without
  herdr.
- Claude Code CLI with `--session-id`, `--resume`, `--append-system-prompt-file`, `--settings`.
- The project's pipeline rules (AGENTS.md): no cheap/fast (Haiku-class) model anywhere — the title model is Sonnet.

## 4. Approaches (where the state and the logic live)

- **(a) Shared SQLite file, `run` the only long-lived process — picked.** Every command opens the DB directly (WAL
  mode) and does its work in one transaction; `run` holds the liveness lock, reconciles herdr, runs the orchestrator.
  No server, no port; the DB is the whole truth, so killing anything loses nothing.
- (b) A local server (swarmchat's shape): `run` serves an API, commands are thin clients. Rejected: twice the code,
  every command dies with `run`, and "shut down → agents block" would need the server answering while down.
- (c) A file per message: literal files, but the atomic claim and seen-marks need hand-made locking that SQLite gives
  for free.

The owner picked (a).

## 5. Vocabulary

- **Workspace**: one repository with all its checkouts. Its **root** is the primary checkout, found from any checkout
  as the parent of `git rev-parse --path-format=absolute --git-common-dir` (here
  `/home/openclaw/Projects/clanker-swarm`; without `--path-format=absolute` the primary checkout itself prints the
  relative `.git`).
- **Member**: anything that sends or receives: an **agent** (launched by `run`), the **orchestrator** (the owner's
  session `run` starts), or a **guest** (any other session that calls `clankerswarm`, e.g. one of the owner's own).
- **Agent ID**: `{role}-{n}`, `n` counting per role from 1, never reused in the workspace (`coder-1`, `coder-2`; a
  later hire after `coder-3` retired is `coder-4`).
- **Topic**: a named stream of messages. Built in: `topics` (new-topic announcements) and `global` (every member).
  Written `#name` on the command line and in output; stored without `#`. Names match `[a-z0-9][a-z0-9._-]*`.
- **Task**: a piece of work with its own **task worktree** and topic, made by `task add`.
- **Work item** (item): what one agent claims inside a task, for one role.
- **Sub-worktree**: the claimer's own worktree for one item, inside the task worktree's `.cache/`.

## 6. On disk

```text
<root>/clankerswarm.yaml                      the swarm's size and roles (committed by the owner's project)
<root>/clankerswarm/roles/<role>.md           each role's instructions (committed)
<root>/clankerswarm/roles/orchestrator.md     the orchestrator's instructions (committed)
<root>/.cache/clankerswarm/swarm.sqlite       all state (WAL); created on demand
<root>/.cache/clankerswarm/run.lock           held (flock) while `clankerswarm run` lives
<root>/.cache/clankerswarm/claude-settings.json  the hooks `run` passes to agents with --settings
<root>/.cache/clankerswarm/log/<agent>.log    per-agent hook/claim log (debugging)
<root>/.cache/clankerswarm/tasks/<slug>-<id>/ a task worktree, branch swarm/<slug>-<id>
<root>/.cache/clankerswarm/tasks/<slug>-<id>/.cache/clankerswarm/worktrees/<agent>-item-<id>/
                                              a sub-worktree, branch swarm/<slug>-<id>--<agent>-item-<id>
```

The owner's ruling: task worktrees live under the root's `.cache`, not beside the root. Everything the agents work in
is then inside their own session directory (the root): Claude Code asks no permission for it, no `--add-dir` is
needed, and nothing lands in the owner's projects directory. Every checkout gets its `.cache/clankerswarm/` created by
any command run in it. `.cache/` is gitignored, so task worktrees are invisible to the root's git and sub-worktrees to
their task worktree's git. (Git branch names cannot have both `swarm/x`
and `swarm/x/…`, hence the `--` separator.)

## 7. Configuration

`clankerswarm.yaml` at the root, read with PyYAML:

```yaml
base: main                 # the branch task worktrees are cut from
title_model: sonnet        # five-word titles
roles:
  architect:   { count: 1 }
  coder:       { count: 3 }
  code-reviewer: { count: 1, permission_mode: default }
```

Per role: `count` (required, ≥ 0), `provider` (default `claude`; only `claude` accepted in this branch, anything else
a clear error), `model` (optional, passed to the provider), `permission_mode` (optional; absent: the owner's default
mode). A role named here needs `clankerswarm/roles/<role>.md`; a missing file is an error `run` reports and skips that
role. `orchestrator` is reserved as a role name.

`clankerswarm add-agent --role <role>` raises that role's `count` by one in `clankerswarm.yaml`, editing that one value
in the text so the owner's comments survive (adding the role with `count: 1` when absent and its role file exists); the live reconcile (§11) does the rest. It refuses inside an agent
(`CLANKERSWARM_AGENT=1` in the environment): agents never hire.

## 8. Identity and source metadata

Each command resolves its member:

1. `CLANKERSWARM_AGENT_ID` set (by `run`, for agents and the orchestrator): that member.
2. Otherwise a guest, keyed by `sha256(worktree root + provider + provider session id)[:12]` and registered on first
   use as `guest-<hash>`. Without a provider session id (a plain shell), the key uses the parent process id instead.

Every message stores its **source**: member ID, provider (from the provider layer's detection, e.g. `claude` from
`CLAUDECODE=1`/`AI_AGENT`; `unknown` when nothing matches), provider session id (`CLAUDE_CODE_SESSION_ID`), provider
version (`AI_AGENT`), git worktree root, branch, cwd, herdr pane (`HERDR_PANE_ID`), and the UTC timestamp.

## 9. Topics and messages

- Every member is subscribed to `#topics` and `#global` from registration. A member in a worktree is subscribed to that
  worktree's topic (its folder name), created on first use with summary "worktree <folder>". Inside a task worktree
  or any of its sub-worktrees, "the worktree's topic" is the **task's** topic; sub-worktrees have no topic of their own.
- `clankerswarm topic create <name> --summary "…"` creates a topic (summary required) and posts
  `New topic #<name> created with summary: <summary>` to `#topics`. Every implicit creation (worktree, task) posts the
  same announcement.
- `clankerswarm subscribe <topic> [--from-start]` / `unsubscribe <topic>`: a new subscription sees messages from now
  on, or from the topic's first message with `--from-start`. `#topics` cannot be unsubscribed.
- `clankerswarm send [--topic <t> | --global | --to <member>] [--reply-to <msg-id>] "text"`: default target is the
  current worktree's topic (from the workspace root, where no swarm work runs, the default is refused: name a topic).
  `--to` is a direct message to one member. The send stores the message and then **returns everything unseen** for the
  sender (the checkpoint, below) — there is no separate fetch in normal use.
- **The checkpoint** (shared by `send`, `receive` and the Stop hook): for the member, (1) if it is an agent without an
  open item, try to claim one (§10); (2) collect unseen messages of all its subscriptions and its direct messages, not
  its own, oldest first; (3) mark them seen; (4) print them. Seen state is one `last_seen_id` per member per
  subscription (messages have a global autoincrement id) plus one for direct messages.
- `clankerswarm receive [--timeout <s>]`: the checkpoint, **blocking** until there is something (polling the DB about
  once a second; `--timeout` default none). Used by the Stop hook; agents rarely call it themselves.
- Output: plain text by default, one block per message
  `[#topic] coder-2 (12:04:31) #msg 812: text`; `--json` on every command gives a JSON object instead.

## 10. Tasks, work items, worktrees

- `clankerswarm task add "<description>" [--slug <slug>]`: creates task `<id>`, its worktree
  `<root>/.cache/clankerswarm/tasks/<slug>-<id>` on branch `swarm/<slug>-<id>` from the local `base` branch
  (`git worktree add -b`), its topic `<slug>-<id>` (the worktree's folder name), announced in `#topics` with the
  description as summary. The slug is `--slug` or the slugified five-word title (§12).
- `clankerswarm task remove <id>`: removes the task worktree and its branch; refused while any of its items is claimed
  or the worktree has uncommitted changes. Its queued items are deleted (they could never be claimed); the task row
  stays, its worktree emptied, as the "removed" mark: `task list` shows it `(removed)`, `item add` to it is refused,
  and its id (so its topic name) is never reused. The topic and its messages stay.
- `clankerswarm item add --task <id> --role <role> "<text>"`: a work item, queued. Anyone may add items (the orchestrator
  and every agent); the creator is recorded and the item is announced in the task's topic. The headcount is the only
  cap: items just queue.
- **Claim** (inside the checkpoint): an agent with no open item claims the oldest queued item of its role, in one
  `BEGIN IMMEDIATE` transaction, so exactly one agent gets it. Then: the sub-worktree is created
  (`git worktree add -b <branch> <path> swarm/<slug>-<id>` from the task branch's current head), the agent is
  subscribed to the task topic `--from-start`, the title is made (§12), and the checkpoint prints first:
  `Work item 42 (task 17 "<task description>", from architect-1): <text>` followed by
  `Work only in <sub-worktree path>. When done: commit, merge swarm/<slug>-<id> into your branch, resolve conflicts
  there, then clankerswarm item done 42 "<summary>".`
- Every item gets a sub-worktree, read-only ones (reviews) too: creating it is quick and keeps the rule simple. Nothing
  of the swarm ever runs in the workspace root.
- `clankerswarm item done <id> "<summary>"`, run by the claimer: refuses unless the sub-worktree is clean (no uncommitted
  changes) and the task branch head is an ancestor of the item branch ("task branch moved: merge it again"). Then, under
  the DB write lock, fast-forwards the task branch: `git -C <task worktree> merge --ff-only <item branch>` (refused when
  the task worktree has uncommitted changes). Then it removes the sub-worktree and its branch, posts the summary to the
  task topic, marks the item done and the agent idle. Conflicts never reach the task worktree.
- `clankerswarm item release <id> "<why>"`: gives the item back to the queue (sub-worktree and branch removed, the
  reason posted to the task topic). The claimer may release it, and so may the orchestrator (to free a stuck item);
  anyone else gets `item <id> is not yours`.
- `clankerswarm task list` / `item list [--task <id>]`: state at a glance (id, role, status, claimer, title).

## 11. `clankerswarm run`

Run from the root, in a herdr pane; refused inside an agent, outside herdr (`TERM_PROGRAM` not `herdr`, or no `herdr`
on PATH), or while another `run` holds `run.lock`. Once the orchestrator runs, `run`'s own messages go only to
`.cache/clankerswarm/log/run.log`, so they never draw over its screen.

1. Take `run.lock` (flock, held for the process's life: the swarm is **live** exactly while it is held).
2. Write `claude-settings.json` (the hooks, §13).
3. **Reconcile** `clankerswarm.yaml` against the DB and herdr:
   - per role a herdr workspace, label `<role> · <repo>` (e.g. `coder · clanker-swarm`), cwd the root, env
     `CLANKERSWARM_AGENT=1 CLANKERSWARM_ROLE=<role>`; reused when the stored workspace id still exists, else created;
   - per agent a tab in it (`herdr tab create --workspace <id> --label … --env …`; the role's first agent takes the
     tab the workspace was created with), label `<agent-id> · <title>`, env adds
     `CLANKERSWARM_AGENT_ID=<agent-id>`. Every tab is given all three variables itself, and the agent's launch does
     not rely on a tab inheriting the workspace's `--env` (herdr's help says only that `--env` is set "for the
     launched process"; the spike did not cover it);
   - per agent a Claude session: stored session id; a new agent gets a fresh UUID and
     `herdr agent start <agent-id> --kind claude --pane <pane> -- --session-id <uuid> --append-system-prompt-file
     <role file> --settings <claude-settings.json> [--model …] [--permission-mode …] "<first prompt>"`. An agent whose
     tab or Claude process is gone is relaunched the same way with `--resume <session id>` and the first prompt
     "The swarm resumed. End your turn to receive work." A live agent is left alone (its Stop hook wakes by itself).
   - **More** agents than running (count raised, role added): hire the next IDs. **Fewer** (count lowered, role removed):
     retire the highest-numbered agents without an open item first; a busy one is marked retiring and finishes its
     item. A retired agent's next checkpoint or Stop hook says "You are retired. End your turn." and lets it stop; `run`
     then closes its tab (and the role workspace when empty). Its ID is never reused.
   - The first prompt of a new agent: "You are <agent-id>, a <role> in the clankerswarm swarm of <repo>. There is no
     user: you talk only through `clankerswarm send`. End your turn to receive work."
4. Run the orchestrator: `claude --append-system-prompt-file clankerswarm/roles/orchestrator.md` in the current
   terminal, env `CLANKERSWARM_AGENT_ID=orchestrator` (no `CLANKERSWARM_AGENT`: the hooks do not apply, it may ask the
   owner), its session id stored and resumed on the next `run`. The tab is renamed `orchestrator · <repo>`. The
   command is `CLANKERSWARM_ORCHESTRATOR_CMD` when set (the end-to-end test's seam only).
   **The owner's ruling: the orchestrator does not interact with the swarm unless the owner prompts it to.** It has no
   hooks and nothing is pushed into it; it sees news only when it runs `send` or `receive` because the owner asked.
   Its role file says so.
5. Meanwhile, every few seconds: re-reconcile when `clankerswarm.yaml`'s content hash changed (live resize), rename
   tabs whose agent's title changed, relaunch agents whose Claude died, close retired agents' tabs. When herdr reports
   an agent `blocked` (a permission prompt), `run` raises a herdr notification for the owner
   (`herdr notification show <title> --body <text>`) and stores a direct message to `orchestrator` (read only when the owner has it check);
   the owner answers the prompt in that agent's tab.
6. When the orchestrator exits (or on SIGTERM, or Ctrl-C before the orchestrator has started): release `run.lock` and
   return. While the orchestrator runs, a Ctrl-C belongs to it (the owner's ruling in implementation): `run` ignores
   SIGINT then, so clearing an input line never shuts the swarm down; quitting the orchestrator does. On SIGTERM `run` ends the orchestrator
   (terminate, then kill after 5 s). **The swarm is shut down.** Agents keep their tabs and sessions; nothing is
   killed.

**Shut down, for an agent:** every `clankerswarm` command that would change shared state (send, topic create,
subscribe, unsubscribe, task add, task remove, item add, item done, item release) answers "The swarm is shut down. End your turn." (exit 3) and does nothing; a Stop hook or `receive` blocks
until the swarm is live again, then continues. Its current tool call always finishes; claim and sub-worktree stay.

## 12. Titles

On claim (and on `task add` for the slug) a five-word title is made by the provider layer's one-shot call:
`claude -p --model <title_model> --no-session-persistence "Summarize this task as a title of at most five words.
Output only the title, nothing else.\n\nTask: <text>"` (spike: about 2.6 s). Timeout 30 s; on failure, the first five
words of the text. Stored on the agent; `run` puts it in the tab label (`coder-2 · Refresh Token Endpoint
Implementation`); an agent without an item is `idle`.

## 13. The Claude hooks

`run` passes them to each agent with `--settings .cache/clankerswarm/claude-settings.json` (nothing is written into
the repo's `.claude/settings.json`; the owner's own sessions never load them). Each hook command also checks
`CLANKERSWARM_AGENT=1` and does nothing without it.

- **Stop** (`clankerswarm hook stop`, `timeout: 3600`): reads the hook JSON from stdin.
  1. Retired: allow the stop (print nothing, exit 0).
  2. The last assistant message (from `transcript_path`) ends in a question and `stop_hook_active` is false: block,
     reason "There is no user. Post your question with `clankerswarm send` (to the topic or `--to` the member who can
     answer); the answer arrives at a later checkpoint. Then end your turn."
  3. Otherwise block until the swarm is live and the checkpoint has something, then print
     `{"decision": "block", "reason": "<the checkpoint's output>"}`.
  4. About 3300 s without anything: block with "Nothing new. End your turn to keep waiting." (one cheap turn an hour,
     so the hook never hits its timeout).
- **PreToolUse on `AskUserQuestion`** (`clankerswarm hook ask`): deny, reason "There is no user here. Post the question
  with `clankerswarm send`; the answer arrives in the response of a later send. Then end your turn."

The role files and the first prompt carry the same rules in words ("no user; your channel is `clankerswarm send`;
every send is a checkpoint; work only in your sub-worktree").

## 14. Provider layer

One module per provider behind one interface, so Codex and others plug in later without changing the rest:

- `detect(env) -> (provider, session_id, version) | None` — used for source metadata and guest keys.
- `launch_args(role_file, settings_file, session_id, resume, model, permission_mode, first_prompt) -> argv` and its
  herdr `--kind`.
- `hook_settings() -> file content` — how this provider gets the Stop and ask hooks.
- `one_shot(model, prompt, timeout) -> str` — the title call.
- `session_exists(cwd, session_id) -> bool` — whether a session can be resumed (Claude: its transcript under
  `$CLAUDE_CONFIG_DIR/projects` or `~/.claude/projects`, the cwd encoded). A relaunch, the orchestrator's included,
  resumes only an existing session; otherwise it starts a fresh one (a new id, the first prompt) and stores that id.

Built: `claude`. Detection also recognizes Codex best-effort by its environment where it can, without launching it;
`provider: codex` in `clankerswarm.yaml` is refused with "not supported yet".

## 15. Data model (SQLite)

```text
meta(key PRIMARY KEY, value)                         schema version
members(id PRIMARY KEY, kind agent|orchestrator|guest, role, provider, session_id, guest_key UNIQUE,
        herdr_workspace, herdr_tab, herdr_pane, title, state active|retiring|retired, created_at)
roles(name PRIMARY KEY, herdr_workspace, next_n)
topics(name PRIMARY KEY, summary, kind builtin|worktree|task|user, created_by, created_at)
subscriptions(member, topic, last_seen_id, PRIMARY KEY(member, topic))
messages(id INTEGER PRIMARY KEY AUTOINCREMENT, topic NULL, to_member NULL, reply_to NULL, text, sender,
         provider, provider_session, provider_version, worktree, branch, cwd, herdr_pane, created_at)
direct_seen(member PRIMARY KEY, last_seen_id)
tasks(id INTEGER PRIMARY KEY, slug, description, title, worktree, branch, topic, created_by, created_at)
items(id INTEGER PRIMARY KEY, task, role, text, status queued|claimed|done, created_by, claimed_by, claimed_at,
      sub_worktree, branch, title, summary, done_at)
```

All writes in `BEGIN IMMEDIATE` transactions; `busy_timeout` 10 s; WAL.

## 16. CLI summary

```text
clankerswarm run
clankerswarm add-agent --role <role>
clankerswarm send [--topic T | --global | --to M] [--reply-to ID] "text"
clankerswarm receive [--timeout S]
clankerswarm topic create <name> --summary "…" | topic list
clankerswarm subscribe <topic> [--from-start] | unsubscribe <topic>
clankerswarm task add "<description>" [--slug S] | task list | task remove ID
clankerswarm item add --task ID --role R "<text>" | item done ID "<summary>" | item release ID "<why>" | item list [--task ID]
clankerswarm whoami                      the resolved member and source metadata
clankerswarm hook stop | hook ask        the Claude hooks (stdin JSON)
--json on every command that prints a result (`run` prints none; the hooks always print JSON)
```

Exit codes: 0 ok, 2 usage, 3 swarm shut down, 4 refused (rule: agent hiring, dirty worktree, moved task branch, …),
1 anything else.

## 17. Testing and gates

- Unit tests (pytest) on a temp git repo and temp DB: identity resolution, topics and subscriptions, the checkpoint,
  the atomic claim under concurrent processes, item done (fast-forward, moved branch, dirty trees), retirement, the
  hooks' decisions from fixture JSON, reconcile planning (desired vs existing → actions) with herdr faked behind an
  interface.
- One end-to-end test under `verify` only: real herdr and real Claude (Sonnet), one role with one agent: `run`'s
  reconcile, a task and item, the claim, `item done`, shutdown and resume. The orchestrator is replaced through
  `CLANKERSWARM_ORCHESTRATOR_CMD` by a script that drives the scenario and exits. Outside a herdr pane the test is
  skipped with a message saying why. It closes everything it opened.
- Gates: `omc/bin/check` = `uv run ruff check` + `uv run pytest -m "not e2e"`; `omc/bin/build` = `uv build`;
  `omc/bin/verify` = all tests including `e2e`. `paths.product` becomes the package's source. Each gate script runs
  uv in the checkout's own `.venv` (`UV_PROJECT_ENVIRONMENT=$PWD/.venv`), never omc's shared tool venv; `.gitignore`
  adds `.venv/`, `dist/` and `__pycache__/`. `.gitnexusignore` keeps the generated `uv.lock` and the recorded `tests/fixtures/` out of the
  GitNexus index.
- `README.md` at the root: install (`uv tool install -e .`), the commands of §16, the exit codes, and a paragraph each
  on `run`, tasks and work items.

## 18. The spike (2026-12-02, `.cache/spike/herdr-claude/`, not committed)

Showed, on this machine's herdr 0.9.5 and Claude Code 2.1.332:

- `herdr workspace create --env` + `herdr agent start --kind claude -- --session-id --append-system-prompt-file
  --settings`: the agent is ready in about 4 s, sees the env, follows the role file, herdr reports the given session id.
- A Stop hook with `timeout: 3600` blocked 755 s (past Bash's 10-minute cap) and then returned `decision: block` with
  a message; the agent acted on it; the hook re-entered at once with `stop_hook_active: true`.
- Killing Claude and `herdr agent start … -- --resume <id>` in the same tab restored the conversation.
- `claude -p --model sonnet` five-word titles in about 2.6 s, good quality.
- `herdr agent prompt` right after `agent start` stalled ("no observed working state"): the first prompt goes in
  Claude's argv instead.

Did not cover: a hook timeout above 3600 s; Codex; many agents at once; an agent hitting a permission prompt (herdr
`blocked`); the transcript's last-message format for the question check; `herdr tab create --env`, `herdr tab rename`
and whether a new tab inherits its workspace's `--env` (the spike made one workspace and used its root pane);
`herdr notification show`.

## 19. Calls made by the session (the owner may overrule)

- The orchestrator has its own `clankerswarm/roles/orchestrator.md`.
- Agents run in the owner's default permission mode unless the role sets `permission_mode`.
- Hooks are delivered per agent with `--settings` (the spike proved it), not installed into `.claude/settings.json`.
- `add-agent` edits `clankerswarm.yaml`, the single source of truth.
- Retirement: highest-numbered idle agents first; busy ones drain.
- A task's topic is its worktree's folder name; the claimer subscribes from its start.
- Every item gets a sub-worktree, read-only ones too.
- No viewer UI in this branch.
- A send from a task worktree or sub-worktree defaults to the task's topic.
- `task remove` exists (refused while items are claimed); task branches are cut from the local `base`.
- A `blocked` agent: herdr notification to the owner plus a direct message to `orchestrator`; the owner answers in
  the tab.
- The branch ships short starter role files (orchestrator, architect, coder, code-reviewer) and a `clankerswarm.yaml`
  for this repo; installed with `uv tool install -e .`; the hooks call the installed command by absolute path
  (written into `claude-settings.json` by `run`).
- The end-to-end test replaces the orchestrator through `CLANKERSWARM_ORCHESTRATOR_CMD` and skips outside herdr.

## 20. The owner's rulings in the brainstorm

- Our own design with swarmchat's concepts; a quick Python prototype; storage one SQLite file in the root's `.cache`.
- Topics with subscriptions; builtins `#topics` (announcements) and `#global`; a worktree topic per worktree; a bare
  send goes to the current worktree's topic.
- Send is the checkpoint (an implicit receive); an idle agent blocks in `receive`, inside the Stop hook.
- Agents never ask a user: instructions plus the Stop and `AskUserQuestion` hooks.
- Agents live in herdr: one workspace per role, one tab per agent; the swarm's size in `clankerswarm.yaml`, role
  instructions in `clankerswarm/roles/`; only the owner hires.
- `clankerswarm run` is the swarm's lifetime: it returns at shutdown; agents stop at their next interaction and resume
  on the next `run` in the same workspaces, tabs and sessions. No `stop` command.
- `clankerswarm.yaml` changes are applied live.
- Work items claimed atomically by role; agent IDs `{role}-{n}` and five-word Sonnet titles.
- Every worker isolated in its own sub-worktree in the task worktree's `.cache`, merging back into the task branch;
  nothing runs in the workspace root.
- Task worktrees under the root's `.cache/clankerswarm/tasks/`.
- The orchestrator does not interact with the swarm unless the owner prompts it.
- Provider independent by design; only Claude built and tested now.
- State and logic in the shared SQLite file, `run` the only long-lived process.
