"""The chaos runs (record §10.3) and the TLC trace replayer (record §10.4), in-process.

A chaos run plays the protocol scenario (a lead calls `parent`, which calls three children: one
that returns, one that asks the lead, one that marks a side effect; then it awaits them and
returns) on a seeded schedule: each round the seed picks one actor, the engine (a real
`Engine.tick` over a fake herdr), the scripted lead (the real `await --timeout 0` and `answer`
verbs, a reply per pattern) or one live worker (the scripted agent's next step: the real
`clankerswarm` verb run in-process, or the end of its turn through the real Stop hook). The
clock is the round (one second each), so a run is a function of its seed and its faults.

The faults are `clankerswarm.chaos`'s points, fired by hit (`{"point": name, "hit": n}`) and
played here: a worker killed (`worker.mid_turn`, `worker.between_effect_marks`,
`parent.while_children_run`: its tab's agent gone, resumed by the engine from its transcript),
the engine restarted (`engine.tick`), a Stop hook dying with its delivery (`hook.stop.deliver`),
a worker stalled for `STALL_ROUNDS` rounds (`worker.stall`), a `return` that never happens
(`worker.no_return`).

Beside the store the run records what it cannot show (`invariants.Seen`): each text that reaches
a worker (its launch's or resume's prompt, its SessionStart hook's context, played on every
launch as Claude does, its Stop hook's reasons) and each run of a side effect (its `started`
mark accepted, the worker does it).

The seeds are `CLANKERSWARM_CHAOS_SEED` (one run of that seed; with `--seeds n`, n from it) or
`--first` on; neither: 0 on.

Every run writes a trace, `{"seed", "faults" (the faults fired), "events", "breaks", "settled",
"outcomes"}`; `replay` runs the trace's seed and faults again, and must give its events back.

    python tests/chaos/run.py run [--seeds 50] [--first 0]   # traces into .cache/chaos/traces/
    CLANKERSWARM_CHAOS_SEED=17 python tests/chaos/run.py run  # seed 17 alone
    python tests/chaos/run.py replay <trace.json>

`TraceReplayer` plays the TLC traces (`tests/traces/*.ndjson`): each model action as the verb,
hook, engine step or bound that carries it, and the store's projection in the model's shape.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]
for _path in (TESTS, TESTS / "agent"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from chaos import invariants  # noqa: E402
from fakes import FakeHerdr, FakeProvider  # noqa: E402
from scripted_claude import MAX_IDLE_ENDS, TURN_ENDS, Agent  # noqa: E402

from clankerswarm import bounds, callhooks, calls, cli, config, db, engine  # noqa: E402
from clankerswarm import chaos as faults  # noqa: E402
from clankerswarm.herdr import HerdrError  # noqa: E402

REPO = TESTS.parent
CACHE = REPO / ".cache" / "chaos"
EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
LEAD = "lead-chaos"
MAX_ROUNDS = 4000
STALL_ROUNDS = 90
SEED_ENV = "CLANKERSWARM_CHAOS_SEED"
TURN_COST = 0.01

SCRIPT = {
    "parent": [
        {"call": "plain", "inputs": {"n": "1"}},
        {"call": "asker", "inputs": {"n": "2"}},
        {"call": "effector", "inputs": {"n": "3"}},
        {"await": "all"},
        {"return": {"outcome": "done"}},
    ],
    "plain": [{"return": {"outcome": "done"}}],
    "asker": [
        {"ask": "Which way?", "options": ["left", "right"], "recommended": 1},
        {"return": {"outcome": "done"}},
    ],
    "effector": [
        {"effect": "start", "what": "push"},
        {"effect": "done", "what": "push"},
        {"return": {"outcome": "done"}},
    ],
}
SCENARIO_CONFIG = (
    "watchdog:\n  idle_minutes: 1\n  crash_loop:\n    restarts: 3\n    window_minutes: 10\n"
)
# The scripted lead: the first pattern a question's text matches gives the reply.
LEAD_REPLIES = [
    (re.compile(r"side effect"), bounds.EFFECT_OPTIONS[0]),
    (re.compile(r"failed: "), calls.FAILED_OPTIONS[1]),
    (re.compile(r"budget"), bounds.BUDGET_OPTIONS[1]),
    (re.compile(r"idle|open calls"), "Let it go on."),
    (re.compile(r"."), "left"),
]
# The hits each point gets in an unfaulted scenario, at least: a seeded plan picks one of them.
HITS = {
    "worker.mid_turn": 2,
    "worker.between_effect_marks": 1,
    "engine.tick": 4,
    "hook.stop.deliver": 2,
    "parent.while_children_run": 3,
    "worker.stall": 4,
    "worker.no_return": 4,
}
KILLS = {"worker.mid_turn", "worker.between_effect_marks", "parent.while_children_run"}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def make_project(path: Path, skills: list[str], config_text: str) -> Path:
    """A fresh git project with the skills as its own agents and `config_text` as its
    `clankerswarm.yaml`."""
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "chaos@example.invalid")
    _git(path, "config", "user.name", "chaos")
    _git(path, "config", "commit.gpgsign", "false")
    (path / ".gitignore").write_text(".cache/\n")
    (path / "clankerswarm.yaml").write_text(config_text)
    for name in skills:
        skill = path / "clankerswarm" / "agents" / name / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(f"---\nname: {name}\n---\n")
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", "init")
    return path


class Sandbox:
    """The process state a run changes, and gives back: the environment, the working directory,
    the store's clock (`db.now_iso`, `calls.now_iso`) and the active chaos plan."""

    def __init__(self, workdir: Path, *, skills: list[str], config_text: str, script: dict,
                 plan: faults.Plan) -> None:
        self.workdir = Path(workdir)
        self.project = make_project(self.workdir / "project", skills, config_text)
        self.script = script
        self.plan = plan
        self.seconds = 0

    def now(self) -> datetime:
        return EPOCH + timedelta(seconds=self.seconds)

    def now_iso(self) -> str:
        return self.now().strftime("%Y-%m-%dT%H:%M:%SZ")

    def __enter__(self) -> Sandbox:
        self._env = dict(os.environ)
        self._cwd = os.getcwd()
        self._clock = (db.now_iso, calls.now_iso)
        self._plan = faults.activate(self.plan)
        for key in list(os.environ):
            if key.startswith(("CLANKERSWARM_", "CLAUDE", "AI_AGENT", "OTEL_", "SCRIPTED_")):
                del os.environ[key]
        os.environ.update({
            "CLANKERSWARM_ENGINE": "off",
            faults.ENV: "in-process",
            "SCRIPTED_AGENT_SCRIPT": json.dumps(self.script),
            "CLAUDE_CONFIG_DIR": str(self.workdir / "claude-config"),
        })
        self.base_env = dict(os.environ)
        os.chdir(self.project)
        db.now_iso = calls.now_iso = self.now_iso
        return self

    def __exit__(self, *exc) -> None:
        db.now_iso, calls.now_iso = self._clock
        faults.activate(self._plan)
        os.chdir(self._cwd)
        os.environ.clear()
        os.environ.update(self._env)

    @contextlib.contextmanager
    def environ(self, env: dict[str, str]):
        """`os.environ` is `env` for the block (a verb or a hook run in-process)."""
        saved = dict(os.environ)
        os.environ.clear()
        os.environ.update(env)
        try:
            yield
        finally:
            os.environ.clear()
            os.environ.update(saved)

    def verb(self, env: dict[str, str], *args: str) -> dict:
        """A `clankerswarm` verb, in-process, in `env`: its exit and its JSON."""
        out, err = io.StringIO(), io.StringIO()
        with self.environ(env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        try:
            data = json.loads(out.getvalue()) if out.getvalue().strip() else {}
        except ValueError:
            data = {}
        return {"exit": code, **(data if isinstance(data, dict) else {})}

    def spend(self, conn, call_id: int, usd: float) -> None:
        """One turn's usage event of the call, at the clock."""
        with db.write_tx(conn):
            conn.execute(
                "INSERT INTO usage(ts, kind, call, cost_usd) VALUES (?, 'api_request', ?, ?)",
                (self.now_iso(), call_id, usd),
            )


class SimHerdr(FakeHerdr):
    """The fake herdr, telling the run when an agent starts or its tab closes; `fail_next`
    fails the next agent start."""

    def __init__(self, started=None, gone=None) -> None:
        super().__init__()
        self.started = started or (lambda pane, args, env: None)
        self.gone = gone or (lambda pane: None)
        self.fail_next = False

    def agent_start(self, name, kind, pane, args, timeout_ms=90000) -> None:
        if self.fail_next:
            self.fail_next = False
            self.calls.append(("agent_start", name, kind, pane, list(args)))
            raise HerdrError("agent start failed")
        super().agent_start(name, kind, pane, args, timeout_ms)
        tab = next(row for row in self.tab_rows.values() if row["pane_id"] == pane)
        self.started(pane, list(args), dict(tab["env"]))

    def close_tab(self, tab: str) -> None:
        pane = self.tab_rows.get(tab, {}).get("pane_id")
        super().close_tab(tab)
        if pane is not None:
            self.gone(pane)

    def live_panes(self) -> set[str]:
        return set(self.agent_rows)


class SimWorker(Agent):
    """The scripted agent, one action at a time: its verbs and its Stop hook run in-process."""

    def __init__(self, run: ChaosRun, pane: str, argv: list[str], tab_env: dict) -> None:
        super().__init__(argv, run.box.project)
        self.run_ = run
        self.pane = pane
        self.env.update(tab_env)
        self.call = int(tab_env["CLANKERSWARM_CALL"])
        self.ending = False
        self.stop_hook_active = False
        self.idle_ends = 0
        self.stalled = 0
        if self.flags["resume"]:
            self._replay()
        self._session_start()
        if self.flags["prompt"] is not None:
            self._reached("prompt", self.flags["prompt"])
        self._user(self.flags["prompt"] or "")

    def _reached(self, channel: str, text: str) -> None:
        self.run_.seen.inputs.setdefault(self.call, []).append((channel, text))

    def _session_start(self) -> None:
        """The SessionStart hook, as Claude runs it on a launch and a resume: its context."""
        payload = {
            "session_id": self.session,
            "transcript_path": str(self.transcript),
            "cwd": str(self.cwd),
            "hook_event_name": "SessionStart",
            "source": "resume" if self.flags["resume"] else "startup",
        }
        box = self.run_.box
        with box.environ(self.env):
            out = callhooks.session_start(payload, self.env, box.project)
        context = (json.loads(out).get("hookSpecificOutput") or {}).get("additionalContext") \
            if out else None
        if context:
            self._reached("session_start", context)

    def _verb(self, *args: str) -> dict:
        return self.run_.box.verb(self.env, *args)

    def act(self) -> tuple[str, bool]:
        """One action: its event, and whether the worker goes on (else its process ended)."""
        if self.stalled:
            self.stalled -= 1
            return "stalled", True
        if self.ending:
            return self._end_turn_once()
        n = self.next_step
        if n >= len(self.steps):
            self.idle_ends += 1
            if self.idle_ends > MAX_IDLE_ENDS:
                return "gave up", False
            self._assistant("Nothing left to do.")
            self.ending = True
            return "nothing left", True
        step = self.steps[n]
        kind = next(iter(step), "end")
        if kind == "crash":
            self._assistant(f"step {n}: crash", n, {"crash": True})
            return f"step {n} crash", False
        starts = kind == "effect" and step["effect"] == "start"
        try:
            result = self._step(n, step)
        except faults.Fault as fault:
            if fault.name == "worker.between_effect_marks" and starts:
                self._effect_ran(step["what"])  # its mark is in: it may have run
            if fault.name == "worker.stall":
                self.stalled = STALL_ROUNDS
                return f"step {n} {kind} stalls", True
            if fault.name == "worker.no_return":
                result = {"exit": 1, "dropped": True}
            elif fault.name in KILLS:
                return f"step {n} {kind} killed", False
            else:
                raise
        if starts and result.get("exit") == 0:
            self._effect_ran(step["what"])
        self.next_step = n + 1
        self._assistant(f"step {n}: {kind}", n, result)
        if kind in TURN_ENDS:
            self.ending = True
        shown = {k: v for k, v in result.items() if k != "next"}
        return f"step {n} {kind} {json.dumps(shown, sort_keys=True)}", True

    def _effect_ran(self, what: str) -> None:
        runs = self.run_.seen.effect_runs
        runs[(self.call, what)] = runs.get((self.call, what), 0) + 1

    def _end_turn_once(self) -> tuple[str, bool]:
        payload = {
            "session_id": self.session,
            "transcript_path": str(self.transcript),
            "cwd": str(self.cwd),
            "hook_event_name": "Stop",
            "stop_hook_active": self.stop_hook_active,
        }
        box = self.run_.box
        try:
            with box.environ(self.env):
                out = callhooks.stop(payload, self.env, box.project, give_up_after=0,
                                     sleep=lambda seconds: None)
        except faults.Fault:
            return "stop hook died", False
        reason = json.loads(out).get("reason") if out else None
        if reason == callhooks.STILL_WAITING_TEXT:
            return "held", True  # the hook holds the session until its wait has something
        box.spend(self.run_.conn, self.call, TURN_COST)
        if reason is None:
            return "stopped", False
        self._reached("stop", reason)
        self._user(reason)
        self.stop_hook_active = True
        self.ending = False
        lines = reason.splitlines()
        return f"blocked: {lines[1] if len(lines) > 1 else reason}", True


class ChaosRun:
    def __init__(self, seed: int, fault_list: list[dict], workdir: Path) -> None:
        self.seed = seed
        self.events: list[str] = []
        self.round = 0
        self.plan = faults.Plan(fault_list, on_fire=self._fired)
        self.box = Sandbox(workdir, skills=sorted(SCRIPT), config_text=SCENARIO_CONFIG,
                           script=SCRIPT, plan=self.plan)
        self.host = SimHerdr(self._started, self._gone)
        self.provider = FakeProvider()
        self.workers: dict[str, SimWorker] = {}
        self.root: int | None = None
        self.reports: list[str] = []
        self.seen = invariants.Seen()

    def _event(self, text: str) -> None:
        self.events.append(f"{self.round} {text}")

    def _fired(self, fired: dict) -> None:
        self._event(f"fault {fired['point']} hit {fired['hit']} call {fired['call']}")

    def _started(self, pane: str, args: list[str], env: dict) -> None:
        worker = SimWorker(self, pane, args, env)
        self.provider.sessions.add(worker.session)
        self.workers[pane] = worker
        self._event(f"call {worker.call} {'resumed' if worker.flags['resume'] else 'started'}")

    def _gone(self, pane: str) -> None:
        self.workers.pop(pane, None)

    def _engine(self) -> engine.Engine:
        return engine.Engine(self.box.project, self.host, self.provider, command="clankerswarm",
                             report=self.reports.append)

    # --- the actors -------------------------------------------------------------------------

    def _tick(self) -> None:
        try:
            self.engine.tick()
        except faults.Fault as fault:
            self._event(f"engine died at {fault.name}: restarted")
            self.engine.conn.close()
            self.engine = self._engine()

    def _lead(self) -> None:
        env = self.box.base_env
        if self.root is None:
            got = self.box.verb(env, "call", "parent", "--input", "brief=the brief",
                                "--lead", LEAD, "--json")
            self.root = got["call"]
            self._event(f"lead called {self.root}")
            return
        got = self.box.verb(env, "await", str(self.root), "--lead", LEAD, "--timeout", "0",
                            "--json")
        closed = [c["call"] for c in got.get("closed") or []]
        asked = [q for q in got.get("questions") or [] if "answer" not in q]
        if closed or asked:
            self._event(f"lead got closed {closed} questions {[q['id'] for q in asked]}")
        for question in asked:
            reply = next(r for pattern, r in LEAD_REPLIES if pattern.search(question["text"]))
            answered = self.box.verb(env, "answer", str(question["id"]), reply, "--lead", LEAD,
                                     "--json")
            self._event(f"lead answered {question['id']} ({question['kind']}): exit "
                        f"{answered['exit']}")

    def _worker(self, pane: str) -> None:
        worker = self.workers[pane]
        event, goes_on = worker.act()
        self._event(f"call {worker.call}: {event}")
        if not goes_on:
            self.host.kill_agent(pane)
            self.workers.pop(pane, None)

    # --- the run ----------------------------------------------------------------------------

    def settled(self) -> bool:
        if self.root is None or self.workers or self.host.tab_rows:
            return False
        open_calls = self.conn.execute(
            "SELECT count(*) FROM calls WHERE status != 'closed'"
        ).fetchone()[0]
        unanswered = self.conn.execute(
            "SELECT count(*) FROM questions WHERE answered = 0"
        ).fetchone()[0]
        return open_calls == 0 and unanswered == 0

    def go(self) -> dict:
        rng = random.Random(self.seed)
        with self.box:
            self.conn = db.connect(self.box.project)
            self.engine = self._engine()
            try:
                settled = False
                while self.round < MAX_ROUNDS:
                    self.round += 1
                    self.box.seconds = self.round
                    actors = ["engine", "lead", *sorted(self.workers)]
                    actor = rng.choice(actors)
                    if actor == "engine":
                        self._tick()
                    elif actor == "lead":
                        self._lead()
                    else:
                        self._worker(actor)
                    if self.settled():
                        settled = True
                        break
                breaks = invariants.check(self.conn, self.seen)
                if not settled:
                    breaks.append(f"the run did not settle in {MAX_ROUNDS} rounds")
                outcomes = {
                    row["skill"]: json.loads(row["outcome"]).get("outcome")
                    for row in self.conn.execute(
                        "SELECT skill, outcome FROM calls WHERE outcome IS NOT NULL ORDER BY id"
                    )
                }
            finally:
                self.engine.conn.close()
                self.conn.close()
        return {
            "seed": self.seed,
            "faults": list(self.plan.fired),
            "events": self.events,
            "breaks": breaks,
            "settled": settled,
            "outcomes": outcomes,
        }


def run(seed: int, faults: list[dict], workdir: Path) -> dict:
    """One chaos run of the scenario: its trace."""
    return ChaosRun(seed, faults, Path(workdir)).go()


def replay(trace: dict, workdir: Path) -> dict:
    """The trace's seed and faults run again: a new trace, whose events must be the trace's."""
    plan = [{"point": f["point"], "hit": f["hit"]} for f in trace["faults"]]
    return run(trace["seed"], plan, workdir)


def plan_for(seed: int) -> list[dict]:
    """The seed's faults: a kind in turn (`seed` modulo the kinds) at a seeded hit, and every
    other seed a second fault of a seeded kind."""
    rng = random.Random(seed)
    kind = faults.FAULTS[seed % len(faults.FAULTS)]
    out = [{"point": kind, "hit": rng.randint(1, HITS[kind])}]
    if rng.random() < 0.5:
        other = rng.choice([k for k in faults.FAULTS if k != kind])
        out.append({"point": other, "hit": rng.randint(1, HITS[other])})
    return out


# --- the TLC traces -----------------------------------------------------------------------------

TRACE_CONFIG = "watchdog:\n  crash_loop:\n    restarts: 1\n    window_minutes: 600\n"
TRACE_SKILL = "worker"


class TraceReplayer:
    """A TLC trace's actions against the real store (record §10.4): `apply` one, `project` the
    store as the model's state (`tla.project`'s shape)."""

    def __init__(self, workdir: Path) -> None:
        self.plan = faults.Plan([])
        self.box = Sandbox(Path(workdir), skills=[TRACE_SKILL], config_text=TRACE_CONFIG,
                           script={}, plan=self.plan)
        self.host = SimHerdr()
        self.provider = FakeProvider()
        self.ids: dict[str, int] = {}
        self.names: dict[int, str] = {}
        self.engine: engine.Engine | None = None

    def __enter__(self) -> TraceReplayer:
        self.box.__enter__()
        self.conn = db.connect(self.box.project)
        self.cfg = config.load_config(self.box.project)
        return self

    def __exit__(self, *exc) -> None:
        if self.engine is not None:
            self.engine.conn.close()
        self.conn.close()
        self.box.__exit__(*exc)

    def _new_engine(self) -> engine.Engine:
        return engine.Engine(self.box.project, self.host, self.provider, command="clankerswarm",
                             report=lambda line: None)

    def _env(self, name: str) -> dict[str, str]:
        if name == "lead":
            return dict(self.box.base_env)
        call = calls.get_call(self.conn, self.ids[name])
        return {**self.box.base_env, "CLANKERSWARM_CALL": str(call.id),
                "CLAUDE_CODE_SESSION_ID": call.session_id or ""}

    def _verb(self, name: str, *args: str) -> dict:
        got = self.box.verb(self._env(name), *args)
        assert got["exit"] == 0, f"{name}: clankerswarm {' '.join(args)}: exit {got['exit']}"
        return got

    def _row(self, name: str):
        return self.conn.execute("SELECT * FROM calls WHERE id = ?", (self.ids[name],)).fetchone()

    def _pane(self, name: str) -> str | None:
        return self._row(name)["host_pane"]

    def _act(self, name: str) -> None:
        row = self._row(name)
        assert self.engine is not None, "the engine acts while dead"
        self.engine._act(row, self.host.live_panes())

    def _question(self, qname: str) -> int:
        call, kind = qname.split("/")
        row = self.conn.execute(
            "SELECT id FROM questions WHERE asker = ? AND kind = ?", (self.ids[call], kind)
        ).fetchone()
        assert row is not None, f"no question {qname}"
        return row["id"]

    def _hook(self, name: str) -> str:
        env = self._env(name)
        with self.box.environ(env):
            return callhooks.stop({"hook_event_name": "Stop"}, env, self.box.project,
                                  give_up_after=0, sleep=lambda seconds: None)

    def apply(self, action: str, args: dict) -> None:
        self.box.seconds += 1
        getattr(self, f"_do_{action}")(args)

    def _do_Init(self, args: dict) -> None:  # noqa: N802 - the model's action names
        self.engine = self._new_engine()

    def _do_Call(self, args: dict) -> None:  # noqa: N802
        caller, key, name = args["caller"], args["key"], args["call"]
        extra = ["--lead", LEAD, "--budget", "2"] if caller == "lead" else []
        got = self._verb(caller, "call", TRACE_SKILL, "--input", f"key={key}", *extra, "--json")
        assert got["reattached"] == args["reattached"], f"Call {args}: got {got}"
        if not args["reattached"]:
            self.ids[name], self.names[got["call"]] = got["call"], name
        assert got["call"] == self.ids[name], f"Call {args}: got {got}"

    def _do_Await(self, args: dict) -> None:  # noqa: N802
        on = [str(self.ids[c]) for c in args["on"]]
        mode = ["--any"] if args["mode"] == "any" else []
        if args["waiter"] == "lead":
            calls.register_wait(self.conn, waiter=None, lead=LEAD,
                                on=[int(c) for c in on], mode=args["mode"])
        else:
            self._verb(args["waiter"], "await", *on, *mode, "--json")

    def _do_Wake(self, args: dict) -> None:  # noqa: N802
        waiter = args["waiter"]
        if waiter == "lead":
            wait = self.conn.execute(
                "SELECT max(id) FROM waits WHERE waiter IS NULL AND lead = ?", (LEAD,)
            ).fetchone()[0]
            assert calls.ready(self.conn, wait) is not None, "the lead's wait had nothing"
            return
        out = self._hook(waiter)
        reason = json.loads(out).get("reason") if out else None
        assert reason and reason != callhooks.STILL_WAITING_TEXT, f"Wake {waiter}: {out!r}"

    def _do_Return(self, args: dict) -> None:  # noqa: N802
        name = args["call"]
        self._verb(name, "return", json.dumps({"outcome": "ok"}), "--json")
        self.box.spend(self.conn, self.ids[name], 1.0)
        assert self._hook(name) == "", "the Stop hook held a returned call"
        self.host.kill_agent(self._pane(name))

    def _do_Ask(self, args: dict) -> None:  # noqa: N802
        name = args["call"]
        self._verb(name, "ask", "Which way?", "--json")
        self.box.spend(self.conn, self.ids[name], 1.0)

    def _do_Answer(self, args: dict) -> None:  # noqa: N802
        self._verb("lead", "answer", str(self._question(args["question"])), "yes", "--lead",
                   LEAD, "--json")

    def _do_EffectStart(self, args: dict) -> None:  # noqa: N802
        self._verb(args["call"], "effect", "start", "push", "--json")

    def _do_EffectDone(self, args: dict) -> None:  # noqa: N802
        self._verb(args["call"], "effect", "done", "push", "--json")

    def _do_Crash(self, args: dict) -> None:  # noqa: N802
        process = args["process"]
        if process == "engine":
            self.engine.conn.close()
            self.engine = None
        else:
            self.host.kill_agent(self._pane(process))

    def _do_Restart(self, args: dict) -> None:  # noqa: N802
        self.engine = self._new_engine()

    def _do_Start(self, args: dict) -> None:  # noqa: N802
        self.plan.arm("engine.tick")
        try:
            self._act(args["call"])
        except faults.Fault:
            return
        raise AssertionError(f"Start {args['call']}: the engine did not reach the launch")

    def _do_Resume(self, args: dict) -> None:  # noqa: N802
        self._act(args["call"])

    def _do_HoldResume(self, args: dict) -> None:  # noqa: N802
        created = bounds._effects(self.conn, [self._row(args["call"])], self.box.now_iso())
        assert len(created) == 1, f"HoldResume {args}: {created}"

    def _do_Fail(self, args: dict) -> None:  # noqa: N802
        name = args["call"]
        row = self._row(name)
        if row["status"] == "starting":
            self.host.fail_next = True
            self._act(name)
            return
        bounds._crash_loops(self.conn, self.host, self.cfg, self.box.now(), [row])

    def _do_StopTree(self, args: dict) -> None:  # noqa: N802
        bounds._budget(self.conn, self.host, self.cfg, self.box.now_iso())

    def project(self) -> dict:
        """The store as `tla.project` shapes a model state."""
        live = self.host.live_panes()
        out: dict = {"calls": {}, "waits": {}, "questions": {}, "effects": {}, "spent": {},
                     "alive": {"lead": True, "engine": self.engine is not None}}
        for row in self.conn.execute("SELECT * FROM calls ORDER BY id"):
            name = self.names[row["id"]]
            outcome = "none"
            if row["outcome"] is not None:
                failed = json.loads(row["outcome"]).get("outcome") == "failed"
                outcome = "failed" if failed else "ok"
            out["calls"][name] = {
                "status": row["status"],
                "parent": "lead" if row["parent"] is None else self.names[row["parent"]],
                "root": self.names[row["root"]],
                "key": json.loads(row["inputs"])["key"],
                "outcome": outcome,
                "restarts": row["restarts"],
            }
            effect = self.conn.execute(
                "SELECT state FROM effects WHERE call = ?", (row["id"],)
            ).fetchone()
            out["effects"][name] = {"state": effect["state"] if effect else "none"}
            out["alive"][name] = row["host_pane"] is not None and row["host_pane"] in live
            if row["root"] == row["id"]:
                out["spent"][name] = int(round(calls.tree_cost(self.conn, row["id"])))
        qnames: dict[int, str] = {}
        for row in self.conn.execute("SELECT * FROM questions ORDER BY id"):
            qname = f"{self.names[row['asker']]}/{row['kind']}"
            qnames[row["id"]] = qname
            out["questions"][qname] = {
                "asker": self.names[row["asker"]],
                "root": self.names[row["root"]],
                "answered": bool(row["answered"]),
                "delivered": bool(row["delivered"]),
            }
        for row in self.conn.execute("SELECT * FROM waits ORDER BY id"):
            waiter = "lead" if row["waiter"] is None else self.names[row["waiter"]]
            on = [self.names[c] for c in json.loads(row["on_calls"])]
            on += [qnames[q] for q in json.loads(row["on_questions"])]
            out["waits"][waiter] = {
                "waiter": waiter,
                "on": sorted(on),
                "mode": row["mode"],
                "delivered": bool(row["delivered"]),
                "satisfied": bool(row["satisfied"]),
            }
        return out


# --- the command line ---------------------------------------------------------------------------


def _write(trace: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(trace, indent=1) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="chaos")
    sub = parser.add_subparsers(dest="command", required=True)
    go = sub.add_parser("run", help="seeded chaos runs, each trace into .cache/chaos/traces/")
    go.add_argument("--seeds", type=int, default=None,
                    help="how many seeds (default: 1 with CLANKERSWARM_CHAOS_SEED, else 50)")
    go.add_argument("--first", type=int, default=None,
                    help="the first seed (default: CLANKERSWARM_CHAOS_SEED, else 0)")
    again = sub.add_parser("replay", help="run a trace's seed and faults again; exact or red")
    again.add_argument("trace", type=Path)
    args = parser.parse_args(argv)

    if args.command == "replay":
        trace = json.loads(args.trace.read_text())
        got = replay(trace, CACHE / "work" / "replay")
        exact = got["events"] == trace["events"]
        print(f"replay {args.trace}: {'exact' if exact else 'events differ'}, "
              f"{len(got['breaks'])} breaks")
        for line in got["breaks"]:
            print(f"  {line}")
        return 0 if exact and not got["breaks"] else 1

    env_seed = os.environ.get(SEED_ENV)
    if env_seed is not None:
        try:
            env_seed = int(env_seed)
        except ValueError:
            parser.error(f"{SEED_ENV}={env_seed!r} is not a seed (an integer)")
    first = args.first if args.first is not None else (env_seed or 0)
    seeds = args.seeds if args.seeds is not None else (50 if env_seed is None else 1)
    red = 0
    for seed in range(first, first + seeds):
        trace = run(seed, plan_for(seed), CACHE / "work" / str(seed))
        path = CACHE / "traces" / f"{seed:04d}.json"
        _write(trace, path)
        fired = ", ".join(f"{f['point']}#{f['hit']}" for f in trace["faults"]) or "none fired"
        state = "red" if trace["breaks"] else "green"
        print(f"seed {seed}: {state} ({fired}; {len(trace['events'])} events) {path}")
        for line in trace["breaks"]:
            print(f"  {line}")
        red += bool(trace["breaks"])
    print(f"{seeds} runs, {red} red")
    return 1 if red else 0


if __name__ == "__main__":
    sys.exit(main())
