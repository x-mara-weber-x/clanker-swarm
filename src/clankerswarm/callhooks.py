"""The call worker's Claude hooks (record §6.2, §6.5): Stop, SessionStart, PreCompact.

A worker is a session whose environment carries `CLANKERSWARM_CALL`; every other session is
left untouched (each hook returns `""`).

- **Stop** holds a waiting worker until its wait has something (`calls.ready`) and hands it
  over as the block reason; an open call that has not returned is told once to return first,
  and a second stop of the same turn fails it (`no return`) and asks the lead.
- **SessionStart** injects where the call stands: its inputs and context, the calls it made,
  the answers it got and its hand-off note.
- **PreCompact** stores the hand-off note (the last assistant text and the call's state) in
  `calls.handoff`.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from clankerswarm import calls, chaos, db
from clankerswarm.hooks import GIVE_UP_AFTER, last_assistant_text

HOLD_POLL_SECONDS = 0.5
NO_RETURN = "no return"
RETURN_FIRST_TEXT = (
    "Your call is still open and has not returned. Return its outcome first: "
    "`clankerswarm return '<json>'` (or `clankerswarm await` / `clankerswarm ask` for what you "
    "still need), then end your turn."
)
STILL_WAITING_TEXT = "Nothing you await has arrived yet. End your turn to keep waiting."
ASK_DENIED_TEXT = (
    "There is no user here. Ask your tree's lead with `clankerswarm ask \"<question>\" "
    "[--option \"<what it produces>\"]… [--recommended N]`, then end your turn: the answer is "
    "your next input."
)


def _call_id(env: Mapping[str, str]) -> int | None:
    value = env.get("CLANKERSWARM_CALL")
    try:
        return int(value) if value else None
    except ValueError:
        return None


def _block(reason: str) -> str:
    return json.dumps({"decision": "block", "reason": reason})


def format_ready(got: dict) -> str:
    """What a wait delivered, as the worker's next input (the Stop hook's reason, the resume
    prompt): one line per closed call (`Call <id> closed: <outcome>`), one per answer."""
    lines = ["What you awaited has arrived."]
    for closed in got.get("closed") or []:
        lines.append(f"Call {closed['call']} closed: {json.dumps(closed['outcome'])}")
    for question in got.get("questions") or []:
        if "answer" in question:
            lines.append(
                f"Question {question['id']} ({question['text']}) answered: {question['answer']}"
            )
    lines.append("Go on with your call: await what is still open, or return your outcome.")
    return "\n".join(lines)


def stop(
    payload: dict,
    env: Mapping[str, str],
    root: Path,
    *,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    give_up_after: float = GIVE_UP_AFTER,
) -> str:
    """The JSON to print for a worker's Stop hook, or `""` to allow the stop."""
    call_id = _call_id(env)
    if call_id is None:
        return ""
    conn = db.connect(Path(root))
    try:
        try:
            call = calls.get_call(conn, call_id)
        except calls.CallError:
            return ""
        if call.status == "closed":
            return ""
        wait = calls.open_wait(conn, call_id) if call.status == "waiting" else None
        if wait is not None:
            deadline = now() + give_up_after
            while True:
                got = calls.ready(conn, wait)
                if got is not None:
                    calls.set_nudged(conn, call_id, False)
                    chaos.point("hook.stop.deliver")
                    return _block(format_ready(got))
                if calls.get_call(conn, call_id).status == "closed":
                    return ""
                if now() >= deadline:
                    return _block(STILL_WAITING_TEXT)
                sleep(HOLD_POLL_SECONDS)
        nudged = conn.execute("SELECT nudged FROM calls WHERE id = ?", (call_id,)).fetchone()[0]
        if not nudged:
            calls.set_nudged(conn, call_id, True)
            return _block(RETURN_FIRST_TEXT)
        calls.fail_and_ask(conn, call_id, NO_RETURN)
        return ""
    finally:
        conn.close()


def _state(conn, call: calls.Call) -> list[str]:
    """The calls the worker made and the questions it asked, as lines."""
    lines = []
    for row in conn.execute(
        "SELECT id, skill, status, outcome FROM calls WHERE parent = ? ORDER BY id", (call.id,)
    ):
        if row["status"] == "closed":
            lines.append(f"- call {row['id']} ({row['skill']}): closed, {row['outcome']}")
        else:
            lines.append(f"- call {row['id']} ({row['skill']}): {row['status']}")
    for row in conn.execute(
        "SELECT id, text, answer, answered FROM questions WHERE asker = ? AND kind = 'ask'"
        " ORDER BY id",
        (call.id,),
    ):
        state = f"answered: {row['answer']}" if row["answered"] else "not answered yet"
        lines.append(f"- question {row['id']} ({row['text']}): {state}")
    return lines


def session_start(payload: dict, env: Mapping[str, str], root: Path) -> str:
    """The SessionStart hook's JSON: where the worker's call stands, as added context."""
    call_id = _call_id(env)
    if call_id is None:
        return ""
    conn = db.connect(Path(root))
    try:
        try:
            call = calls.get_call(conn, call_id)
        except calls.CallError:
            return ""
        handoff = conn.execute("SELECT handoff FROM calls WHERE id = ?", (call_id,)).fetchone()[0]
        lines = [
            f"You are clankerswarm call {call.id}: skill {call.skill}, depth {call.depth}, "
            f"root {call.root}, status {call.status}.",
            "Inputs:",
            *(f"- {name}: {value}" for name, value in call.inputs.items()),
            "Context:",
            *calls.context_lines(conn, call),
        ]
        state = _state(conn, call)
        if state:
            lines += ["Your calls and questions:", *state]
        if handoff:
            lines += ["Your hand-off note from before the compaction:", handoff]
    finally:
        conn.close()
    return json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": "\n".join(lines),
            }
        }
    )


def pre_compact(payload: dict, env: Mapping[str, str], root: Path) -> str:
    """Store the worker's hand-off note in `calls.handoff`; prints nothing."""
    call_id = _call_id(env)
    if call_id is None:
        return ""
    conn = db.connect(Path(root))
    try:
        try:
            call = calls.get_call(conn, call_id)
        except calls.CallError:
            return ""
        last = last_assistant_text(payload.get("transcript_path") or "")
        note = "\n".join(
            [
                f"Call {call.id} ({call.skill}) was {call.status} at the compaction.",
                *_state(conn, call),
                "Your last words before it:",
                last or "(none)",
            ]
        )
        with db.write_tx(conn):
            conn.execute("UPDATE calls SET handoff = ? WHERE id = ?", (note, call_id))
    finally:
        conn.close()
    return ""


def deny_ask(env: Mapping[str, str]) -> str:
    """Deny `AskUserQuestion` for a worker: it asks its lead with `clankerswarm ask`."""
    if _call_id(env) is None:
        return ""
    return json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": ASK_DENIED_TEXT,
            }
        }
    )
