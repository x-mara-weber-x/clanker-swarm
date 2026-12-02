"""The Claude hooks: Stop (the agent's checkpoint between turns) and the ask denial."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from clankerswarm import db, identity, messaging, paths, render

QUESTION_TEXT = (
    "There is no user. Post your question with `clankerswarm send` (to the topic or `--to` "
    "the member who can answer); the answer arrives at a later checkpoint. Then end your turn."
)
ASK_TEXT = (
    "There is no user here. Post the question with `clankerswarm send`; the answer arrives in "
    "the response of a later send. Then end your turn."
)
NOTHING_NEW_TEXT = "Nothing new. End your turn to keep waiting."
GIVE_UP_AFTER = 3300.0
LOG_SUBDIR = "log"


def _is_agent(env: Mapping[str, str]) -> bool:
    return env.get("CLANKERSWARM_AGENT") == "1"


def _log(root: Path, agent: str, hook: str, decision: str, ids: list[int] | None = None) -> None:
    """One line per hook run: time, hook, decision, the delivered message ids."""
    directory = paths.state_dir(root) / LOG_SUBDIR
    directory.mkdir(parents=True, exist_ok=True)
    delivered = ",".join(str(i) for i in ids or []) or "-"
    with open(directory / f"{agent}.log", "a") as handle:
        handle.write(f"{db.now_iso()} hook {hook} {decision} ids={delivered}\n")


def _block(reason: str) -> str:
    return json.dumps({"decision": "block", "reason": reason})


def last_assistant_text(transcript_path: str) -> str:
    """The text blocks of the transcript's last `assistant` entry, joined; `""` when unreadable."""
    last = ""
    try:
        with open(transcript_path) as handle:
            for line in handle:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(entry, dict) or entry.get("type") != "assistant":
                    continue
                content = (entry.get("message") or {}).get("content")
                if isinstance(content, str):
                    last = content
                    continue
                last = "\n".join(
                    block.get("text", "")
                    for block in content or []
                    if isinstance(block, dict) and block.get("type") == "text"
                )
    except (OSError, TypeError, AttributeError):
        return ""
    return last


def _ends_in_question(text: str) -> bool:
    return text.rstrip().endswith("?")


def stop_hook(
    payload: dict,
    env: Mapping[str, str],
    root: Path,
    *,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    give_up_after: float = GIVE_UP_AFTER,
    claim: messaging.Claim | None = None,
) -> str:
    """The JSON to print for Claude's Stop hook, or `""` to allow the stop.

    Retired: allow. A question while `stop_hook_active` is false: block with the no-user
    reason. Otherwise the checkpoint, waiting while the swarm is shut down or nothing is
    new, up to `give_up_after` seconds, then the "Nothing new" reason.
    """
    if not _is_agent(env):
        return ""
    root = Path(root)
    cwd = Path(payload.get("cwd") or root)
    conn = db.connect(root)
    try:
        member = identity.resolve_member(conn, env, cwd, root)
        row = conn.execute("SELECT state FROM members WHERE id = ?", (member.id,)).fetchone()
        if row is not None and row["state"] == "retired":
            _log(root, member.id, "stop", "allow")
            return ""
        transcript = payload.get("transcript_path") or ""
        if not payload.get("stop_hook_active") and _ends_in_question(
            last_assistant_text(transcript)
        ):
            _log(root, member.id, "stop", "question")
            return _block(QUESTION_TEXT)
        deliveries = messaging.receive(
            conn, member, root, timeout=give_up_after, claim=claim, now=now, sleep=sleep
        )
    finally:
        conn.close()
    if not deliveries:
        _log(root, member.id, "stop", "nothing-new")
        return _block(NOTHING_NEW_TEXT)
    ids = [d.message_id for d in deliveries if d.message_id is not None]
    _log(root, member.id, "stop", "deliver", ids)
    return _block(render.text(deliveries))


def ask_hook(payload: dict, env: Mapping[str, str], *, root: Path | None = None) -> str:
    """Deny `AskUserQuestion` for an agent: there is no user; `""` outside the swarm."""
    if not _is_agent(env):
        return ""
    if root is not None:
        _log(Path(root), env.get("CLANKERSWARM_AGENT_ID") or "unknown", "ask", "deny")
    return json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": ASK_TEXT,
            }
        }
    )
