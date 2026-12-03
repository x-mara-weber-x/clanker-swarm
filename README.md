# clankerswarm

A swarm of Claude Code agents in herdr, coordinated through topics, an atomic work-item queue and
per-agent git worktrees. All state lives in one SQLite file, `<root>/.cache/clankerswarm/swarm.sqlite`; the root is
the repository's primary checkout. A quick Python prototype; the design is
`docs/superpowers/specs/2026-12-02-own-swarmchat-implementation-design.md`.

## Install

```bash
uv tool install -e .
```

Needs Python ≥ 3.11 and the Claude Code CLI; herdr ≥ 0.9.5 only for `run --host herdr`. The messaging commands work
without herdr. `bench` needs the extra, `uv pip install 'clankerswarm[bench]'` (Python ≥ 3.12), and Docker.

## Commands

```text
clankerswarm run [--host herdr|process]
clankerswarm add-agent --role <role>
clankerswarm send [--topic T | --global | --to M] [--reply-to ID] "text"
clankerswarm receive [--timeout S]
clankerswarm topic create <name> --summary "…" | topic list
clankerswarm subscribe <topic> [--from-start] | unsubscribe <topic>
clankerswarm task add "<description>" [--slug S] | task list | task remove ID | task done ID
clankerswarm item add --task ID --role R "<text>" | item done ID "<summary>" | item release ID "<why>" | item list [--task ID]
clankerswarm stats [--task N] [--json]
clankerswarm bench run [--tasks lite|all|<id>…] [--baseline] [--max-cost USD] [--max-minutes N] [--jobs N]
clankerswarm bench compare
clankerswarm whoami                      the resolved member and source metadata
clankerswarm hook stop | hook ask        the Claude hooks (stdin JSON)
--json on every command that prints a result (`run` prints none; the hooks always print JSON)
```

Exit codes: 0 ok, 1 anything else, 2 usage, 3 the swarm is shut down, 4 refused.

## Run

`clankerswarm run`, from the root in a herdr pane, is the swarm's whole lifetime. It reads `clankerswarm.yaml` (the
roles and their counts; each role's instructions in `clankerswarm/roles/<role>.md`), gives every role a herdr
workspace and every agent (`coder-1`, `coder-2`, …) a tab running its own Claude session with the swarm's hooks, then
runs your orchestrator session (`clankerswarm/roles/orchestrator.md`) in the current terminal. While it runs, edits
to `clankerswarm.yaml` are applied live: agents are hired, or retired highest number first, idle ones before busy
ones. When the orchestrator exits the swarm is shut down: agents keep their tabs and sessions and wait, and the next
`run` resumes the same agents. The orchestrator acts on the swarm only when you ask it to.

## Tasks

`clankerswarm task add "<description>"` makes a task: its own worktree under `<root>/.cache/clankerswarm/tasks/`, on
a branch `swarm/<slug>-<id>` cut from the local base branch, and its own topic `#<slug>-<id>`, where the agents working
on it talk. Nothing of the swarm runs in the root's working tree. Merging a finished task branch into the base branch,
and pushing it, is yours; `clankerswarm task remove <id>` then removes its worktree and branch.

## Work items

`clankerswarm item add --task <id> --role <role> "<text>"` queues a work item for a role. An idle agent of that role
claims the oldest one atomically at its next checkpoint (any `send`, or between its turns), gets its own sub-worktree
inside the task's worktree, and works there. `clankerswarm item done <id> "<summary>"` fast-forwards the task branch
to the item's branch once the agent has merged the task branch in, removes the sub-worktree and posts the summary to
the task's topic; `item release` gives the item back to the queue.

## Hosts

`run` starts the agents through a host. `herdr` (the default inside a herdr pane, `TERM_PROGRAM=herdr`) gives every
role a workspace and every agent a tab. `process` (the default elsewhere) runs each agent as a plain `claude -p`
subprocess, its output in `.cache/clankerswarm/log/<agent>.jsonl` and `<agent>.err`; your orchestrator runs in the
foreground. `--host herdr|process` overrides the choice; `--host herdr` outside herdr, or without `herdr` on PATH, is
refused. When `run` exits, process-host agents are stopped; the next `run` resumes their sessions.

## Stats and telemetry

`run` receives every agent's OpenTelemetry events (OTLP/HTTP JSON on `127.0.0.1`) and stores the `api_request` and
`tool_result` events in the `usage` table: tokens, cost (API-equivalent `cost_usd`), request and tool time, each
joined to the member, role, task and item. No personal fields (email, account or organization ids) are stored.
`clankerswarm stats [--task N]` prints the totals by task, item, role and member; `--json` prints them as JSON.
Events sent while no `run` is up are lost.

## Bench

`clankerswarm bench run` scores the swarm on FeatureBench's seaborn tasks (dataset `LiberCoders/FeatureBench` v1.1,
split `fast`), each in its own container from a layer over the one seaborn image (built when missing; the image is
pulled once if missing, 10.4 GB). Your `~/.claude/.credentials.json` is copied in (never mounted), so the run spends
your subscription's quota. `--tasks lite` (default) runs 3 tasks, `--tasks all` the 9, or name ids. Each task is
capped by `--max-cost` (default $15 API-equivalent) and `--max-minutes` (default 45): a capped task stops and is
scored as it stands, so a default run costs at most about $45. `--baseline` runs one plain `claude -p` per task
instead of the swarm, under the same caps. `--jobs N` (default 1) runs tasks in parallel. Progress is printed live;
the scores come from FeatureBench's own evaluator, and the run writes `bench/results/<date>-<sha>.json` (commit it
when you want the data point). `clankerswarm bench compare` prints one row per results file and the newest baseline
per task and model.
