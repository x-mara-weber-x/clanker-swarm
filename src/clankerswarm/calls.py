"""The call store: calls, waits, questions and side-effect marks (record §6.2 to §6.4).

The protocol is `spec/Calls.tla`'s: a call is `queued` until the engine starts its worker
(`starting`, then `running`), `waiting` while its wait is open, `closed` once it returned or
failed. A wait is the latest of its waiter (a call, or the lead by session id); it is
`satisfied` once its calls closed (all or any) or its questions were answered, refreshed on
every close and every answer, and `delivered` once taken by `ready`.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from clankerswarm import chaos
from clankerswarm.db import now_iso, write_tx

MODES = ("all", "any")
EFFECT_STATES = ("started", "done")
# Why a question was asked: a worker's own, a side effect started and not done on resume, a
# call the engine failed, a tree whose budget is spent, a watchdog rule (80 % of the budget, too
# many open calls, an idle call). Only a worker's own puts it waiting.
QUESTION_KINDS = ("ask", "effect", "failed", "budget", "watchdog")
# The questions nobody waits on (the lead's own): delivered as they are answered.
LEAD_KINDS = ("failed", "budget", "watchdog")


class CallError(Exception):
    """A call verb refused (exit 4): nothing was written."""


@dataclass(frozen=True)
class Call:
    id: int
    root: int
    parent: int | None
    depth: int
    skill: str
    inputs: dict[str, str]
    context: list[str]
    worktree: str
    tier: str
    lead: str
    status: str
    outcome: dict | None
    session_id: str | None
    restarts: int
    effort: str | None = None


def _call(row: sqlite3.Row) -> Call:
    return Call(
        id=row["id"],
        root=row["root"],
        parent=row["parent"],
        depth=row["depth"],
        skill=row["skill"],
        inputs=json.loads(row["inputs"]),
        context=json.loads(row["context"]),
        worktree=row["worktree"],
        tier=row["tier"],
        lead=row["lead"],
        status=row["status"],
        outcome=None if row["outcome"] is None else json.loads(row["outcome"]),
        session_id=row["session_id"],
        restarts=row["restarts"],
        effort=row["effort"],
    )


def get_call(conn: sqlite3.Connection, call_id: int) -> Call:
    row = conn.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
    if row is None:
        raise CallError(f"no call {call_id}")
    return _call(row)


def context_lines(conn: sqlite3.Connection, call: Call) -> list[str]:
    """The call's context references, one `- <ref>` line each, an `outcome:<call>` resolved
    (record §6.2): the earlier call's outcome inlined when it is closed and of the same lead,
    else why not (not closed yet, no such call, another lead's call)."""
    lines = []
    for ref in call.context:
        kind, _, target = ref.partition(":")
        if kind != "outcome":
            lines.append(f"- {ref}")
            continue
        row = conn.execute(
            "SELECT lead, status, outcome FROM calls WHERE id = ?",
            (int(target) if target.isdigit() else -1,),
        ).fetchone()
        if row is None:
            state = "no such call"
        elif row["lead"] != call.lead:
            state = "refused, another lead's call"
        elif row["status"] != "closed" or row["outcome"] is None:
            state = "not closed yet"
        else:
            state = json.dumps(json.loads(row["outcome"]), ensure_ascii=False)
        lines.append(f"- {ref}: {state}")
    return lines


def call_key(skill: str, inputs: dict[str, str], context: list[str]) -> str:
    """sha256 of the skill, the inputs sorted by name and the context list, in that order."""
    text = json.dumps([skill, sorted(inputs.items()), list(context)], ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def parse_inputs(specs: list[str], *, cwd: Path) -> dict[str, str]:
    """`k=v` (literal) and `k=@file` (the file's text read now, relative to `cwd`) into a dict."""
    inputs: dict[str, str] = {}
    for spec in specs:
        name, sep, value = spec.partition("=")
        if not sep or not name:
            raise CallError(f"input {spec!r} refused: write name=value or name=@file")
        if value.startswith("@"):
            path = Path(cwd) / value[1:]
            try:
                value = path.read_text()
            except OSError as exc:
                raise CallError(f"input {name}: cannot read {path}: {exc.strerror}") from exc
        inputs[name] = value
    return inputs


def create_call(
    conn: sqlite3.Connection,
    *,
    skill: str,
    inputs: dict[str, str],
    context: list[str],
    parent: int | None,
    lead: str,
    worktree: Path,
    tier: str,
    budget_usd: float | None,
    effort: str | None = None,
) -> Call:
    """Queue a call of `skill`, or return the open call identical to it (same parent, same key)."""
    return open_call(
        conn, skill=skill, inputs=inputs, context=context, parent=parent, lead=lead,
        worktree=worktree, tier=tier, budget_usd=budget_usd, effort=effort,
    )[0]


def open_call(
    conn: sqlite3.Connection,
    *,
    skill: str,
    inputs: dict[str, str],
    context: list[str],
    parent: int | None,
    lead: str,
    worktree: Path,
    tier: str,
    budget_usd: float | None,
    effort: str | None = None,
) -> tuple[Call, bool]:
    """`create_call`, and whether it re-attached to an open identical call.

    A child takes its parent's root and lead and its depth plus one; a root call (no parent)
    is its own root, of `lead`, at depth 1, with its tree's budget. The skill must resolve
    (`skills.resolve`) and the parent must be open, else `CallError` before anything is written.
    """
    from clankerswarm import skills

    skills.resolve(Path(worktree), skill)
    key = call_key(skill, inputs, context)
    with write_tx(conn):
        if parent is not None:
            above = get_call(conn, parent)
            if above.status == "closed":
                raise CallError(f"call {parent} is closed: it calls nothing more")
            lead, root, depth = above.lead, above.root, above.depth + 1
        else:
            root, depth = None, 1
        same = conn.execute(
            "SELECT * FROM calls WHERE parent IS ? AND lead = ? AND key = ? AND status != 'closed'",
            (parent, lead, key),
        ).fetchone()
        if same is not None:
            return _call(same), True
        cursor = conn.execute(
            "INSERT INTO calls(root, parent, depth, skill, inputs, context, worktree, tier,"
            " effort, lead, status, session_id, key, budget_usd, created_at)"
            " VALUES (0, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?)",
            (
                parent, depth, skill, json.dumps(inputs), json.dumps(list(context)),
                str(worktree), tier, effort, lead, str(uuid.uuid4()), key,
                budget_usd if parent is None else None, now_iso(),
            ),
        )
        call_id = cursor.lastrowid
        conn.execute("UPDATE calls SET root = ? WHERE id = ?", (root or call_id, call_id))
        call = get_call(conn, call_id)
    if parent is not None:
        chaos.point("parent.while_children_run")
    return call, False


def _open_below(conn: sqlite3.Connection, call_id: int) -> list[int]:
    rows = conn.execute(
        "WITH RECURSIVE below(id) AS ("
        " SELECT id FROM calls WHERE parent = ?"
        " UNION SELECT calls.id FROM calls JOIN below ON calls.parent = below.id)"
        " SELECT calls.id FROM calls JOIN below USING (id) WHERE status != 'closed' ORDER BY id",
        (call_id,),
    ).fetchall()
    return [row[0] for row in rows]


def _close(conn: sqlite3.Connection, call_id: int, outcome: dict, reason: str | None) -> None:
    conn.execute(
        "UPDATE calls SET status = 'closed', outcome = ?, reason = ?, closed_at = ? WHERE id = ?",
        (json.dumps(outcome), reason, now_iso(), call_id),
    )


def return_call(conn: sqlite3.Connection, call_id: int, outcome: dict) -> None:
    """Close the call with its outcome, once; refused when closed or a child is still open."""
    chaos.point("worker.no_return")
    chaos.point("worker.stall")
    with write_tx(conn):
        call = get_call(conn, call_id)
        if call.status == "closed":
            raise CallError(f"call {call_id} is closed already: its outcome stays")
        open_children = conn.execute(
            "SELECT id FROM calls WHERE parent = ? AND status != 'closed' ORDER BY id", (call_id,)
        ).fetchall()
        if open_children:
            ids = ", ".join(str(row[0]) for row in open_children)
            raise CallError(f"call {call_id} has open calls ({ids}): await them first")
        _close(conn, call_id, outcome, None)
        _refresh_waits(conn)


def fail_call(conn: sqlite3.Connection, call_id: int, reason: str) -> None:
    """Close the call and every open call below it, failed with `reason`; refused when closed."""
    with write_tx(conn):
        call = get_call(conn, call_id)
        if call.status == "closed":
            raise CallError(f"call {call_id} is closed already: its outcome stays")
        for gone in [call_id, *_open_below(conn, call_id)]:
            _close(conn, gone, {"outcome": "failed", "reason": reason}, reason)
        _refresh_waits(conn)


def stop_tree(
    conn: sqlite3.Connection,
    root_id: int,
    reason: str,
    ask: Callable[[int], str] | None,
    options: list[str],
) -> tuple[list[int], int | None]:
    """`spec/Calls.tla`'s `StopTree` in one transaction: every open call of the tree closed
    failed with `reason` and, with `ask`, the lead asked (`budget`, the text `ask(<the number
    closed>)`), so no one sees the tree closed before the question; the ids closed and the
    question's (None without `ask`)."""
    with write_tx(conn):
        root = get_call(conn, root_id)
        gone = [
            row[0]
            for row in conn.execute(
                "SELECT id FROM calls WHERE root = ? AND status != 'closed' ORDER BY id",
                (root_id,),
            )
        ]
        for call_id in gone:
            _close(conn, call_id, {"outcome": "failed", "reason": reason}, reason)
        question = None
        if ask is not None:
            question = conn.execute(
                "INSERT INTO questions(asker, root, lead, kind, text, options, recommended,"
                " created_at) VALUES (?, ?, ?, 'budget', ?, ?, NULL, ?)",
                (root_id, root.root, root.lead, ask(len(gone)), json.dumps(options), now_iso()),
            ).lastrowid
        _refresh_waits(conn)
    return gone, question


def ask(
    conn: sqlite3.Connection,
    call_id: int,
    text: str,
    options: list[str],
    recommended: int | None,
    *,
    kind: str = "ask",
) -> int:
    """A question about `call_id` to its tree's lead; return its id.

    A worker's own question (`kind="ask"`) also registers the call's wait on it and puts the
    call `waiting`; the engine's (`effect`, `failed`, `budget`, `watchdog`) touch nothing else.
    """
    if kind not in QUESTION_KINDS:
        raise CallError(f"question kind {kind!r} refused")
    if recommended is not None and not 1 <= recommended <= len(options):
        raise CallError(f"--recommended {recommended}: no such option")
    if kind == "ask":
        chaos.point("worker.mid_turn")
    with write_tx(conn):
        call = get_call(conn, call_id)
        if kind == "ask" and call.status == "closed":
            raise CallError(f"call {call_id} is closed: it asks nothing more")
        question = conn.execute(
            "INSERT INTO questions(asker, root, lead, kind, text, options, recommended, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (call_id, call.root, call.lead, kind, text, json.dumps(options), recommended,
             now_iso()),
        ).lastrowid
        if kind == "ask":
            _insert_wait(conn, waiter=call_id, lead=None, on_calls=[], on_questions=[question],
                         mode="all")
        return question


def answer(conn: sqlite3.Connection, question_id: int, text: str) -> None:
    """Answer a question, once; it wakes its asker's wait (a lead's own kind is delivered now)."""
    with write_tx(conn):
        row = conn.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()
        if row is None:
            raise CallError(f"no question {question_id}")
        if row["answered"]:
            raise CallError(f"question {question_id} is answered already")
        own = row["kind"] in LEAD_KINDS
        conn.execute(
            "UPDATE questions SET answer = ?, answered = 1, answered_at = ?, delivered = ?"
            " WHERE id = ?",
            (text, now_iso(), 1 if own else row["delivered"], question_id),
        )
        _refresh_waits(conn)


def question_lead(conn: sqlite3.Connection, question_id: int) -> str:
    row = conn.execute("SELECT lead FROM questions WHERE id = ?", (question_id,)).fetchone()
    if row is None:
        raise CallError(f"no question {question_id}")
    return row["lead"]


def _done(conn: sqlite3.Connection, on_calls: list[int], on_questions: list[int]) -> list[bool]:
    done = []
    for call_id in on_calls:
        row = conn.execute("SELECT status FROM calls WHERE id = ?", (call_id,)).fetchone()
        done.append(row is not None and row["status"] == "closed")
    for question_id in on_questions:
        row = conn.execute("SELECT answered FROM questions WHERE id = ?", (question_id,)).fetchone()
        done.append(row is not None and bool(row["answered"]))
    return done


def _satisfied(done: list[bool], mode: str) -> bool:
    return all(done) if mode == "all" else any(done)


def _refresh_waits(conn: sqlite3.Connection) -> None:
    """Re-read every wait not delivered against the store (on each close and each answer)."""
    for row in conn.execute("SELECT * FROM waits WHERE delivered = 0").fetchall():
        done = _done(conn, json.loads(row["on_calls"]), json.loads(row["on_questions"]))
        satisfied = int(_satisfied(done, row["mode"]))
        if satisfied != row["satisfied"]:
            conn.execute("UPDATE waits SET satisfied = ? WHERE id = ?", (satisfied, row["id"]))


def _insert_wait(
    conn: sqlite3.Connection,
    *,
    waiter: int | None,
    lead: str | None,
    on_calls: list[int],
    on_questions: list[int],
    mode: str,
) -> int:
    # A waiter has one wait, its latest: an earlier one not delivered is replaced.
    if waiter is not None:
        conn.execute("DELETE FROM waits WHERE waiter = ? AND delivered = 0", (waiter,))
        conn.execute(
            "UPDATE calls SET status = 'waiting' WHERE id = ? AND status != 'closed'", (waiter,)
        )
    else:
        conn.execute("DELETE FROM waits WHERE waiter IS NULL AND lead = ? AND delivered = 0",
                     (lead,))
    satisfied = _satisfied(_done(conn, on_calls, on_questions), mode)
    return conn.execute(
        "INSERT INTO waits(waiter, lead, on_calls, on_questions, mode, satisfied, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (waiter, lead, json.dumps(on_calls), json.dumps(on_questions), mode, int(satisfied),
         now_iso()),
    ).lastrowid


def register_wait(
    conn: sqlite3.Connection, *, waiter: int | None, lead: str | None, on: list[int], mode: str
) -> int:
    """A durable wait of a worker (`waiter`) on its children, or of the lead on its root calls.

    Satisfied at once when the calls already closed (a child closed before the wait: no lost
    wake-up). A worker's wait puts it `waiting`. Refused: a mode not `all`/`any`, no calls, a
    call not the waiter's child (or, for the lead, not a root call of its own).
    """
    if mode not in MODES:
        raise CallError(f"wait mode {mode!r} refused: all or any")
    if not on:
        raise CallError("await refused: name the calls to await")
    if (waiter is None) == (lead is None):
        raise CallError("a wait has one waiter: a call or the lead")
    if waiter is not None:
        chaos.point("worker.mid_turn")
    with write_tx(conn):
        if waiter is not None and get_call(conn, waiter).status == "closed":
            raise CallError(f"call {waiter} is closed: it awaits nothing more")
        for call_id in on:
            call = get_call(conn, call_id)
            own = call.parent == waiter if waiter is not None else (
                call.parent is None and call.lead == lead
            )
            if not own:
                whose = f"call {waiter}" if waiter is not None else f"lead {lead}"
                raise CallError(f"call {call_id} is not a call of {whose}")
        return _insert_wait(conn, waiter=waiter, lead=lead, on_calls=list(on), on_questions=[],
                            mode=mode)


def _question(row: sqlite3.Row, *, with_answer: bool) -> dict:
    out = {
        "id": row["id"],
        "text": row["text"],
        "options": json.loads(row["options"]),
        "recommended": row["recommended"],
        "call": row["asker"],
        "kind": row["kind"],
    }
    if with_answer:
        out["answer"] = row["answer"]
    return out


def ready(conn: sqlite3.Connection, wait_id: int) -> dict | None:
    """Take the wait when it has something for its waiter; None when it has nothing (yet).

    A satisfied wait is taken once: marked delivered, its answered questions delivered, a
    waiting worker running again. It returns `{"closed": [{"call", "outcome"}], "questions":
    [...]}`: the awaited calls closed by now, and the answered questions awaited (with their
    `answer`). The lead's wait also returns, satisfied or not, when a question of its trees is
    unanswered and not yet shown to it; then every unanswered question of its trees is listed.
    """
    with write_tx(conn):
        wait = conn.execute("SELECT * FROM waits WHERE id = ?", (wait_id,)).fetchone()
        if wait is None:
            raise CallError(f"no wait {wait_id}")
        if wait["delivered"]:
            return None
        on_calls = json.loads(wait["on_calls"])
        on_questions = json.loads(wait["on_questions"])
        satisfied = _satisfied(_done(conn, on_calls, on_questions), wait["mode"])
        pending: list[sqlite3.Row] = []
        if wait["waiter"] is None:
            pending = conn.execute(
                "SELECT * FROM questions WHERE lead = ? AND answered = 0 ORDER BY id",
                (wait["lead"],),
            ).fetchall()
            if not satisfied and not any(not row["shown"] for row in pending):
                return None
        elif not satisfied:
            return None

        closed = []
        for call_id in on_calls:
            row = conn.execute(
                "SELECT outcome FROM calls WHERE id = ? AND status = 'closed'", (call_id,)
            ).fetchone()
            if row is not None:
                closed.append({"call": call_id, "outcome": json.loads(row["outcome"])})
        questions = []
        for question_id in on_questions:
            row = conn.execute(
                "SELECT * FROM questions WHERE id = ? AND answered = 1", (question_id,)
            ).fetchone()
            if row is not None:
                questions.append(_question(row, with_answer=True))
        questions += [_question(row, with_answer=False) for row in pending]
        if pending:
            conn.execute(
                "UPDATE questions SET shown = 1 WHERE lead = ? AND answered = 0", (wait["lead"],)
            )
        if satisfied:
            conn.execute(
                "UPDATE waits SET satisfied = 1, delivered = 1, delivered_at = ? WHERE id = ?",
                (now_iso(), wait_id),
            )
            for question in on_questions:
                conn.execute(
                    "UPDATE questions SET delivered = 1 WHERE id = ? AND answered = 1", (question,)
                )
            if wait["waiter"] is not None:
                conn.execute(
                    "UPDATE calls SET status = 'running' WHERE id = ? AND status = 'waiting'",
                    (wait["waiter"],),
                )
        return {"closed": closed, "questions": questions}


def mark_effect(conn: sqlite3.Connection, call_id: int, what: str, state: str) -> None:
    """Mark a side effect of the call `started` (once, before it) or `done` (after it)."""
    if state not in EFFECT_STATES:
        raise CallError(f"effect state {state!r} refused: started or done")
    with write_tx(conn):
        call = get_call(conn, call_id)
        if call.status == "closed":
            raise CallError(f"call {call_id} is closed: it marks nothing more")
        row = conn.execute(
            "SELECT state FROM effects WHERE call = ? AND what = ?", (call_id, what)
        ).fetchone()
        current = row["state"] if row else None
        if state == "started" and current is not None:
            raise CallError(f"effect {what} of call {call_id} is {current} already: never twice")
        if state == "done" and current != "started":
            raise CallError(f"effect {what} of call {call_id} was not started")
        conn.execute(
            "INSERT OR REPLACE INTO effects(call, what, state, at) VALUES (?, ?, ?, ?)",
            (call_id, what, state, now_iso()),
        )
    if state == "started":
        chaos.point("worker.between_effect_marks")


def tree_cost(conn: sqlite3.Connection, root: int) -> float:
    """The USD the usage events of every call of the tree add up to."""
    row = conn.execute(
        "SELECT IFNULL(SUM(usage.cost_usd), 0) FROM usage"
        " JOIN calls ON calls.id = usage.call WHERE calls.root = ?",
        (root,),
    ).fetchone()
    return float(row[0])


FAILED_OPTIONS = [
    "Call it again: a fresh call of the same skill with the same inputs",
    "Go on without it: its caller gets the failure as its outcome",
]


def fail_and_ask(conn: sqlite3.Connection, call_id: int, reason: str) -> int | None:
    """The engine's failure of a call (record §6.2, §6.5): fail it with every open call below it,
    then ask its tree's lead (a `failed` question, the lead's own), in one transaction like
    `stop_tree`, so no one sees the call closed before its question and a crash between them
    leaves no silent kill (the model's NoSilentKill). None when it closed already."""
    with write_tx(conn):
        call = get_call(conn, call_id)
        if call.status == "closed":
            return None
        for gone in [call_id, *_open_below(conn, call_id)]:
            _close(conn, gone, {"outcome": "failed", "reason": reason}, reason)
        text = f"Call {call_id} ({call.skill}, depth {call.depth}) failed: {reason}. What now?"
        question = conn.execute(
            "INSERT INTO questions(asker, root, lead, kind, text, options, recommended, created_at)"
            " VALUES (?, ?, ?, 'failed', ?, ?, NULL, ?)",
            (call_id, call.root, call.lead, text, json.dumps(FAILED_OPTIONS), now_iso()),
        ).lastrowid
        _refresh_waits(conn)
    return question


def open_wait(conn: sqlite3.Connection, waiter: int) -> int | None:
    """The worker's wait not yet delivered (its latest), else None."""
    row = conn.execute(
        "SELECT id FROM waits WHERE waiter = ? AND delivered = 0 ORDER BY id DESC LIMIT 1",
        (waiter,),
    ).fetchone()
    return None if row is None else row["id"]


def set_nudged(conn: sqlite3.Connection, call_id: int, nudged: bool) -> None:
    """Whether the Stop hook told the call's open turn to return first (reset on each wake)."""
    with write_tx(conn):
        conn.execute("UPDATE calls SET nudged = ? WHERE id = ?", (int(nudged), call_id))
