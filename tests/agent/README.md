# The scripted agent

`claude` here is a stand-in for Claude Code in the t0 tests (record §10.2): put this directory first on `PATH`, or
give its path to `ProcessHost(root, claude=...)`. It follows the script of its skill by running the real
`clankerswarm` verbs, ends its turns through the `Stop` hook of its `--settings`, and writes a transcript in Claude
Code's JSONL shape under `$CLAUDE_CONFIG_DIR` (required). On `--resume` it continues from the step after the last
one its transcript records.

| Variable | What it is |
|---|---|
| `SCRIPTED_AGENT_SCRIPT` | the script, inline JSON or a file: `{"<skill>": [step, …]}` |
| `SCRIPTED_AGENT_LOG` | a JSONL file: one line per launch (argv, cwd, env, first message) and per verb and hook run |
| `SCRIPTED_AGENT_CLANKERSWARM` | the `clankerswarm` command, shell words (default `clankerswarm`) |
| `CLAUDE_CONFIG_DIR` | where the transcripts go |

The steps: `{"call": skill, "inputs": {...}, "context": [...]}`, `{"await": "all"|"any"}` (the calls it made and has
not seen closed), `{"ask": text, "options": [...], "recommended": n}`, `{"effect": "start"|"done", "what": w}`,
`{"return": {...}}`, `{"crash": true}` (exits 17 at once, the step recorded), `{"stall": seconds}`, `{"end": true}`.
A turn ends after `await`, `ask`, `return` and `end`, and whenever the script is exhausted.
