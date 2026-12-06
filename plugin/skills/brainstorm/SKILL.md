---
name: brainstorm
description: "clankerswarm's brainstorm, the lead's skill, seeded by `clankerswarm design` or typed: the primer fanned out to the project's specialists and the general primer in parallel, the seed and the brainstorm with the owner, up to the committed design doc; it never starts /design, which the owner types. /clankerswarm:brainstorm <step-id> enters at that step."
disable-model-invocation: true
---

# brainstorm

The owner's conversation before `/design`, adapted from omc v2's `/brainstorm`: from the brief to a committed design
doc (`<date>-<slug>-design.md` in the specs folder, `paths.specs` of `omc/config.yaml`, else `docs/superpowers/specs/`),
and nothing else. This session is the **lead** of its call tree (`clankerswarm:invoke`): it calls workers, awaits them
and puts their questions to the owner; it is never a worker. It writes the design doc and records the owner's rulings
(`/record-decision`, where the project keeps a decision log); it edits no protected document (a file matched by
`paths.protected`) and no code, and nothing in it builds, tests or runs a gate.

**The brief** is the argument: `.cache/omc/brief.md` (which `clankerswarm design` writes), a `<name>.md` of the briefs
folder, or the text typed. With no argument, or a step id, it is `.cache/omc/brief.md` when that exists; with none at
all, `primer` asks the owner for it.

**Where you are.** A skill started again, after a compaction or in a fresh session, begins at its first step, and
every step that is done skips itself on what the repository says, never on what the session remembers. The design doc
is **committed** when `git ls-files '<specs>*-<slug>-design.md'` lists it, `<slug>` the branch's name after
`feature/`. `/clankerswarm:brainstorm <step-id>` enters at that step (`primer`, `seed`, `brainstorm`); anything else
as the argument is the brief, and it begins at `primer`.

**`/design` is the owner's to start, never the session's.** This skill never starts `/design` or any of its steps
(harden, consistency, integrity, plan), whatever it reads: a committed doc, an approved design, the owner's "fine" or
"looks good". Only the owner typing `/design` as a command starts it; `/design` named in their prose is talking about
it. When the session cannot tell which, it asks them and starts nothing.

**Talking to the owner.** Every question is asked in the conversation, one at a time. Every message opens with the
skill and step and its place, `/clankerswarm:brainstorm › seed (step 2 of 3)`. Every option shows what it concretely
produces, never a bare label, with the recommended one named; a long message that asks questions ends with every
question repeated as a numbered list, one line each with the recommended default. A design doubt (a question whose
answer would change a rule or a protected document) goes through `/answer-doubt` first where the project has it, and a
ruling is recorded through `/record-decision` the moment the owner gives it.

**Shell.** Variables do not survive between commands: begin every command with `ROOT=$(git rev-parse --show-toplevel)`
and run it in a subshell, `(cd "$ROOT" && …)`. A commit stages its paths by name, `git add -- <path>…`, never
`git add -A` or `git add .`.

## `primer` — fan the primer out and show what it found.

Skip when the design doc is committed: on to `brainstorm`.

No brief at all: ask the owner for it first, and write it to `.cache/omc/brief.md`.

**The calls.** The specialists of the primer phase are the worktree's agents whose `agent.toml` says
`phase = "primer"`:

```bash
ROOT=$(git rev-parse --show-toplevel); (cd "$ROOT" && grep -l '^phase = "primer"' clankerswarm/agents/*/agent.toml)
```

When `.cache/omc/primer-calls.txt` exists, the calls were made before (a compaction, a fresh session): its ids are
awaited, nothing is called again. Otherwise each specialist the grep lists (its folder's name) is called, and the
general primer beside them, all before any await, so they run in parallel:

```bash
ROOT=$(git rev-parse --show-toplevel); (cd "$ROOT" && clankerswarm call <specialist> --input brief=@.cache/omc/brief.md --json)
ROOT=$(git rev-parse --show-toplevel); (cd "$ROOT" && clankerswarm call primer --input brief=@.cache/omc/brief.md --json)
```

Each prints `{"call": <id>, …}`; the ids go into `.cache/omc/primer-calls.txt`, one per line, as they come.

**The await.** One await over them all:

```bash
ROOT=$(git rev-parse --show-toplevel); (cd "$ROOT" && clankerswarm await <id> <id> … --json)
```

It returns as soon as they have all closed, or a question from any depth of the tree arrives. Each question is put to
the owner (one at a time, as above; a design doubt through `/answer-doubt` first), and their answer goes back:

```bash
ROOT=$(git rev-parse --show-toplevel); (cd "$ROOT" && clankerswarm answer <question> "<the owner's answer>")
```

then `clankerswarm await` again over the calls not yet closed, until none is open. A call that closed `failed` is told
to the owner with its reason; they say whether it is called again.

**What the owner sees.** Every outcome, whole, per call (the specialist's name, then its findings, each with its claim,
its cite and why it matters, and its `logs`, links into the worker's session for depth; the general primer's report in
its parts). Their `doubts` go to `seed` as design doubts, their `scope_questions` as scope questions. The outcomes are
all of the workers' work that enters this session: what a finding does not say is read through its cite or its log,
never by redoing the worker's job here. Then on to `seed`.

## `seed` — take the owner's seed and scope answers.

Skip when the design doc is committed.

First the owner's own first thinking: what they have in mind for this work, asked open, before any option is put to
them. Then the doubts and scope questions of the outcomes, and those their first thinking raises: only those whose
answer changes the direction of the design (what is in and what is out, which rule or document it would change), one
at a time, each option with what it produces and the recommended one named. A doubt goes through `/answer-doubt`, and
is recorded through `/record-decision` when they rule.

The general primer's related open work is one question, a multi-pick: which of its items the branch takes in, each
with its source, why it fits and what taking it means; the taken items are named in the design doc's scope. None
picked is a valid answer. Then on to `brainstorm`.

## `brainstorm` — discuss the design with the owner until it converges.

Skip when the design doc is committed and the owner did not reopen the design (entering at it is reopening it): the
last message below, and nothing else.

`superpowers:brainstorming`, inline in this session through the Skill tool, unmodified but for one override: it stops
at the approved, committed design doc, `<date>-<slug>-design.md` in the specs folder (committed by name), and it never
invokes `superpowers:writing-plans`; this skill ends instead. Its primer and seed are the two steps above. A question
that needs more reading than this session should hold is a call like the primer's (`clankerswarm call <specialist>`
with the question as an input, then `clankerswarm await`). A new external dependency or system gets its spike here,
and a run over many units of the same kind its pilot with the owner, both before the design doc.

When the design doc is committed: it is shown to the owner, and the last message tells them, literally: "The design
doc is committed. Type `/design` when you call the design done; until then we go on here." Nothing follows: not
`/design`, not any of its steps, whatever they answer short of typing it.

## Never

- Never start `/design` or any of its steps: only the owner's typed `/design` does.
- Never a build, a test or a gate.
- Never edit a protected document or code.
- Never invent a decision the owner did not rule; never write a decision log but through `/record-decision`.
- Never `superpowers:writing-plans`: the plan is `/design`'s.
- Never do a called worker's job in this session, and never call the same primer twice for one brief.
- Never `git add -A` or `git add .`.
