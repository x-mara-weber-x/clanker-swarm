"""The bench orchestrator: the scripted orchestrator of `run` inside the bench container.

`python -m clankerswarm.bench.orchestrate --instruction-file PATH --max-cost USD --max-minutes N`
adds one task (the instruction as its description) and one queued `architect` item to split it,
then watches: one JSON line on stdout per change (an item added, claimed, done; the task's
status), a heartbeat every 30 s, and a last `end` line when the task is done, a cap is reached
or the swarm has no live agent. Its exit ends `run`, which stops the swarm.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from clankerswarm import db, identity, stats, work
from clankerswarm.hosts import PREFIX, PRINT_ARGS

POLL = 2.0
HEARTBEAT = 30.0
# The reconciler relaunches an exited agent within a pass or two: only a longer gap ends.
NO_AGENT_GRACE = 15.0
SLUG = "bench"
ARCHITECT = "architect"
TOKEN_COLUMNS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")


def _item_text(task_id: int) -> str:
    return (
        f"Split task {task_id} (its description is the whole assignment) into work items for "
        "the coder and code-reviewer roles, then see it through; close it with "
        f"`clankerswarm task done {task_id}` once the reviewer approved the last item."
    )


def start(conn: sqlite3.Connection, root: Path, instruction: str) -> int:
    """The task (the instruction as its description) and its queued architect item."""
    task = work.add_task(
        conn, root, instruction, slug=SLUG, creator=identity.ORCHESTRATOR,
        titler=lambda text: "bench task",
    )
    work.add_item(conn, task.id, ARCHITECT, _item_text(task.id), identity.ORCHESTRATOR)
    return task.id


def _proc_live_agents() -> set[str]:
    """The agent ids of the process host's live `claude -p` processes, read from `/proc`.

    The bench orchestrator is a sibling of the process host's agents (both children of `run`),
    so it sees them as processes: a command line carrying the host's print arguments and an
    environment naming the agent. It applies to the process host only, on Linux (`/proc`):
    the bench always runs `--host process`; under herdr it finds nobody.
    """
    found: set[str] = set()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return found
    wanted = list(PRINT_ARGS)
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            argv = Path(f"/proc/{entry}/cmdline").read_bytes().decode(errors="replace")
            args = argv.split("\0")
            if not any(args[i:i + len(wanted)] == wanted for i in range(1, len(args))):
                continue
            environ = Path(f"/proc/{entry}/environ").read_bytes().decode(errors="replace")
        except OSError:
            continue
        env = dict(
            pair.split("=", 1) for pair in environ.split("\0") if "=" in pair
        )
        agent = env.get("CLANKERSWARM_AGENT_ID")
        if env.get("CLANKERSWARM_AGENT") == "1" and agent:
            found.add(agent)
    return found


def live_agent_count(conn: sqlite3.Connection) -> int:
    """The active agent members whose pane holds a live process of the process host.

    The process host only, on Linux (`_proc_live_agents`), as the bench always runs it.
    """
    panes = {f"{PREFIX}{agent}" for agent in _proc_live_agents()}
    rows = conn.execute(
        "SELECT herdr_pane FROM members WHERE kind = 'agent' AND state = 'active'"
    ).fetchall()
    return sum(1 for row in rows if row["herdr_pane"] in panes)


def _event(
    kind: str, totals: tuple[int, float], elapsed: float, *, item: int | None = None,
    member: str | None = None, status: str | None = None, reason: str | None = None,
) -> dict:
    tokens, cost = totals
    return {
        "event": kind, "item": item, "member": member, "status": status, "tokens": tokens,
        "cost_usd": cost, "elapsed_s": int(elapsed), "reason": reason,
    }


def _totals(conn: sqlite3.Connection) -> tuple[int, float]:
    """Every token (cache included) and the cost so far, over the whole swarm."""
    totals = stats.collect(conn)["totals"]
    return int(sum(totals[key] for key in TOKEN_COLUMNS)), float(totals["cost_usd"])


def watch(
    conn: sqlite3.Connection,
    task_id: int,
    *,
    max_cost: float,
    max_minutes: float,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    live_agents: Callable[[], int] | None = None,
) -> Iterator[dict]:
    """Progress events, polled every 2 s, until the task is done, a cap is reached or no agent
    has lived for `NO_AGENT_GRACE` seconds; `end`, carrying the reason, is last."""
    if live_agents is None:
        def live_agents() -> int:
            return live_agent_count(conn)

    started = now()
    last_heartbeat = started
    no_agent_since: float | None = None
    added: set[int] = set()
    claimed: dict[int, tuple] = {}
    done: set[int] = set()
    task_status: str | None = None
    while True:
        moment = now()
        elapsed = moment - started
        totals = _totals(conn)
        for row in conn.execute(
            "SELECT id, status, created_by, claimed_by, claimed_at FROM items WHERE task = ? "
            "ORDER BY id",
            (task_id,),
        ).fetchall():
            item = row["id"]
            if item not in added:
                added.add(item)
                yield _event("item_added", totals, elapsed, item=item, member=row["created_by"])
            claim = (row["claimed_by"], row["claimed_at"])
            if row["claimed_at"] is not None and claimed.get(item) != claim:
                claimed[item] = claim
                yield _event("item_claimed", totals, elapsed, item=item, member=row["claimed_by"])
            if row["status"] == "done" and item not in done:
                done.add(item)
                yield _event("item_done", totals, elapsed, item=item, member=row["claimed_by"])
        task = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
        status = task["status"] if task is not None else None
        if status != task_status:
            task_status = status
            yield _event("task_status", totals, elapsed, status=status)

        if live_agents() > 0:
            no_agent_since = None
        elif no_agent_since is None:
            no_agent_since = moment
        reason = None
        if status == "done":
            reason = "done"
        elif totals[1] >= max_cost:
            reason = "cost"
        elif elapsed >= max_minutes * 60:
            reason = "time"
        elif no_agent_since is not None and moment - no_agent_since >= NO_AGENT_GRACE:
            reason = "no_agents"
        if reason is not None:
            yield _event("end", totals, elapsed, reason=reason)
            return
        if moment - last_heartbeat >= HEARTBEAT:
            last_heartbeat = moment
            yield _event("heartbeat", totals, elapsed)
        sleep(POLL)


def emit(event: dict) -> None:
    """One event, one JSON line on stdout, flushed at once."""
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m clankerswarm.bench.orchestrate")
    parser.add_argument("--instruction-file", type=Path, required=True)
    parser.add_argument("--max-cost", type=float, default=15.0)
    parser.add_argument("--max-minutes", type=float, default=45.0)
    args = parser.parse_args(argv)
    root = Path.cwd()
    instruction = args.instruction_file.read_text()
    conn = db.connect(root)
    try:
        task_id = start(conn, root, instruction)
        for event in watch(
            conn, task_id, max_cost=args.max_cost, max_minutes=args.max_minutes
        ):
            emit(event)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
