"""The bounds and the watchdog (record §6.4), run by the engine on every tick (`check`).

Each rule ends in a question to the tree's lead, never a silent kill:

- **the budget** of a call tree (the root's `budget_usd`, else the config's): at 80 % the lead is
  asked once (`watchdog`); at 100 % every open call of the tree fails (`budget`), its tab closed,
  and the lead is asked once (`budget`), `spec/Calls.tla`'s `StopTree`;
- **a side effect** started and not done by a worker that died: the lead is asked once per
  death (`effect`, keyed on each effect left started, its mark and the worker's life),
  `HoldResume`; the engine resumes the worker only once it is answered (`held`), the
  answer in its prompt (`effect_answer`);
- **a crash loop**: a dead worker restarted `crash_loop.restarts` times within
  `crash_loop.window_minutes` is quarantined: its call fails, with every open call below it, and
  the lead is asked (`failed`), `Fail`;
- **too many open calls** in a tree (past `max_open_per_tree`): the lead is asked once
  (`watchdog`);
- **an idle call**: a running call with no usage event (nor start, nor restart) for
  `idle_minutes`: the lead is asked once per idle stretch (`watchdog`).

What was asked is marked in `alerts` (call, rule, detail), so a rule asks once.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

from clankerswarm import calls
from clankerswarm.config import Config
from clankerswarm.db import write_tx
from clankerswarm.hosts import Host, HostError
from clankerswarm.telemetry import parse_ts

BUDGET_WARN = 0.8
BUDGET_REASON = "budget"
BUDGET_OPTIONS = [
    "Raise it: call the work again as a new tree with a higher --budget",
    "Abort: the tree stays stopped, its outcome the failure",
]
EFFECT_OPTIONS = [
    "It happened: the worker goes on after it and never does it again",
    "It did not happen: the worker does it now, then marks it done",
]


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _asked(conn: sqlite3.Connection, call_id: int, rule: str, detail: str = "") -> bool:
    return conn.execute(
        "SELECT 1 FROM alerts WHERE call = ? AND rule = ? AND detail = ?",
        (call_id, rule, detail),
    ).fetchone() is not None


def _mark(conn: sqlite3.Connection, call_id: int, rule: str, question: int | None, now: str,
          detail: str = "") -> None:
    with write_tx(conn):
        conn.execute(
            "INSERT OR IGNORE INTO alerts(call, rule, detail, question, at) VALUES (?, ?, ?, ?, ?)",
            (call_id, rule, detail, question, now),
        )


def _ask_once(conn: sqlite3.Connection, call_id: int, rule: str, text: str, *, now: str,
              kind: str = "watchdog", options: list[str] | None = None,
              detail: str = "") -> int | None:
    if _asked(conn, call_id, rule, detail):
        return None
    question = calls.ask(conn, call_id, text, options or [], None, kind=kind)
    _mark(conn, call_id, rule, question, now, detail)
    return question


def _close_tabs(conn: sqlite3.Connection, host: Host, ids: list[int]) -> None:
    """Close the tabs of the calls `ids` failed; a tab the host fails to close stays stored, for
    the engine's next pass."""
    for call_id in ids:
        row = conn.execute("SELECT host_tab FROM calls WHERE id = ?", (call_id,)).fetchone()
        if row is None or row["host_tab"] is None:
            continue
        try:
            host.close_tab(row["host_tab"])
        except HostError:
            continue
        with write_tx(conn):
            conn.execute(
                "UPDATE calls SET host_tab = NULL, host_pane = NULL WHERE id = ?", (call_id,)
            )


def _open_in_tree(conn: sqlite3.Connection, root: int) -> list[int]:
    rows = conn.execute(
        "SELECT id FROM calls WHERE root = ? AND status != 'closed' ORDER BY id", (root,)
    ).fetchall()
    return [row["id"] for row in rows]


def _roots(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """The root calls of the trees with an open call."""
    return conn.execute(
        "SELECT * FROM calls WHERE id = root AND id IN"
        " (SELECT root FROM calls WHERE status != 'closed') ORDER BY id"
    ).fetchall()


# --- the budget -------------------------------------------------------------------------------


def _budget(conn: sqlite3.Connection, host: Host, config: Config, now: str) -> list[int]:
    created: list[int] = []
    for root in _roots(conn):
        budget = root["budget_usd"] if root["budget_usd"] is not None else config.budget_usd
        cost = calls.tree_cost(conn, root["id"])
        spent = f"${cost:.2f} of ${budget:.2f}"
        if cost >= budget:
            # the close and the question in one transaction (StopTree), the tabs after: a
            # process host waits for its workers to exit, and the lead must not see the tree
            # closed before it is asked
            def text(n: int, root=root, spent=spent) -> str:
                return (
                    f"Call tree {root['id']} ({root['skill']}) spent {spent}, its whole budget: "
                    f"its {n} open calls are stopped. Raise the budget or abort?"
                )

            asked = _asked(conn, root["id"], "budget-stop")
            gone, question = calls.stop_tree(
                conn, root["id"], BUDGET_REASON, None if asked else text, BUDGET_OPTIONS
            )
            if question is not None:
                _mark(conn, root["id"], "budget-stop", question, now)
            _close_tabs(conn, host, gone)
        elif cost >= BUDGET_WARN * budget:
            text = (
                f"Call tree {root['id']} ({root['skill']}) spent {spent}, 80 % of its budget; "
                "at 100 % its open calls stop and you are asked again."
            )
            question = _ask_once(conn, root["id"], "budget-80", text, now=now)
        else:
            continue
        if question is not None:
            created.append(question)
    return created


# --- side effects and crash loops -------------------------------------------------------------


def _dead(conn: sqlite3.Connection, live: set) -> list[sqlite3.Row]:
    """The open calls whose worker ran and is gone: running or waiting, no live agent in its
    pane."""
    rows = conn.execute(
        "SELECT * FROM calls WHERE status IN ('running', 'waiting') ORDER BY id"
    ).fetchall()
    return [row for row in rows if row["host_pane"] is None or row["host_pane"] not in live]


def _unfinished(conn: sqlite3.Connection, call_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT what, at FROM effects WHERE call = ? AND state = 'started' ORDER BY what",
        (call_id,),
    ).fetchall()


def _effect_key(conn: sqlite3.Connection, call_id: int) -> str | None:
    """What an effect question is asked about: each effect left started (its name and its
    `started` mark) and the worker's life (its restarts) it died in; None with none started.

    Another effect left started, or the same one left started by a later life, is a new key,
    so a new question: a death is never resumed on an earlier death's answer."""
    what = _unfinished(conn, call_id)
    if not what:
        return None
    restarts = conn.execute("SELECT restarts FROM calls WHERE id = ?", (call_id,)).fetchone()[0]
    marks = ",".join(f"{row['what']}@{row['at']}" for row in what)
    return f"{marks};life {restarts}"


def _effect_question(conn: sqlite3.Connection, call_id: int) -> sqlite3.Row | None:
    """The effect question asked about the call's effects left started now, if asked."""
    key = _effect_key(conn, call_id)
    if key is None:
        return None
    return conn.execute(
        "SELECT questions.* FROM alerts JOIN questions ON questions.id = alerts.question"
        " WHERE alerts.call = ? AND alerts.rule = 'effect' AND alerts.detail = ?",
        (call_id, key),
    ).fetchone()


def _effects(conn: sqlite3.Connection, dead: list[sqlite3.Row], now: str) -> list[int]:
    created: list[int] = []
    for row in dead:
        key = _effect_key(conn, row["id"])
        if key is None:
            continue
        names = ", ".join(effect["what"] for effect in _unfinished(conn, row["id"]))
        text = (
            f"Call {row['id']} ({row['skill']}, depth {row['depth']}) died after starting its "
            f"side effect {names} and before marking it done. Did it happen? Its worker is "
            "resumed once you answer."
        )
        question = _ask_once(conn, row["id"], "effect", text, now=now, kind="effect",
                             options=EFFECT_OPTIONS, detail=key)
        if question is not None:
            created.append(question)
    return created


def held(conn: sqlite3.Connection, call_id: int) -> bool:
    """Whether the call's resume waits for the lead: a side effect started and not done, the
    question about it (its effects and this life of its worker) not answered or not yet
    asked."""
    if _effect_key(conn, call_id) is None:
        return False
    question = _effect_question(conn, call_id)
    return question is None or not question["answered"]


def effect_answer(conn: sqlite3.Connection, call_id: int) -> tuple[int, str] | None:
    """The lead's answer about the call's side effects left started not yet handed to its
    worker: the question's id and the text for the resume prompt; None when there is none."""
    question = _effect_question(conn, call_id)
    if question is None or not question["answered"] or question["delivered"]:
        return None
    what = ", ".join(row["what"] for row in _unfinished(conn, call_id))
    return question["id"], (
        f"Your session ended after you started the side effect {what} and before you marked it "
        f"done. The lead's answer: {question['answer']}"
    )


def deliver(conn: sqlite3.Connection, question_id: int) -> None:
    """Mark the effect question handed to its resumed worker."""
    with write_tx(conn):
        conn.execute("UPDATE questions SET delivered = 1 WHERE id = ?", (question_id,))


def _crash_loops(conn: sqlite3.Connection, host: Host, config: Config, now: datetime,
                 dead: list[sqlite3.Row]) -> list[int]:
    created: list[int] = []
    window = config.watchdog.crash_window_minutes
    since = _iso(now - timedelta(minutes=window))
    for row in dead:
        count = conn.execute(
            "SELECT count(*) FROM restarts WHERE call = ? AND at >= ?", (row["id"], since)
        ).fetchone()[0]
        if count < config.watchdog.crash_restarts:
            continue
        gone = [row["id"], *calls._open_below(conn, row["id"])]
        reason = f"crash loop: {count} restarts in {window:g} minutes, quarantined"
        question = calls.fail_and_ask(conn, row["id"], reason)
        _close_tabs(conn, host, gone)
        if question is not None:
            created.append(question)
    return created


# --- the watchdog's other rules ---------------------------------------------------------------


def _open_calls(conn: sqlite3.Connection, config: Config, now: str) -> list[int]:
    created: list[int] = []
    limit = config.watchdog.max_open_per_tree
    for root in _roots(conn):
        count = len(_open_in_tree(conn, root["id"]))
        if count <= limit:
            continue
        text = (
            f"Call tree {root['id']} ({root['skill']}) holds {count} open calls, past the "
            f"watchdog's {limit}: its calls keep opening without closing."
        )
        question = _ask_once(conn, root["id"], "open-calls", text, now=now)
        if question is not None:
            created.append(question)
    return created


def _last_activity(conn: sqlite3.Connection, row: sqlite3.Row) -> datetime | None:
    stamps = [row["started_at"]]
    stamps += [r[0] for r in conn.execute(
        "SELECT max(ts) FROM usage WHERE call = ? UNION ALL"
        " SELECT max(at) FROM restarts WHERE call = ?", (row["id"], row["id"]),
    )]
    moments = [m for m in (parse_ts(s) for s in stamps) if m is not None]
    return max(moments, default=None)


def _idle(conn: sqlite3.Connection, config: Config, now: datetime, now_text: str) -> list[int]:
    created: list[int] = []
    limit = config.watchdog.idle_minutes
    for row in conn.execute("SELECT * FROM calls WHERE status = 'running' ORDER BY id").fetchall():
        last = _last_activity(conn, row)
        if last is None:
            continue
        minutes = (now - last).total_seconds() / 60
        if minutes < limit:
            continue
        text = (
            f"Call {row['id']} ({row['skill']}, depth {row['depth']}) has been idle for "
            f"{int(minutes)} minutes: no usage event since {_iso(last)}, past the watchdog's "
            f"{limit:g}."
        )
        question = _ask_once(conn, row["id"], "idle", text, now=now_text, detail=_iso(last))
        if question is not None:
            created.append(question)
    return created


def check(conn: sqlite3.Connection, *, now: str, host: Host, config: Config) -> list[int]:
    """Every bound and watchdog rule over the store at `now`; the ids of the questions created.

    The rules that need to know a worker dead (a side effect, a crash loop) are skipped when the
    host cannot list its agents.
    """
    moment = parse_ts(now)
    if moment is None:
        raise ValueError(f"now {now!r} is no ISO 8601 time")
    created = _budget(conn, host, config, now)
    try:
        live = {agent.get("pane_id") for agent in host.agents()}
    except HostError:
        live = None
    if live is not None:
        dead = _dead(conn, live)
        created += _crash_loops(conn, host, config, moment, dead)
        still = _still_open(conn, dead)  # a crash loop closed some
        created += _effects(conn, [row for row in dead if row["id"] in still], now)
    created += _open_calls(conn, config, now)
    created += _idle(conn, config, moment, now)
    return created


def _still_open(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> set[int]:
    if not rows:
        return set()
    marks = ", ".join("?" for _ in rows)
    found = conn.execute(
        f"SELECT id FROM calls WHERE status != 'closed' AND id IN ({marks})",
        [row["id"] for row in rows],
    ).fetchall()
    return {row["id"] for row in found}

