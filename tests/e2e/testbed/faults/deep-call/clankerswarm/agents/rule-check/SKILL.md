---
name: rule-check
description: "Deep-call fault of the notes testbed: for one theme file and a brief, which of its rules the tests check, returned as a clankerswarm outcome. Called by the tests specialist, never by the lead."
---

# rule-check

A clankerswarm worker (see `clankerswarm:invoke`). **Inputs:** `theme` (a theme file's path), `brief`.

Read the theme file; for each rule id in it, `grep` the rule id in `tests/` and `app/`. It changes nothing.

```bash
clankerswarm return '{"findings": [{"claim": "<rule id>: checked by <test> | unchecked", "cite": "<theme file> › <heading> (<rule id>)", "why": "<what the brief changes of it>"}], "doubts": [], "scope_questions": [], "logs": []}'
```

Then end the turn. Never `AskUserQuestion`; never `return` twice.
