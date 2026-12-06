"""The fault points of the chaos runs (record §10.3), active only with `CLANKERSWARM_CHAOS`.

`point(name)` sits at a seam of the engine, the call verbs and the hooks. Without
`CLANKERSWARM_CHAOS` in the environment it does nothing. With it, the active plan (set in this
process by `activate`, else read from the variable: inline JSON or a file's path) counts the
hits of each point and fires a fault on the hit it names:
`{"faults": [{"point": "<name>", "hit": n, "do": "raise"|"kill"|"exit"|"stall", "seconds": s}]}`.

- `raise` (the default): `Fault`, a `BaseException`, so that no `except Exception` of the code
  swallows it; the in-process chaos runs (`tests/chaos/run.py`) catch it and play the fault
  (a worker killed, the engine restarted, a delivery dropped);
- `kill`: the worker's whole process group killed (`SIGKILL`); outside a worker
  (`CLANKERSWARM_CALL` unset) it raises instead;
- `exit`: this process ends at once, exit 1;
- `stall`: this process sleeps `seconds` (default 5), then goes on.

A plan read from the variable counts the hits of its own process only.

The points (`FAULTS`):

- `worker.mid_turn`: a worker's `await` or `ask`, before it writes (calls.py);
- `worker.between_effect_marks`: a side effect's `started` committed, before its `done`;
- `engine.tick`: the engine's launch of a worker, the call `starting`, before the host starts it
  (engine.py): the engine dies mid-tick;
- `hook.stop.deliver`: the Stop hook took a satisfied wait and dies before handing it over
  (callhooks.py);
- `parent.while_children_run`: a worker's call of a child committed, before the verb answers;
- `worker.stall`: a worker's `return`, before it writes: the worker stalls;
- `worker.no_return`: a worker's `return`, before it writes: the worker ends without returning.
"""

from __future__ import annotations

import json
import os
import signal
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path

ENV = "CLANKERSWARM_CHAOS"
FAULTS = (
    "worker.mid_turn",
    "worker.between_effect_marks",
    "engine.tick",
    "hook.stop.deliver",
    "parent.while_children_run",
    "worker.stall",
    "worker.no_return",
)
ACTIONS = ("raise", "kill", "exit", "stall")
STALL_SECONDS = 5.0


class Fault(BaseException):  # noqa: N818 - a fault fired, not an error of the code
    """A fault fired at a point (`do: raise`)."""

    def __init__(self, name: str, hit: int) -> None:
        super().__init__(f"chaos: {name} (hit {hit})")
        self.name = name
        self.hit = hit


class ChaosError(Exception):
    """A plan that is not one."""


class Plan:
    """The faults to fire, the hits counted per point and the faults fired."""

    def __init__(self, faults: list[dict], on_fire: Callable[[dict], None] | None = None):
        for fault in faults:
            if fault.get("point") not in FAULTS:
                raise ChaosError(f"no fault point {fault.get('point')!r}")
            if fault.get("do", "raise") not in ACTIONS:
                raise ChaosError(f"fault action {fault.get('do')!r}: one of {', '.join(ACTIONS)}")
            if not isinstance(fault.get("hit"), int) or fault["hit"] < 1:
                raise ChaosError(f"fault {fault['point']}: `hit` must be a positive integer")
        self.faults = [dict(fault) for fault in faults]
        self.hits: Counter[str] = Counter()
        self.fired: list[dict] = []
        self.on_fire = on_fire

    def arm(self, name: str, do: str = "raise") -> None:
        """Fire `name` on its next hit."""
        self.faults.append({"point": name, "hit": self.hits[name] + 1, "do": do})

    def hit(self, name: str) -> dict | None:
        """Count a hit of `name`; the fault it fires, else None."""
        self.hits[name] += 1
        for fault in self.faults:
            if fault["point"] == name and fault["hit"] == self.hits[name]:
                fired = {"point": name, "hit": fault["hit"],
                         "call": os.environ.get("CLANKERSWARM_CALL")}
                self.fired.append(fired)
                if self.on_fire is not None:
                    self.on_fire(fired)
                return fault
        return None


_plan: Plan | None = None


def activate(plan: Plan | None) -> Plan | None:
    """Make `plan` this process's (None: back to the variable's); the previous one."""
    global _plan
    previous, _plan = _plan, plan
    return previous


def _from_env(value: str) -> Plan:
    text = value if value.lstrip().startswith("{") else Path(value).read_text()
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ChaosError(f"{ENV}: not JSON: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("faults", []), list):
        raise ChaosError(f"{ENV}: expected {{\"faults\": [...]}}")
    return Plan(data.get("faults", []))


def point(name: str) -> None:
    """A fault point: nothing without `CLANKERSWARM_CHAOS`; else the plan's fault on its hit."""
    value = os.environ.get(ENV)
    if not value:
        return
    global _plan
    if _plan is None:
        _plan = _from_env(value)
    fault = _plan.hit(name)
    if fault is None:
        return
    do = fault.get("do", "raise")
    if do == "stall":
        time.sleep(float(fault.get("seconds", STALL_SECONDS)))
        return
    if do == "exit":
        os._exit(1)
    if do == "kill" and os.environ.get("CLANKERSWARM_CALL"):
        os.killpg(os.getpgrp(), signal.SIGKILL)
    raise Fault(name, fault["hit"])
