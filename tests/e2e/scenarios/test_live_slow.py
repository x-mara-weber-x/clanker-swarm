"""The live slow tier (record §10.1), by hand (`just e2e-slow`): the brainstorm, the lead's skill,
on the testbed with a scripted owner (regex replies, then a Sonnet persona with no tools outside
the project). Not under the live tier's $3 cap; its cost is in the summary."""

from __future__ import annotations

import re

import pytest
from harness.container import PROJECT, Scenario
from harness.owner import Owner

pytestmark = [pytest.mark.e2e, pytest.mark.e2e_live]

BRANCH = "feature/add-tags"
BRIEF = "tasks/add-tags.md"
DONE = r"design doc is committed"
PERSONA = (
    "You are the owner of a tiny notes app, brainstorming the brief `tasks/add-tags.md` (tags on "
    "notes) with your agent. You want the smallest change that does what the brief says. Take "
    "the agent's recommended option whenever it names one; approve a design that keeps to the "
    "brief; never ask for more scope; never type /design."
)
SCRIPT = [
    (
        r"approve|look right|go ahead and (write|commit)|shall I (write|commit)",
        "Approved: write and commit the design doc.",
    ),
    (r"recommended", "Take the recommended option."),
]


class Brainstorm(Scenario):
    TIER = "live"
    SLOW = True

    def test_S1_brainstorm_fans_out_the_primer_and_commits_the_design_doc(self):
        """`/clankerswarm:brainstorm` on the testbed's `tasks/add-tags.md`: the primer calls
        every `phase = "primer"` specialist and the general primer, all before any closes; each of
        their outcomes reaches the lead through its `clankerswarm await`; the owner is put at least
        one question and answers it, and every question of the tree is answered; the design doc is
        committed on the branch; `/design` is never started.

        What it does not prove: the quality of the findings or of the design (no judge model),
        herdr's tabs (the lead runs headless, its workers under the process host), nor
        `clankerswarm design`'s own branch and tab steps (Task 6's tests)."""
        with self.container() as c:
            c.exec(["git", "switch", "-q", "-c", BRANCH])
            c.exec(["bash", "-c", f"mkdir -p .cache/omc && cp {BRIEF} .cache/omc/brief.md"])
            conv = Owner(SCRIPT, PERSONA, done_re=DONE).run(
                c, f"/clankerswarm:brainstorm {BRIEF}", max_turns=30
            )
            self.assertTrue(conv.done, f"stopped: {conv.stopped}")

            roots = c.query("SELECT * FROM calls WHERE parent IS NULL ORDER BY id")
            skills = {r["skill"] for r in roots}
            primers = set(
                c.exec(
                    [
                        "bash",
                        "-c",
                        "grep -l '^phase = \"primer\"' clankerswarm/agents/*/agent.toml "
                        "| xargs -n1 dirname | xargs -n1 basename",
                    ]
                ).out.split()
            )
            self.assertTrue(primers)
            self.assertLessEqual(primers | {"primer"}, skills)
            fanned = [r for r in roots if r["skill"] in primers | {"primer"}]
            self.assertTrue(all(r["status"] == "closed" for r in fanned))
            first_closed = min(r["closed_at"] for r in fanned)
            self.assertTrue(
                all(r["created_at"] <= first_closed for r in fanned),
                "the primer's calls were not all made before one closed",
            )

            awaited = [
                call.result
                for call in conv.transcript.calls
                if call.tool == "Bash"
                and not call.sidechain
                and "clankerswarm await" in str(call.input.get("command", ""))
            ]
            for r in fanned:
                got = re.compile(rf'"call":\s*{r["id"]}\b|Call {r["id"]} closed')
                self.assertTrue(
                    any(got.search(text) for text in awaited),
                    f"the outcome of call {r['id']} ({r['skill']}) never reached the lead's await",
                )

            self.assertTrue(conv.replies, "the lead put no question to the owner")
            asked = c.query("SELECT id, answered FROM questions WHERE kind = 'ask'")
            self.assertTrue(
                all(q["answered"] for q in asked),
                f"questions of the tree left unanswered: {[q['id'] for q in asked]}",
            )

            docs = c.exec(["git", "ls-files", "docs/specs/*-add-tags-design.md"]).out.split()
            self.assertEqual(len(docs), 1, "no committed design doc for add-tags")
            self.assertEqual(c.exec(["git", "status", "--porcelain", "--", *docs]).out, "")

            started = [
                call
                for call in conv.transcript.calls
                if call.tool == "Skill"
                and "design" in str(call.input.get("skill", ""))
                and "brainstorm" not in str(call.input.get("skill", ""))
            ]
            self.assertEqual(started, [], "the lead started /design")
            self.assertFalse(c.exists(f"{PROJECT}/docs/plans"))
