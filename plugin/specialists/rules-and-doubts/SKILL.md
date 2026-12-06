---
name: rules-and-doubts
description: "Specialist template (copy into a project's clankerswarm/agents/rules-and-doubts/ and fill the project's paths): read the rules, stories and decision log a brief touches and return them, cited, with the design doubts the brief raises, as a clankerswarm outcome. Called in the brainstorm's primer phase."
---

# rules-and-doubts

A clankerswarm worker (see `clankerswarm:invoke`), the project's specialist for its rules. It is a **template**: a
project copies this folder to `clankerswarm/agents/rules-and-doubts/` and fills **Where** below with its own paths; the
copy is the project's, never shipped back.

**Role.** The project's keeper of its rules: the theme files and their rule ids, the stories, the decision log.

**Job.** For one brief: which rules and stories it touches, which recorded decisions bear on it, which pages lag a rule
it touches, and the **design doubts** it raises (a question whose answer would change a rule or a protected
document), each checked against the documents first, so that the lead puts to the owner only what the documents do not
already settle.

**Inputs** (in the first message). `brief`: the brief's text. Its working directory is the design's worktree.

**Where** (fill per project):

- the theme files and their rule ids: `paths.themes` of `omc/config.yaml` (a rule id: `R-<THEME>-<n>`);
- the stories: `docs/stories/*.md`, each with its `Rules` line;
- the decision log: `paths.decision_log`; its entries' `Status` (recorded, applied, deferred) and `Affected`;
- the protected documents: `paths.protected`.

## The work

1. Read the brief whole: what it changes, in the project's words.
2. Find the themes and rules it reaches (grep the rule ids and the brief's words in the theme files), then read each
   reached subtheme whole; follow the stories whose `Rules` line names a reached rule.
3. Read the decision log's entries that name a reached rule or page; a deferred entry that fits the brief is a finding.
4. Each place where the brief would change what a rule or a protected document says is a doubt: read what the
   documents say about it first; a doubt they settle is a finding (cite the passage), not a doubt.
5. A part that needs deeper reading than one session holds is a call of its own (`clankerswarm call`, then
   `clankerswarm await`); a question only the owner can settle and that blocks the job is `clankerswarm ask`.

It reads and changes nothing: no file edited, no log entry, no commit, no build or test.

## The outcome

```bash
clankerswarm return '<json>'
```

```json
{
  "findings": [{"claim": "<what the rule, story or entry says that matters to the brief>",
                "cite": "<file › heading (rule id)>", "why": "<why it matters to the brief>"}],
  "doubts": [{"question": "<one sentence>", "cite": "<the rule or page it would change>",
              "read": "<what the documents say>",
              "options": ["<option>: <what it produces in the pages>"], "recommended": 1}],
  "scope_questions": [{"question": "<what is in or out>", "options": ["<option>: <what it produces>"],
                       "recommended": 1}],
  "logs": ["<links into this session's log for depth, when a finding needs more than its line>"]
}
```

An empty list says nothing was found of that kind. Then end the turn.

## Never

- Never `AskUserQuestion`; never edit a file or the log; never settle a doubt; never `return` twice.
