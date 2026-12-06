"""The six invariants of record §10.3, read from the store once a chaos run settled.

`check(conn)` returns one message per break (empty: all hold). What each reads:

1. every call closed, its outcome a JSON object, a failure with its reason; no open call below a
   closed one;
2. no two calls of one parent with one key open at once (their lives, `created_at` to
   `closed_at`, never overlap);
3. no side effect ran twice (the run's count of its runs); every question about a side effect
   left started answered, and the call's worker never restarted between the question and its
   answer; a call restarted with an effect still `started` was asked about it;
4. a delivered question was answered, no question delivered by two waits; every answer (an
   `ask`'s, an `effect` question's) of a call that returned (not failed) reached its worker,
   and was handed over (a Stop hook's reason, a resume prompt) once;
5. after the moment a tree's spending reached its budget, each of its calls ends at most one turn
   (one usage event): the turn in flight;
6. every failed call has a lead's question (`failed` or `budget`) about it or a call above it,
   and every crash loop its own `failed` question.

The store keeps the last state of each row, not its history: what it cannot show, the run
records in a `Seen` (what reached each worker, how often each side effect ran) and `check` reads
it there. Without a `Seen`, those parts of 3 and 4 are not checked.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field

# What the engine's resume prompt starts with when it carries the lead's answer about a side
# effect (`bounds.effect_answer`).
EFFECT_ANSWER = "Your session ended after you started the side effect"


@dataclass
class Seen:
    """What a run saw beside the store.

    `inputs`: per call, each text that reached its workers, as `(channel, text)`: `prompt` (a
    launch's or a resume's first message), `stop` (a Stop hook's block reason), `session_start`
    (the SessionStart hook's added context). `effect_runs`: per `(call, what)`, how often the side
    effect ran (its `started` mark accepted: the worker does it then).
    """

    inputs: dict[int, list[tuple[str, str]]] = field(default_factory=dict)
    effect_runs: dict[tuple[int, str], int] = field(default_factory=dict)


def _calls(conn: sqlite3.Connection) -> dict[int, sqlite3.Row]:
    return {row["id"]: row for row in conn.execute("SELECT * FROM calls ORDER BY id")}


def _above(calls: dict[int, sqlite3.Row], call_id: int) -> list[int]:
    out, parent = [], calls[call_id]["parent"]
    while parent is not None:
        out.append(parent)
        parent = calls[parent]["parent"]
    return out


def _all_closed(conn, calls) -> list[str]:
    breaks = []
    for call_id, row in calls.items():
        if row["status"] != "closed":
            breaks.append(f"1: call {call_id} ({row['skill']}) is {row['status']}, not closed")
            continue
        try:
            outcome = json.loads(row["outcome"] or "")
        except ValueError:
            outcome = None
        if not isinstance(outcome, dict):
            breaks.append(f"1: call {call_id} closed without an outcome object")
            continue
        if outcome.get("outcome") == "failed" and not (outcome.get("reason") or row["reason"]):
            breaks.append(f"1: call {call_id} failed without a reason")
    for call_id, row in calls.items():
        for above in _above(calls, call_id):
            if row["status"] != "closed" and calls[above]["status"] == "closed":
                breaks.append(f"1: call {call_id} is open below closed call {above}")
    return breaks


def _no_duplicate_child(conn, calls) -> list[str]:
    breaks = []
    rows = list(calls.values())
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            if (a["parent"], a["lead"], a["key"]) != (b["parent"], b["lead"], b["key"]):
                continue
            a_end, b_end = a["closed_at"] or "~", b["closed_at"] or "~"
            if a["created_at"] < b_end and b["created_at"] < a_end:
                breaks.append(
                    f"2: calls {a['id']} and {b['id']} ({a['skill']}) of one parent were open at "
                    "once with one key"
                )
    return breaks


def _no_effect_twice(conn, calls, seen: Seen | None) -> list[str]:
    breaks = []
    for (call_id, what), n in sorted((seen.effect_runs if seen else {}).items()):
        if n > 1:
            breaks.append(f"3: effect {what} of call {call_id} ran {n} times")
    asked = conn.execute(
        "SELECT alerts.call, questions.* FROM alerts JOIN questions"
        " ON questions.id = alerts.question WHERE alerts.rule = 'effect'"
    ).fetchall()
    for q in asked:
        if not q["answered"]:
            breaks.append(f"3: effect question {q['id']} of call {q['call']} never answered")
            continue
        early = conn.execute(
            "SELECT at FROM restarts WHERE call = ? AND at >= ? AND at < ?",
            (q["call"], q["created_at"], q["answered_at"]),
        ).fetchone()
        if early is not None:
            breaks.append(
                f"3: call {q['call']} restarted at {early['at']} before its effect question "
                f"{q['id']} was answered"
            )
    for effect in conn.execute("SELECT * FROM effects WHERE state = 'started'"):
        restart = conn.execute(
            "SELECT at FROM restarts WHERE call = ? AND at > ? ORDER BY at LIMIT 1",
            (effect["call"], effect["at"]),
        ).fetchone()
        if restart is None:
            continue
        if not any(q["call"] == effect["call"] and q["answered"] and
                   q["answered_at"] <= restart["at"] for q in asked):
            breaks.append(
                f"3: call {effect['call']} restarted with effect {effect['what']} started and "
                "not done, nobody asked"
            )
    return breaks


def _returned(row: sqlite3.Row) -> bool:
    if row["status"] != "closed" or not row["outcome"]:
        return False
    return json.loads(row["outcome"]).get("outcome") != "failed"


def _reached(conn, calls, seen: Seen) -> list[str]:
    """Each answer of a call that returned reached its worker, handed over once."""
    breaks = []
    effect_answered: dict[int, int] = {}
    for q in conn.execute(
        "SELECT * FROM questions WHERE answered = 1 AND kind IN ('ask', 'effect') ORDER BY id"
    ):
        asker = calls[q["asker"]]
        if not _returned(asker):
            continue
        if q["kind"] == "effect":
            effect_answered[asker["id"]] = effect_answered.get(asker["id"], 0) + 1
            continue
        handed = re.compile(rf"^Question {q['id']} \(.*\) answered: ", re.M)
        recap = re.compile(rf"^- question {q['id']} \(.*\): answered: ", re.M)
        inputs = seen.inputs.get(asker["id"], [])
        n = sum(len(handed.findall(text)) for channel, text in inputs
                if channel in ("prompt", "stop"))
        recaps = sum(len(recap.findall(text)) for channel, text in inputs
                     if channel == "session_start")
        if n + recaps == 0:
            breaks.append(
                f"4: call {asker['id']} returned without the answer to question {q['id']} "
                "reaching it"
            )
        if n > 1:
            breaks.append(
                f"4: the answer to question {q['id']} was handed to call {asker['id']} {n} times"
            )
    for call_id, answered in sorted(effect_answered.items()):
        n = sum(text.count(EFFECT_ANSWER) for channel, text in seen.inputs.get(call_id, [])
                if channel == "prompt")
        if n < answered:
            breaks.append(
                f"4: call {call_id} returned without the answer about its side effect reaching it"
            )
        elif n > answered:
            breaks.append(
                f"4: the answer about the side effect of call {call_id} was handed to it {n} "
                f"times for {answered} questions"
            )
    return breaks


def _answers_once(conn, calls, seen: Seen | None) -> list[str]:
    breaks = []
    deliveries: dict[int, int] = {}
    for wait in conn.execute("SELECT on_questions FROM waits WHERE delivered = 1"):
        for q in json.loads(wait["on_questions"]):
            deliveries[q] = deliveries.get(q, 0) + 1
    for q in conn.execute("SELECT * FROM questions ORDER BY id"):
        if q["delivered"] and not q["answered"]:
            breaks.append(f"4: question {q['id']} delivered unanswered")
        if deliveries.get(q["id"], 0) > 1:
            breaks.append(f"4: question {q['id']} delivered {deliveries[q['id']]} times")
        if q["kind"] != "ask" or not q["answered"] or q["delivered"]:
            continue
        if _returned(calls[q["asker"]]):
            breaks.append(f"4: call {q['asker']} returned without its answer to {q['id']}")
    if seen is not None:
        breaks += _reached(conn, calls, seen)
    return breaks


def _budget_held(conn, calls) -> list[str]:
    breaks = []
    for root in (row for row in calls.values() if row["id"] == row["root"]):
        budget = root["budget_usd"]
        if budget is None:
            continue
        events = conn.execute(
            "SELECT usage.ts, usage.call, usage.cost_usd FROM usage"
            " JOIN calls ON calls.id = usage.call WHERE calls.root = ? ORDER BY usage.ts, usage.id",
            (root["id"],),
        ).fetchall()
        spent, reached = 0.0, None
        for event in events:
            spent += event["cost_usd"] or 0.0
            if reached is None and spent >= budget:
                reached = event["ts"]
        if reached is None:
            continue
        after: dict[int, int] = {}
        for event in events:
            if event["ts"] > reached:
                after[event["call"]] = after.get(event["call"], 0) + 1
        for call_id, n in sorted(after.items()):
            if n > 1:
                breaks.append(
                    f"5: call {call_id} of tree {root['id']} ended {n} turns after its budget "
                    "was spent"
                )
    return breaks


def _no_silent_kill(conn, calls) -> list[str]:
    breaks = []
    asked: dict[int, set[str]] = {}
    for q in conn.execute("SELECT asker, kind FROM questions"):
        asked.setdefault(q["asker"], set()).add(q["kind"])
    for call_id, row in calls.items():
        if row["status"] != "closed" or not row["outcome"]:
            continue
        if json.loads(row["outcome"]).get("outcome") != "failed":
            continue
        about = [call_id, *_above(calls, call_id)]
        if not any(asked.get(c, set()) & {"failed", "budget"} for c in about):
            breaks.append(f"6: call {call_id} failed ({row['reason']}) without a question")
        if (row["reason"] or "").startswith("crash loop") and "failed" not in asked.get(
            call_id, set()
        ):
            breaks.append(f"6: crash loop of call {call_id} quarantined without a question")
    return breaks


def check(conn: sqlite3.Connection, seen: Seen | None = None) -> list[str]:
    """Every break of the six invariants in the store (and in what the run `seen`), one message
    each."""
    calls = _calls(conn)
    breaks: list[str] = []
    for rule in (_all_closed, _no_duplicate_child):
        breaks += rule(conn, calls)
    breaks += _no_effect_twice(conn, calls, seen)
    breaks += _answers_once(conn, calls, seen)
    for rule in (_budget_held, _no_silent_kill):
        breaks += rule(conn, calls)
    return breaks
