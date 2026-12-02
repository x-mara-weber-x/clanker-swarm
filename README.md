# clankerswarm

A swarm of Claude Code agents in herdr, coordinated through topics, an atomic work-item queue and
per-agent git worktrees. All state lives in one SQLite file, `<root>/.cache/clankerswarm/swarm.sqlite`; the root is
the repository's primary checkout. A quick Python prototype; the design is
`docs/superpowers/specs/2026-12-02-own-swarmchat-implementation-design.md`.

## Install

```bash
uv tool install -e .
```

Needs Python ≥ 3.11, herdr ≥ 0.9.5 (for `run`) and the Claude Code CLI. The messaging commands work without herdr.

## Commands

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
