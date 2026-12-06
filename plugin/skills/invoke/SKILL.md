---
name: invoke
description: "How a Claude session calls another and gets its outcome back through clankerswarm: call, await, return exactly once, ask the lead, mark side effects. Use whenever a skill hands work to a called agent, and in every clankerswarm worker (a session whose first message says it is clankerswarm call <n>)."
---

# invoke

clankerswarm runs **calls**: a fresh Claude session (a **worker**) per call, primed with the called skill, in its own
herdr tab, that does one job and returns one JSON outcome. A worker may call deeper in turn. The owner's own session
is the **lead** of its call tree: it is never a worker, and it talks to the owner. Everything here goes through the
`clankerswarm` command; the engine (started by `clankerswarm design` or the first `call`) launches and resumes the
workers.

Which one you are: a worker's first message begins `You are clankerswarm call <n>`, and its environment carries
`CLANKERSWARM_CALL`. Any other session (the brainstorm's) is a lead.

## Call

```bash
clankerswarm call <skill> --input <name>=<text> --input <name>=@<file> \
                          --context file:<path> --context outcome:<call> [--tier low|medium|max] [--json]
```

- `<skill>` is a specialist of the worktree (`clankerswarm/agents/<skill>/SKILL.md`) or a skill of this plugin
  (`primer`); anything else is refused (exit 4) before anything is written.
- **By reference.** An `--input` is literal text, or `@<file>` read now and frozen into the call. A `--context` names
  what the callee may read for itself: `file:<path>`, `outcome:<call>` (an earlier call's outcome), a link into a
  session log. An `outcome:<call>` of your own tree's lead is inlined into the callee's first message (and its recap
  after a resume or compaction) once that call has closed; one still open reads `not closed yet`, so await it first.
  The callee never sees your conversation: what it needs is in its inputs and context.
- `--tier` overrides the specialist's `agent.toml`; a Haiku-class model is refused. The worker's effort is the
  `effort` of its `agent.toml` (low, medium, high, xhigh, max; absent: Claude Code's default). A root call (from the lead) takes
  the project's budget (`budget_usd`, $20 by default), `--budget <usd>` to change it.
- It prints the call's id (`--json`: `{"call": 42, "root": 7, "depth": 2, "reattached": false}`). The same call
  (skill, inputs, context) made again by the same caller while it is open re-attaches to it: a restarted caller never
  pays twice for, or repeats the side effects of, a child it already started.
- Several calls one after another, then one `await` over them all: they run in parallel.

## Await

```bash
clankerswarm await <call> [<call>…] [--any] [--timeout <s>] [--json]
```

- **A worker** registers its wait and **ends its turn at once**: what it awaits (the outcomes, an answer) comes back
  as its next input, in the same session, or in its resumed session if it ended meanwhile. Never poll, never sleep.
- **The lead** blocks until every awaited call closes (`--any`: the first) or a question for the lead arrives; then it
  prints the closed calls' outcomes and the questions. A question is put to the owner (below) and answered, then the
  lead runs `clankerswarm await` again over the calls still open. `--timeout` returns `Nothing yet` after that many
  seconds; await again.

## Return, exactly once

```bash
clankerswarm return '<json object>'
```

A worker's job ends with one `return` of its outcome, the JSON its skill describes, then its turn ends. The call
closes; a second `return` is refused (exit 4) and changes nothing. A worker whose session ends without returning has
failed (`{"outcome": "failed", "reason": "no return"}`). A worker that cannot do its job returns that, with why:
`{"outcome": "failed", "reason": "<why>"}`.

## Ask the lead

```bash
clankerswarm ask "<question>" --option "<option>: <what it produces>" … [--recommended <n>]
```

A worker never uses `AskUserQuestion` (it is denied: there is no user in a worker's tab). A question that only the
owner can settle goes straight to its tree's lead with `clankerswarm ask`, each option saying what it produces, the
recommended one named by its number; then the worker ends its turn, and the answer is its next input. Ask only what
changes the outcome; everything else is decided and said in the outcome.

**The lead answers** with `clankerswarm answer <question> "<text>"`, which wakes the asker. A question of another
lead's tree is refused.

## Side effects

```bash
clankerswarm effect start <what>    # before: a commit, a push, a recorded decision…
clankerswarm effect done <what>     # after it happened
```

Anything irreversible is marked before and after, `<what>` naming it the same both times (`commit:<subject>`). A
worker resumed after a crash that finds an effect `started` and not `done` does not repeat it blindly: the engine asks
the lead first, and the answer comes in the worker's prompt.

## Bounds

The tree's budget is watched: at 80 % the lead is asked, at 100 % the tree's workers stop and the lead is asked to
raise it or abort. Every loop in a skill has a cap; at the cap the worker asks the lead with the last round's
evidence instead of failing silently.

## Exit codes

0 ok, 1 other error, 2 usage, 3 shut down, 4 refused. `--json` on every verb.
