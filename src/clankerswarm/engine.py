"""The engine (record §6.1, §6.4 to §6.6): one background process per project that launches the
call workers, resumes them, closes their tabs, runs the bounds and the watchdog and hosts the
telemetry receiver.

Each `tick` runs `bounds.check` (the budget stop, the side effects held, the crash loops
quarantined, the watchdog's questions), then reads the store and acts on every call
(`spec/Calls.tla`'s engine actions):

- **queued** (or `starting`, left by an engine that died mid-launch): `Start` and `Resume` in
  one go: a tab of the project's workspace, the worker started in it (`--session-id <stored>`,
  the skill as its appended system prompt, the call's inputs as its first message); the host's
  failure fails the call with the host's error and asks the lead (`Fail`);
- **running or waiting, its worker gone**: a waiting worker whose wait has something is
  resumed (`--resume <same session>`) with what arrived as its prompt; a running one (died
  mid-turn) is resumed to go on; neither while a side effect it started and did not mark done
  waits for the lead's answer (`bounds.held`), which then goes into its prompt;
- **closed with a tab**: the tab is closed.

The lock (`engine.lock`, in `liveness`'s form: probed with a shared lock, held exclusively, taken
with a retry window) keeps it to one engine per project; `ensure_running` starts one, detached,
when none holds it.
"""

from __future__ import annotations

import os
import shlex
import sqlite3
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO

from clankerswarm import bounds, callhooks, calls, chaos, config, db, liveness, skills, telemetry
from clankerswarm.hosts import Host, HostError
from clankerswarm.paths import state_dir

LOCK_FILE = "engine.lock"
SETTINGS_FILE = "call-settings.json"
ENGINE_LOG = "engine.log"
WORKSPACE_LABEL = "clankerswarm calls"
PERMISSION_MODE = "auto"
# Seconds the engine lives on with no open call before it exits.
IDLE_EXIT_SECONDS = 300.0
# `CLANKERSWARM_ENGINE=off`: `ensure_running` starts nothing (the tests).
OFF_ENV = "CLANKERSWARM_ENGINE"
RESUMED_TEXT = (
    "Your session ended mid-turn and was resumed. Go on with your call from where it stands."
)

Report = Callable[[str], None]


class EngineLocked(Exception):
    """Another engine holds the project's lock."""


def lock_path(root: Path) -> Path:
    return liveness.lock_path(root, LOCK_FILE)


def hold_lock(root: Path) -> IO:
    """Take the engine's lock for the caller's life, its pid written in it; `EngineLocked` when
    another engine holds it. Waits out a probe's brief shared lock (`liveness.RUN_LOCK_WAIT`)."""
    try:
        handle = liveness.hold_run_lock(root, LOCK_FILE)
    except liveness.AlreadyRunning:
        raise EngineLocked(
            f"an engine already runs for {root} (pid {running_pid(root)})"
        ) from None
    handle.seek(0)
    handle.truncate()
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


def running_pid(root: Path) -> int | None:
    """The pid of the engine holding the lock, else None. Probed with a shared lock (probes
    never exclude each other); the pid is read only once the probe met the engine's exclusive
    lock."""
    if not liveness.is_live(root, LOCK_FILE):
        return None
    try:
        return int(lock_path(root).read_text().strip() or 0) or None
    except (OSError, ValueError):
        return None


def self_command() -> list[str]:
    """The running `clankerswarm` command, as argv words."""
    from clankerswarm.runner import self_command as quoted

    return shlex.split(quoted())


# What `_spawn` never hands `engine run`: the caller's worker mark (a worker's `call` starts the
# engine, and `engine run` refuses a worker), the roster's agent markers (the base strips them
# from anything not a roster agent; `engine run` refuses an agent), its telemetry and its Claude
# Code session.
ROSTER_MARKERS = ("CLANKERSWARM_AGENT", "CLANKERSWARM_ROLE", "CLANKERSWARM_AGENT_ID")
ENGINE_ENV_DROPPED = (
    "CLANKERSWARM_CALL",
    *ROSTER_MARKERS,
    "CLAUDE_CODE_ENABLE_TELEMETRY",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SSE_PORT",
    "CLAUDECODE",
)


def engine_env(env: dict[str, str]) -> dict[str, str]:
    """`env` without the caller's worker, roster, telemetry and session variables
    (`ENGINE_ENV_DROPPED`, every `OTEL_*`): the environment of a spawned engine."""
    return {
        k: v for k, v in env.items() if k not in ENGINE_ENV_DROPPED and not k.startswith("OTEL_")
    }


def _spawn(root: Path) -> int:
    """`clankerswarm engine run`, detached, its output in `log/engine.log`, in the caller's
    environment less its worker, telemetry and session variables (`engine_env`); its pid."""
    log_dir = state_dir(root) / "log"
    log_dir.mkdir(parents=True, exist_ok=True)
    with open(log_dir / ENGINE_LOG, "ab") as out:
        proc = subprocess.Popen(
            [*self_command(), "engine", "run"],
            cwd=root,
            env=engine_env(dict(os.environ)),
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            start_new_session=True,
        )
    return proc.pid


def ensure_running(root: Path) -> int:
    """The pid of the project's engine, started detached when none holds the lock (0: none,
    with `CLANKERSWARM_ENGINE=off`). Called by `call`, `await`, `answer` and `design`: the next
    command that finds it gone starts it again (record §6.6)."""
    if os.environ.get(OFF_ENV) == "off":
        return 0
    pid = running_pid(root)
    if pid is not None:
        return pid
    return _spawn(Path(root))


def write_settings(root: Path, command: str, provider) -> Path:
    """`<state>/call-settings.json`: the hooks every call worker gets with `--settings`."""
    from clankerswarm import runner

    return runner.write_settings(
        root, command, settings=provider.call_hook_settings(command), name=SETTINGS_FILE
    )


def first_message(call: calls.Call, conn: sqlite3.Connection) -> str:
    """The worker's first message: the call's inputs and its context list, the earlier calls'
    outcomes it names inlined (`calls.context_lines`)."""
    lines = [
        f"You are clankerswarm call {call.id} (skill {call.skill}, depth {call.depth}). "
        "Do the job your skill describes with these inputs, then return your outcome with "
        "`clankerswarm return '<json>'`.",
        "",
        "Inputs:",
    ]
    for name, value in call.inputs.items():
        lines += [f"## {name}", value]
    if call.context:
        lines += ["", "Context:", *calls.context_lines(conn, call)]
    return "\n".join(lines)


def tab_label(call: calls.Call) -> str:
    return f"#{call.id} {call.skill} d{call.depth}"


class Engine:
    def __init__(
        self,
        root: Path,
        host: Host,
        provider,
        clock: Callable[[], float] = time.monotonic,
        *,
        command: str | None = None,
        telemetry_port: int | None = None,
        report: Report | None = None,
    ) -> None:
        self.root = Path(root)
        self.host = host
        self.provider = provider
        self.clock = clock
        self.telemetry_port = telemetry_port
        self.report = report or (lambda line: db.append_log(self.root, ENGINE_LOG, line))
        if command is None:
            from clankerswarm.runner import self_command as quoted

            command = quoted()
        self.settings_file = write_settings(self.root, command, provider)
        self.conn: sqlite3.Connection = db.connect(self.root)
        self.workspace: str | None = None
        self._stopping = False

    # --- one pass ---------------------------------------------------------------------------

    def tick(self) -> None:
        try:
            bounds.check(self.conn, now=db.now_iso(), host=self.host,
                         config=config.load_config(self.root))
        except (config.ConfigError, calls.CallError, sqlite3.Error) as exc:
            self.report(f"bounds: {exc}")
        try:
            live = {agent.get("pane_id") for agent in self.host.agents()}
        except HostError as exc:
            self.report(f"host: {exc}")
            return
        rows = self.conn.execute(
            "SELECT id, status, host_tab, host_pane FROM calls"
            " WHERE status != 'closed' OR host_tab IS NOT NULL ORDER BY id"
        ).fetchall()
        for row in rows:
            try:
                self._act(row, live)
            except (HostError, calls.CallError, sqlite3.Error) as exc:
                self.report(f"call {row['id']}: {exc}")

    def _act(self, row: sqlite3.Row, live: set) -> None:
        call_id, status, pane = row["id"], row["status"], row["host_pane"]
        if status == "closed":
            self._close_tab(call_id, row["host_tab"])
            return
        if pane is not None and pane in live:
            if status == "starting":
                self._mark_started(call_id, resumed=False)
            return
        call = calls.get_call(self.conn, call_id)
        if bounds.held(self.conn, call_id):
            return  # a side effect started and not done: resumed once the lead answered
        if status in ("queued", "starting"):
            resume = call.session_id is not None and self.provider.session_exists(
                Path(call.worktree), call.session_id
            )
            self._resume(call, resume=resume, prompt=RESUMED_TEXT if resume else None)
            return
        if status == "waiting":
            wait = calls.open_wait(self.conn, call_id)
            got = calls.ready(self.conn, wait) if wait is not None else None
            if got is None:
                return  # nothing arrived: resumed once it has
            self._resume(call, resume=True, prompt=callhooks.format_ready(got))
            return
        self._resume(call, resume=True, prompt=RESUMED_TEXT)

    def _resume(self, call: calls.Call, *, resume: bool, prompt: str | None) -> None:
        """`_launch`, the lead's answer about a side effect the worker left unfinished first in
        a resume's prompt, marked delivered once the worker started."""
        answer = bounds.effect_answer(self.conn, call.id) if resume else None
        if answer is not None:
            prompt = f"{answer[1]}\n\n{prompt}"
        if self._launch(call, resume=resume, prompt=prompt) and answer is not None:
            bounds.deliver(self.conn, answer[0])

    # --- the host side ----------------------------------------------------------------------

    def _workspace(self) -> str | None:
        if self.workspace is not None and self.workspace in self.host.workspaces():
            return self.workspace
        label = f"{WORKSPACE_LABEL} · {self.root.name}"
        for workspace, name in self.host.workspaces().items():
            if name == label:
                self.workspace = workspace
                return workspace
        self.workspace = None
        return None

    def _env(self, call: calls.Call) -> dict[str, str]:
        env = {"CLANKERSWARM_CALL": str(call.id)}
        if self.telemetry_port is not None:
            env.update(
                telemetry.otel_env(self.telemetry_port, f"call-{call.id}", call.skill, call.id)
            )
        return env

    def _place(self, call: calls.Call) -> str:
        """The call's tab and pane (its own, kept when it still exists), stored; the pane."""
        row = self.conn.execute(
            "SELECT host_tab, host_pane FROM calls WHERE id = ?", (call.id,)
        ).fetchone()
        workspace = self._workspace()
        if row["host_tab"] is not None and workspace is not None and row["host_tab"] in {
            tab["tab_id"] for tab in self.host.tabs(workspace)
        }:
            return row["host_pane"]
        env, label = self._env(call), tab_label(call)
        if workspace is None:
            workspace, tab, pane = self.host.create_workspace(
                call.worktree, f"{WORKSPACE_LABEL} · {self.root.name}", env
            )
            self.workspace = workspace
            self.host.rename_tab(tab, label)
        else:
            tab, pane = self.host.create_tab(workspace, call.worktree, label, env)
        with db.write_tx(self.conn):
            self.conn.execute(
                "UPDATE calls SET host_tab = ?, host_pane = ? WHERE id = ?", (tab, pane, call.id)
            )
        return pane

    def _pane_hosts_agent(self, pane: str) -> bool:
        try:
            return any(agent.get("pane_id") == pane for agent in self.host.agents())
        except HostError:
            return False

    def _launch(self, call: calls.Call, *, resume: bool, prompt: str | None) -> bool:
        """Start the call's worker (fresh, or `--resume` of its stored session with `prompt`);
        whether it started (else the call failed)."""
        with db.write_tx(self.conn):
            self.conn.execute(
                "UPDATE calls SET status = 'starting' WHERE id = ? AND status = 'queued'",
                (call.id,),
            )
        chaos.point("engine.tick")
        pane = None
        try:
            skill_file = skills.resolve(Path(call.worktree), call.skill)
            model = config.model_for(self.root, call.tier)
            pane = self._place(call)
            args = self.provider.launch_args(
                role_file=skill_file,
                settings_file=self.settings_file,
                session_id=call.session_id,
                resume=resume,
                model=model,
                permission_mode=PERMISSION_MODE,
                first_prompt=prompt if resume else first_message(call, self.conn),
                effort=call.effort,
            )
            self.host.agent_start(f"call-{call.id}", self.provider.herdr_kind, pane, args)
        except (HostError, calls.CallError, config.ModelRefused) as exc:
            if isinstance(exc, HostError) and pane is not None and self._pane_hosts_agent(pane):
                self.report(f"call {call.id}: start reported {exc}, but its worker runs")
            else:
                self._fail(call, str(exc))
                return False
        self._mark_started(call.id, resumed=resume)
        self.report(f"call {call.id}: {'resumed' if resume else 'started'} in {pane}")
        return True

    def _mark_started(self, call_id: int, *, resumed: bool) -> None:
        """The call's worker came up: `running`, its restarts counted (each resume also stamped
        in `restarts`, the crash-loop window's)."""
        now = db.now_iso()
        with db.write_tx(self.conn):
            if resumed:
                self.conn.execute(
                    "INSERT INTO restarts(call, at) VALUES (?, ?)", (call_id, now)
                )
            self.conn.execute(
                "UPDATE calls SET status = CASE WHEN status IN ('queued', 'starting')"
                " THEN 'running' ELSE status END, started_at = IFNULL(started_at, ?),"
                " nudged = 0, restarts = restarts + ? WHERE id = ?",
                (now, 1 if resumed else 0, call_id),
            )

    def _fail(self, call: calls.Call, reason: str) -> None:
        """Fail the call (and every open call below it), ask the lead, close its tab."""
        calls.fail_and_ask(self.conn, call.id, reason)
        self.report(f"call {call.id}: failed: {reason}")
        row = self.conn.execute("SELECT host_tab FROM calls WHERE id = ?", (call.id,)).fetchone()
        self._close_tab(call.id, row["host_tab"])

    def _close_tab(self, call_id: int, tab: str | None) -> None:
        if tab is not None:
            try:
                self.host.close_tab(tab)
            except HostError as exc:
                self.report(f"call {call_id}: close tab {tab}: {exc}")
        with db.write_tx(self.conn):
            self.conn.execute(
                "UPDATE calls SET host_tab = NULL, host_pane = NULL WHERE id = ?", (call_id,)
            )

    # --- the process ------------------------------------------------------------------------

    def stop(self) -> None:
        """End `run` after the current pass."""
        self._stopping = True

    def _open_calls(self) -> int:
        return self.conn.execute(
            "SELECT count(*) FROM calls WHERE status != 'closed' OR host_tab IS NOT NULL"
        ).fetchone()[0]

    def run(
        self,
        interval: float = 1.0,
        *,
        idle_exit: float = IDLE_EXIT_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Hold the lock, host the telemetry receiver and tick every `interval` seconds, until
        `stop()` or `idle_exit` seconds without an open call. `EngineLocked` when another
        engine runs."""
        try:
            lock = hold_lock(self.root)
        except EngineLocked:
            self.conn.close()
            raise
        receiver = telemetry.Receiver(self.root)
        try:
            self.telemetry_port = receiver.start()
            idle_since: float | None = None
            while not self._stopping:
                self.tick()
                if self._open_calls():
                    idle_since = None
                else:
                    idle_since = self.clock() if idle_since is None else idle_since
                    if self.clock() - idle_since >= idle_exit:
                        break
                sleep(interval)
        finally:
            receiver.close()
            self.conn.close()
            lock.close()


def status(root: Path) -> dict:
    """Whether an engine runs (its pid) and how many calls are open."""
    pid = running_pid(root)
    conn = db.connect(root)
    try:
        open_calls = conn.execute(
            "SELECT count(*) FROM calls WHERE status != 'closed'"
        ).fetchone()[0]
    finally:
        conn.close()
    return {"running": pid is not None, "pid": pid, "open_calls": open_calls}
