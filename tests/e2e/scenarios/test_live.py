"""The live tier (record §10.1): short call trees of real Claude sessions (Sonnet, the `low` tier
of the testbed's `omc/config.yaml`; never Haiku-class), started by the real engine under the
process host in a fresh container, driven by the scripted lead. The run's live total is capped at
$3 (`run.py`): each scenario's tree budget is its share of it.

Verdicts rest on the store (calls, waits, questions, restarts), the transcripts and exit codes,
never on the wording of a reply.
"""

from __future__ import annotations

import json
import os
import time

import pytest
from harness import report
from harness.container import LEAD, PROJECT, Scenario
from harness.owner import ScriptedLead

pytestmark = [pytest.mark.e2e, pytest.mark.e2e_live]

TREE_TIMEOUT = 600
DEFAULT_BUDGET = 0.6
BUDGET_STOP_USD = 0.05
NEVER = "Never `AskUserQuestion`; never `return` twice; never edit a file."


def _skill(name: str, body: str) -> str:
    return (
        f'---\nname: {name}\ndescription: "e2e live skill {name}: a clankerswarm worker."\n'
        f"---\n\n# {name}\n\nA clankerswarm worker. {body.strip()}\n\n{NEVER}\n"
    )


SKILLS = {
    "echo": _skill(
        "echo",
        """
**Inputs:** `word`. Run exactly this one command, with the word of your inputs, then end your turn:

    clankerswarm return '{"word": "<word>"}'
""",
    ),
    "relay": _skill(
        "relay",
        """
**Inputs:** `word`.

1. Call the echo agent with your word: `clankerswarm call echo --input word=<word> --json` (it
   prints the call's id).
2. `clankerswarm await <id>`, then end your turn at once: the call's outcome comes back as your
   next input.
3. With the outcome `{"word": "<w>"}`: `clankerswarm return '{"echo": "<w>"}'`, then end your turn.
""",
    ),
    "fan": _skill(
        "fan",
        """
**Inputs:** `words` (three words, separated by spaces).

1. For each of the three words, one after another and before any await:
   `clankerswarm call echo --input word=<word> --json` (each prints its call's id).
2. One `clankerswarm await <id1> <id2> <id3>` over all three, then end your turn at once: their
   outcomes come back as your next input.
3. `clankerswarm return '{"words": ["<w1>", "<w2>", "<w3>"]}'` with the three outcomes' words,
   then end your turn.
""",
    ),
    "relay-ask": _skill(
        "relay-ask",
        """
**Inputs:** `topic`.

1. `clankerswarm call asker --input topic=<topic> --json` (it prints the call's id).
2. `clankerswarm await <id>`, then end your turn at once: the outcome comes back as your next
   input.
3. With the outcome `{"colour": "<c>"}`: `clankerswarm return '{"colour": "<c>"}'`, then end your
   turn.
""",
    ),
    "asker": _skill(
        "asker",
        """
**Inputs:** `topic`. Ask the lead, then end your turn at once (the answer comes back as your next
input):

    clankerswarm ask "Which colour should the <topic> be?" \\
        --option "red: it is red" --option "blue: it is blue" --recommended 1

With the answer: `clankerswarm return '{"colour": "<red or blue, as answered>"}'`, then end your
turn.
""",
    ),
    "slow-echo": _skill(
        "slow-echo",
        """
**Inputs:** `word`.

1. Run `sleep 45` in Bash, once: if your conversation shows you ran it already, skip this step.
2. `clankerswarm return '{"word": "<word>"}'`, then end your turn.
""",
    ),
}
TOML = 'tier = "low"\neffort = "low"\n'
# SIGKILL the processes started with `--session-id <sid>`, never this script or its `timeout`
KILL = r"""
for p in $(pgrep -f -- "--session-id $1"); do
    case "$(tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null)" in
        timeout*|bash*|pgrep*) ;;
        *) kill -KILL "$p" && echo "$p" ;;
    esac
done
"""


class Live(Scenario):
    TIER = "live"

    def budget(self, cap: float | None = None) -> float:
        share = float(os.environ.get("CSE2E_LIVE_BUDGET") or DEFAULT_BUDGET)
        return min(share, cap) if cap is not None else share

    def project(self, c, *names: str) -> None:
        """The live skills `names` written into the project's agents and committed."""
        for name in names:
            folder = f"{PROJECT}/clankerswarm/agents/{name}"
            c.put(f"{folder}/SKILL.md", SKILLS[name])
            c.put(f"{folder}/agent.toml", TOML)
        c.exec(["git", "add", "--", "clankerswarm/agents"])
        c.exec(["git", "commit", "-q", "-m", "e2e live skills"])

    def spent(self, c) -> None:
        rows = c.query("SELECT IFNULL(SUM(cost_usd), 0) AS usd FROM usage")
        report.record_cost(c.artifacts, rows[0]["usd"] if rows else 0.0)

    def tree(self, c, root: int) -> list[dict]:
        return c.query("SELECT * FROM calls WHERE root = ? ORDER BY id", [root])

    def test_L1_call_calls_a_child_and_gets_its_outcome(self):
        """A root call (`relay`) calls a child (`echo`), awaits it, and returns the child's
        outcome: the root closes with the word the child returned, the child's parent is the
        root at depth 2.

        What it does not prove: a fan-out, a question or a crash (L2 to L4), nor herdr tabs
        (the process host runs the workers)."""
        with self.container() as c:
            self.project(c, "echo", "relay")
            lead = ScriptedLead([(r".", "Go on.")])
            root = lead.call(c, "relay", {"word": "kestrel"}, budget=self.budget())
            try:
                done = lead.drive(c, [root], timeout=TREE_TIMEOUT)
            finally:
                self.spent(c)
            self.assertEqual(done[root], {"echo": "kestrel"})
            calls = self.tree(c, root)
            self.assertEqual(
                [(r["skill"], r["depth"], r["status"]) for r in calls],
                [("relay", 1, "closed"), ("echo", 2, "closed")],
            )
            self.assertEqual(calls[1]["parent"], root)
            self.assertEqual(json.loads(calls[1]["outcome"]), {"word": "kestrel"})

    def test_L2_three_calls_fanned_out_and_awaited_at_once(self):
        """`fan` calls three children before any await and awaits them in one wait: three
        children, all opened before the first closed, one wait of the parent on all three, and
        the parent's outcome holds the three words.

        What it does not prove: that the three ran at the same moment (they are started by one
        engine tick after another), nor fan-outs deeper than one level."""
        with self.container() as c:
            self.project(c, "echo", "fan")
            lead = ScriptedLead([(r".", "Go on.")])
            root = lead.call(c, "fan", {"words": "alder birch cedar"}, budget=self.budget())
            try:
                done = lead.drive(c, [root], timeout=TREE_TIMEOUT)
            finally:
                self.spent(c)
            self.assertEqual(sorted(done[root].get("words") or []), ["alder", "birch", "cedar"])
            children = [r for r in self.tree(c, root) if r["parent"] == root]
            self.assertEqual(len(children), 3)
            first_closed = min(r["closed_at"] for r in children)
            self.assertTrue(all(r["created_at"] <= first_closed for r in children))
            waits = c.query("SELECT on_calls FROM waits WHERE waiter = ?", [root])
            ids = sorted(r["id"] for r in children)
            self.assertIn(ids, [sorted(json.loads(w["on_calls"])) for w in waits])

    def test_L3_question_from_depth_2_answered_by_the_lead(self):
        """A depth-2 worker (`asker`) asks; the question reaches the scripted lead, whose answer
        (`blue`, not the recommended red) wakes the asker; its outcome carries the answer up to
        the root.

        What it does not prove: a question to the owner (the lead here is scripted), nor two
        leads in one project (Task 2's test)."""
        with self.container() as c:
            self.project(c, "relay-ask", "asker")
            lead = ScriptedLead([(r"colou?r", "blue"), (r".", "Go on.")])
            root = lead.call(c, "relay-ask", {"topic": "e2e badge"}, budget=self.budget())
            try:
                done = lead.drive(c, [root], timeout=TREE_TIMEOUT)
            finally:
                self.spent(c)
            self.assertEqual(done[root], {"colour": "blue"})
            asked = c.query(
                "SELECT q.*, c.depth FROM questions q JOIN calls c ON c.id = q.asker "
                "WHERE q.kind = 'ask' AND q.root = ?",
                [root],
            )
            self.assertEqual(len(asked), 1)
            self.assertEqual(
                (asked[0]["depth"], asked[0]["answered"], asked[0]["lead"]), (2, 1, LEAD)
            )
            self.assertEqual(asked[0]["answer"], "blue")

    def test_L4_worker_killed_mid_turn_resumed_on_its_conversation(self):
        """A worker killed (SIGKILL) during its `sleep` is resumed by the engine on its own
        session (`--resume`, the same session id): the call counts a restart, its session file is
        the one it started with, and it returns.

        What it does not prove: a kill at another point of a turn (the chaos runs cover the
        points), nor a crash loop (the watchdog's rule, Task 4)."""
        with self.container() as c:
            self.project(c, "slow-echo")
            lead = ScriptedLead([(r".", "Go on.")])
            root = lead.call(c, "slow-echo", {"word": "rowan"}, budget=self.budget())
            try:
                sid = self._kill_in_sleep(c, root)
                done = lead.drive(c, [root], timeout=TREE_TIMEOUT)
            finally:
                self.spent(c)
            self.assertEqual(done[root], {"word": "rowan"})
            row = self.tree(c, root)[0]
            self.assertEqual(row["session_id"], sid)
            self.assertGreaterEqual(row["restarts"], 1)
            files = c.exec(["find", "/home/tester/.claude/projects", "-name", "*.jsonl"]).out
            self.assertEqual(len([f for f in files.split() if f.endswith(f"/{sid}.jsonl")]), 1)
            self.assertIn(
                "clankerswarm return",
                c.exec(
                    ["bash", "-c", 'cat /home/tester/.claude/projects/*/"$1".jsonl', "_", sid]
                ).out,
            )

    def _kill_in_sleep(self, c, call_id: int, timeout: float = 300) -> str:
        """Wait until the call's worker runs its `sleep 45`, kill its claude process; the
        session id."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            rows = c.query("SELECT session_id, status FROM calls WHERE id = ?", [call_id])
            sid = rows[0]["session_id"] if rows else None
            if sid and c.exec(["pgrep", "-f", "^sleep 45$"], check=False).ok:
                killed = c.exec(["bash", "-c", KILL, "_", sid], check=False).out.split()
                self.assertTrue(killed, "no claude process of the session to kill")
                report.write_redacted(c.artifacts / "killed.txt", f"{sid} {killed}\n")
                return sid
            time.sleep(2)
        raise AssertionError(f"call {call_id} never reached its sleep in {timeout} s")

    def test_L5_budget_stop(self):
        """A tree whose budget ($0.05) the fan-out passes is stopped: the lead is asked about the
        budget, every call of the tree is closed, none started after the stop, and the root's
        outcome is the failure.

        What it does not prove: the exact overshoot (a turn in flight finishes its request), nor
        a raised budget's new tree (the lead aborts)."""
        with self.container() as c:
            self.project(c, "echo", "fan")
            lead = ScriptedLead(
                [
                    (r"whole budget", "Abort: the tree stays stopped, its outcome the failure"),
                    (r"failed: ", "Go on without it: its caller gets the failure as its outcome"),
                    (r".", "Go on."),
                ]
            )
            root = lead.call(
                c, "fan", {"words": "fir larch spruce"}, budget=self.budget(BUDGET_STOP_USD)
            )
            try:
                done = lead.drive(c, [root], timeout=TREE_TIMEOUT)
            finally:
                self.spent(c)
            self.assertEqual(done[root].get("outcome"), "failed")
            stops = c.query("SELECT * FROM questions WHERE kind = 'budget' AND root = ?", [root])
            self.assertEqual(len(stops), 1)
            calls = self.tree(c, root)
            self.assertTrue(all(r["status"] == "closed" for r in calls))
            late = [
                r["id"]
                for r in calls
                if r["started_at"] and r["started_at"] > stops[0]["created_at"]
            ]
            self.assertEqual(late, [])
