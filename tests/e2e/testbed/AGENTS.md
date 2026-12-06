# notes: the clankerswarm testbed

A tiny notes app (`app/notes.py`, its tests in `tests/`), its rules in three theme files (`docs/themes/`, rule ids
`R-<THEME>-<n>`), two stories (`docs/stories/`), a decision log (`docs/decision-log.md`), two briefs (`tasks/`) and two
specialists of its own (`clankerswarm/agents/`). The live and live-slow scenarios of clankerswarm's end-to-end tiers
run on a fresh copy of this folder, made a git repository.

The rules win over the stories, the stories over the code. The theme files and the stories are the protected
documents: they change only through a recorded decision.

`faults/<name>/` are fault folders, copied over the testbed before a scenario: `deep-call` (the tests specialist must
call deeper), `doubt` (a brief that contradicts a rule), `budget` (a tree budget the primer blows).

Tests: `python -m pytest tests`.
