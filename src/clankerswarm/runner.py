"""`clankerswarm run`: the swarm's lifetime (the lock, the reconcile loop, the orchestrator)."""

from __future__ import annotations

import json
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from clankerswarm import db, identity, liveness, messaging, reconcile, telemetry
from clankerswarm.config import Config, ConfigError, config_hash, load_config
from clankerswarm.hosts import HostError
from clankerswarm.paths import state_dir
from clankerswarm.providers import Provider, ProviderError, get_provider
from clankerswarm.reconcile import (
    AgentRow,
    CloseRoleWorkspace,
    CloseTab,
    CreateRoleWorkspace,
    HerdrView,
    Hire,
    MarkRetiring,
    NotifyBlocked,
    Relaunch,
    Rename,
    Retire,
)

EXIT_OK = 0
EXIT_REFUSED = 4

SETTINGS_FILE = "claude-settings.json"
RUN_LOG = "run.log"
ORCHESTRATOR = identity.ORCHESTRATOR
ORCHESTRATOR_CMD_ENV = "CLANKERSWARM_ORCHESTRATOR_CMD"
RESUME_PROMPT = "The swarm resumed. End your turn to receive work."

Report = Callable[[str], None]


class _Stop(Exception):
    """SIGTERM, or SIGINT before the orchestrator starts: shut the swarm down."""


def first_prompt(agent_id: str, role: str, repo: str) -> str:
    return (
        f"You are {agent_id}, a {role} in the clankerswarm swarm of {repo}. There is no user: "
        "you talk only through `clankerswarm send`. End your turn to receive work."
    )


def roles_dir(root: Path) -> Path:
    """The checkout's directory of role files."""
    return Path(root) / "clankerswarm" / "roles"


def role_file(root: Path, role: str) -> Path:
    return roles_dir(root) / f"{role}.md"


def self_command() -> str:
    """The running `clankerswarm` command by absolute path, shell-quoted, for the hooks."""
    argv0 = Path(sys.argv[0]) if sys.argv and sys.argv[0] else None
    if argv0 is not None and argv0.name == "clankerswarm" and argv0.is_file():
        return shlex.quote(str(argv0.absolute()))
    found = shutil.which("clankerswarm")
    if found:
        return shlex.quote(str(Path(found).absolute()))
    return shlex.join([sys.executable, "-m", "clankerswarm.cli"])


def write_settings(
    root: Path, command: str, *, settings: dict | None = None, name: str = SETTINGS_FILE
) -> Path:
    """`<state>/<name>` (`claude-settings.json`): `settings`, by default the hooks every roster
    agent gets with `--settings`; written only when its content changed."""
    path = state_dir(root) / name
    if settings is None:
        settings = get_provider("claude").hook_settings(command)
    content = json.dumps(settings, indent=2) + "\n"
    if not path.exists() or path.read_text() != content:
        path.write_text(content)
    return path


def _log_to_file(root: Path) -> Report:
    log_dir = state_dir(root) / "log"
    log_dir.mkdir(parents=True, exist_ok=True)

    def report(line: str) -> None:
        with open(log_dir / RUN_LOG, "a") as handle:
            handle.write(f"{db.now_iso()} {line}\n")

    return report


# --- the DB side --------------------------------------------------------------------------


def agent_rows(conn: sqlite3.Connection, notified: set[str] = frozenset()) -> list[AgentRow]:
    """Every agent member, retired ones included, as `reconcile.plan` reads them."""
    rows = conn.execute(
        "SELECT m.*, EXISTS(SELECT 1 FROM items i WHERE i.claimed_by = m.id "
        "AND i.status = 'claimed') AS busy FROM members m WHERE m.kind = 'agent'"
    ).fetchall()
    return [
        AgentRow(
            id=r["id"],
            role=r["role"],
            state=r["state"],
            has_open_item=bool(r["busy"]),
            title=r["title"],
            herdr_tab=r["herdr_tab"],
            herdr_pane=r["herdr_pane"],
            session_id=r["session_id"],
            blocked_notified=r["id"] in notified,
        )
        for r in rows
    ]


def _agent_row(conn: sqlite3.Connection, agent_id: str) -> AgentRow:
    return next(a for a in agent_rows(conn) if a.id == agent_id)


def role_workspaces(conn: sqlite3.Connection) -> dict[str, str | None]:
    return {r["name"]: r["herdr_workspace"] for r in conn.execute("SELECT * FROM roles")}


def _member(conn: sqlite3.Connection, agent_id: str) -> sqlite3.Row:
    return conn.execute("SELECT * FROM members WHERE id = ?", (agent_id,)).fetchone()


def _set_place(conn: sqlite3.Connection, agent_id: str, workspace, tab, pane) -> None:
    with db.write_tx(conn):
        conn.execute(
            "UPDATE members SET herdr_workspace = ?, herdr_tab = ?, herdr_pane = ? WHERE id = ?",
            (workspace, tab, pane, agent_id),
        )


def _add_agent_member(conn: sqlite3.Connection, agent_id: str, role: str, provider: str) -> None:
    """Insert the hired agent and subscribe it to the builtin topics, from now on.

    Its session id is stored only once its first launch succeeded (`apply`'s `launch`).
    """
    with db.write_tx(conn):
        conn.execute(
            "INSERT INTO members(id, kind, role, provider, session_id, state, created_at) "
            "VALUES (?, 'agent', ?, ?, NULL, 'active', ?)",
            (agent_id, role, provider, db.now_iso()),
        )
        latest = conn.execute("SELECT coalesce(max(id), 0) FROM messages").fetchone()[0]
        for topic in identity.DEFAULT_TOPICS:
            conn.execute(
                "INSERT OR IGNORE INTO subscriptions(member, topic, last_seen_id) VALUES (?, ?, ?)",
                (agent_id, topic, latest),
            )
        conn.execute(
            "INSERT OR IGNORE INTO direct_seen(member, last_seen_id) VALUES (?, 0)", (agent_id,)
        )


def _set_state(conn: sqlite3.Connection, agent_id: str, state: str) -> None:
    with db.write_tx(conn):
        conn.execute("UPDATE members SET state = ? WHERE id = ?", (state, agent_id))


def _ensure_orchestrator(conn: sqlite3.Connection) -> None:
    with db.write_tx(conn):
        identity._register(conn, ORCHESTRATOR, "orchestrator")


# --- the host side ------------------------------------------------------------------------


def host_view(host) -> HerdrView:
    """What the host (herdr, or the process host) shows now, for `reconcile.plan`."""
    tabs = host.tabs()
    return HerdrView(
        workspaces=set(host.workspaces()),
        tabs={t["tab_id"] for t in tabs},
        agents_by_pane={a["pane_id"]: a["agent_status"] for a in host.agents()},
        tab_labels={t["tab_id"]: t.get("label", "") for t in tabs},
    )


def apply(
    actions: Sequence[reconcile.Action],
    *,
    conn: sqlite3.Connection,
    root: Path,
    host,
    provider_for: Callable[[str], Provider],
    settings_file: Path,
    config: Config | None = None,
    report: Report | None = None,
    telemetry_port: int | None = None,
) -> None:
    """Carry out the planned actions; one that fails is reported and retried on the next pass.

    A role's workspace is created with its first agent, which takes the workspace's first tab;
    every other agent gets a tab of its own. Each tab carries all three environment variables,
    and with a `telemetry_port` the OpenTelemetry export to this run's receiver.
    """
    root = Path(root)
    repo = root.name
    config = config or Config()
    report = report or (lambda line: None)
    pending_workspace: set[str] = set()

    def launch(agent_id: str, role: str) -> None:
        """Resume the stored session when its transcript exists; else a fresh session, its id
        stored once the launch succeeded (a failed launch leaves nothing to resume).

        A start herdr reports failed while a Claude runs in the pane (held at a startup dialog:
        folder trust, a permission prompt) counts as done: its session is stored, and the
        blocked notice tells the owner. Nothing is ever started into a pane hosting an agent."""
        row = _member(conn, agent_id)
        role_cfg = config.roles.get(role)
        provider = provider_for(row["provider"] or (role_cfg.provider if role_cfg else "claude"))
        env = {
            "CLANKERSWARM_AGENT": "1",
            "CLANKERSWARM_ROLE": role,
            "CLANKERSWARM_AGENT_ID": agent_id,
        }
        if telemetry_port is not None:
            env.update(telemetry.otel_env(telemetry_port, agent_id, role))
        stored_session = row["session_id"]
        resume = stored_session is not None and provider.session_exists(root, stored_session)
        session_id = stored_session if resume else str(uuid.uuid4())
        label = reconcile.tab_label(_agent_row(conn, agent_id))
        stored = role_workspaces(conn).get(role)
        if role in pending_workspace or stored is None:
            workspace, tab, pane = host.create_workspace(root, f"{role} · {repo}", env)
            with db.write_tx(conn):
                conn.execute(
                    "INSERT INTO roles(name, herdr_workspace, next_n) VALUES (?, ?, 1) "
                    "ON CONFLICT(name) DO UPDATE SET herdr_workspace = excluded.herdr_workspace",
                    (role, workspace),
                )
            pending_workspace.discard(role)
            host.rename_tab(tab, label)
        elif row["herdr_tab"] is not None and row["herdr_tab"] in {
            t["tab_id"] for t in host.tabs(stored)
        }:
            workspace, tab, pane = stored, row["herdr_tab"], row["herdr_pane"]
            if _pane_hosts_agent(host, pane):
                report(f"{agent_id}: an agent already runs in pane {pane}; nothing started")
                return
        else:
            workspace = stored
            tab, pane = host.create_tab(workspace, root, label, env)
        _set_place(conn, agent_id, workspace, tab, pane)
        args = provider.launch_args(
            role_file=role_file(root, role),
            settings_file=settings_file,
            session_id=session_id,
            resume=resume,
            model=role_cfg.model if role_cfg else None,
            permission_mode=role_cfg.permission_mode if role_cfg else None,
            first_prompt=RESUME_PROMPT if resume else first_prompt(agent_id, role, repo),
        )
        try:
            host.agent_start(agent_id, provider.herdr_kind, pane, args)
        except HostError as exc:
            try:
                hosted = _pane_hosts_agent(host, pane)
            except HostError:
                hosted = False
            if not hosted:
                raise
            report(f"{agent_id}: start reported {exc}, but its agent runs in pane {pane}")
        if not resume:
            with db.write_tx(conn):
                conn.execute(
                    "UPDATE members SET session_id = ? WHERE id = ?", (session_id, agent_id)
                )

    for action in actions:
        try:
            if isinstance(action, CreateRoleWorkspace):
                pending_workspace.add(action.role)
            elif isinstance(action, Hire):
                agent_id = reconcile.next_agent_id(conn, action.role)
                role_cfg = config.roles.get(action.role)
                provider = role_cfg.provider if role_cfg else "claude"
                _add_agent_member(conn, agent_id, action.role, provider)
                launch(agent_id, action.role)
            elif isinstance(action, Relaunch):
                launch(action.agent_id, _member(conn, action.agent_id)["role"])
            elif isinstance(action, MarkRetiring):
                _set_state(conn, action.agent_id, "retiring")
            elif isinstance(action, Retire):
                _set_state(conn, action.agent_id, "retired")
            elif isinstance(action, CloseTab):
                row = _member(conn, action.agent_id)
                try:
                    host.close_tab(row["herdr_tab"])
                except HostError:
                    if row["herdr_tab"] in {t["tab_id"] for t in host.tabs()}:
                        raise
                _set_place(conn, action.agent_id, row["herdr_workspace"], None, None)
            elif isinstance(action, CloseRoleWorkspace):
                workspace = role_workspaces(conn).get(action.role)
                if workspace is not None:
                    try:
                        host.close_workspace(workspace)
                    except HostError:
                        if workspace in host.workspaces():
                            raise
                with db.write_tx(conn):
                    conn.execute(
                        "UPDATE roles SET herdr_workspace = NULL WHERE name = ?", (action.role,)
                    )
                    conn.execute(
                        "UPDATE members SET herdr_workspace = NULL, herdr_tab = NULL, "
                        "herdr_pane = NULL WHERE kind = 'agent' AND role = ?",
                        (action.role,),
                    )
            elif isinstance(action, Rename):
                host.rename_tab(_member(conn, action.agent_id)["herdr_tab"], action.label)
            elif isinstance(action, NotifyBlocked):
                _notify_blocked(conn, root, host, action.agent_id)
            report(f"done {action!r}")
        except (HostError, ProviderError, sqlite3.Error, messaging.MessagingError) as exc:
            report(f"failed {action!r}: {exc}")


def _pane_hosts_agent(host, pane: str | None) -> bool:
    """The host detects an agent (any status) in `pane`."""
    return pane is not None and any(a["pane_id"] == pane for a in host.agents())


def _notify_blocked(conn: sqlite3.Connection, root: Path, host, agent_id: str) -> None:
    """The host's notification for the owner and a direct message to the orchestrator."""
    row = _member(conn, agent_id)
    host.notify(
        f"clankerswarm: {agent_id} is blocked",
        f"{agent_id} waits on a permission prompt; answer it in its tab in {root.name}.",
    )
    _ensure_orchestrator(conn)
    source = identity.Source(
        member=agent_id,
        provider=row["provider"] or "unknown",
        provider_session=row["session_id"],
        provider_version=None,
        worktree=None,
        branch=None,
        cwd=str(root),
        herdr_pane=row["herdr_pane"],
        created_at=db.now_iso(),
    )
    messaging.post(
        conn,
        source,
        f"{agent_id} is blocked on a permission prompt; the owner answers it in its herdr tab.",
        to=ORCHESTRATOR,
    )


# --- the orchestrator ---------------------------------------------------------------------


def orchestrator_argv(
    conn: sqlite3.Connection, root: Path, provider: Provider | None = None
) -> list[str]:
    """Claude with the orchestrator's role file; its session id stored and resumed next time,
    when its transcript exists (the owner may have quit before a first message): else fresh."""
    provider = provider or get_provider("claude")
    _ensure_orchestrator(conn)
    row = _member(conn, ORCHESTRATOR)
    argv = ["claude", "--append-system-prompt-file", str(role_file(root, ORCHESTRATOR))]
    if row["session_id"] and provider.session_exists(root, row["session_id"]):
        return [*argv, "--resume", row["session_id"]]
    session_id = str(uuid.uuid4())
    with db.write_tx(conn):
        conn.execute(
            "UPDATE members SET session_id = ?, provider = 'claude' WHERE id = ?",
            (session_id, ORCHESTRATOR),
        )
    return [*argv, "--session-id", session_id]


def orchestrator_env(env: Mapping[str, str], telemetry_port: int | None = None) -> dict[str, str]:
    """The owner's environment as the orchestrator's: its ID set, the agents' markers removed;
    with a `telemetry_port`, the OpenTelemetry export to this run's receiver."""
    out = {k: v for k, v in env.items() if k not in ("CLANKERSWARM_AGENT", "CLANKERSWARM_ROLE")}
    out["CLANKERSWARM_AGENT_ID"] = ORCHESTRATOR
    if telemetry_port is not None:
        out.update(telemetry.otel_env(telemetry_port, ORCHESTRATOR, ORCHESTRATOR))
    return out


# --- the loop -----------------------------------------------------------------------------


class _Reconciler:
    """One reconcile pass at a time; the config re-read only when its bytes changed."""

    def __init__(
        self,
        conn,
        root: Path,
        host,
        settings_file: Path,
        report: Report,
        provider_for: Callable[[str], Provider] = get_provider,
        telemetry_port: int | None = None,
    ) -> None:
        self.conn, self.root, self.host = conn, Path(root), host
        self.provider_for = provider_for
        self.telemetry_port = telemetry_port
        self.settings_file, self.report = settings_file, report
        self.hash: str | None = None
        self.config = Config()
        self.usable = Config()
        self.notified: set[str] = set()
        self.skipped: set[str] = set()

    def _reload(self) -> None:
        current = config_hash(self.root)
        if current == self.hash:
            return
        self.hash = current
        try:
            self.config = load_config(self.root)
        except ConfigError as exc:
            self.report(f"clankerswarm.yaml: {exc}; keeping the previous configuration")
            return
        missing = [r for r in self.config.roles if not role_file(self.root, r).is_file()]
        for role in missing:
            self.report(f"role {role}: clankerswarm/roles/{role}.md is missing; role skipped")
        self.usable = Config(
            base=self.config.base,
            title_model=self.config.title_model,
            roles={n: r for n, r in self.config.roles.items() if n not in missing},
        )
        self.skipped = set(missing)

    def pass_(self) -> None:
        self._reload()
        skipped = self.skipped
        try:
            view = host_view(self.host)
        except HostError as exc:
            self.report(f"host: {exc}")
            return
        agents = [a for a in agent_rows(self.conn, self.notified) if a.role not in skipped]
        # A notice is sent once per blocking: forgotten when the agent is no longer blocked.
        self.notified &= {
            a.id for a in agents if view.agents_by_pane.get(a.herdr_pane or "") == "blocked"
        }
        workspaces = {r: w for r, w in role_workspaces(self.conn).items() if r not in skipped}
        actions = reconcile.plan(self.usable, agents, view, role_workspaces=workspaces)
        apply(
            actions,
            conn=self.conn,
            root=self.root,
            host=self.host,
            provider_for=self.provider_for,
            settings_file=self.settings_file,
            config=self.usable,
            report=self.report,
            telemetry_port=self.telemetry_port,
        )
        self.notified |= {a.agent_id for a in actions if isinstance(a, NotifyBlocked)}


def _refuse(text: str) -> int:
    print(f"clankerswarm: refused: {text}", file=sys.stderr)
    return EXIT_REFUSED


def _raise_stop(signum, frame) -> None:
    raise _Stop()


def _ignore(signum, frame) -> None:
    pass


def run(
    root: Path,
    env: Mapping[str, str],
    *,
    host,
    poll: float = 3.0,
    orchestrator_cmd: str | Sequence[str] | None = None,
    provider_for: Callable[[str], Provider] = get_provider,
) -> int:
    """The swarm's lifetime: live while this returns not; 0 once the orchestrator exits.

    `host` is `hosts.choose_host`'s pick (its refusals are made there). The OTLP receiver lives
    as long as this; on exit a host with a `shutdown()` (the process host) stops its agents."""
    root = Path(root)
    if env.get("CLANKERSWARM_AGENT") == "1":
        return _refuse("an agent never runs the swarm")
    try:
        lock = liveness.hold_run_lock(root)
    except liveness.AlreadyRunning as exc:
        return _refuse(str(exc))

    in_main = threading.current_thread() is threading.main_thread()
    previous = {}
    proc: subprocess.Popen | None = None
    conn = None
    receiver: telemetry.Receiver | None = None

    try:
        if in_main:
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous[sig] = signal.signal(sig, _raise_stop)
        conn = db.connect(root)
        to_file = _log_to_file(root)
        receiver = telemetry.Receiver(root)
        port = receiver.start()

        def loud(line: str) -> None:
            to_file(line)
            if line.startswith(("failed", "role ", "clankerswarm.yaml", "host")):
                print(f"clankerswarm: {line}", file=sys.stderr)

        settings_file = write_settings(root, self_command())
        reconciler = _Reconciler(conn, root, host, settings_file, loud, provider_for, port)
        reconciler.pass_()
        tab = env.get("HERDR_TAB_ID")
        if tab:
            try:
                host.rename_tab(tab, f"{ORCHESTRATOR} · {root.name}")
            except HostError as exc:
                loud(f"host: {exc}")

        cmd = orchestrator_cmd or env.get(ORCHESTRATOR_CMD_ENV)
        if cmd:
            argv = shlex.split(cmd) if isinstance(cmd, str) else list(cmd)
        else:
            argv = orchestrator_argv(conn, root, provider_for("claude"))
        _ensure_orchestrator(conn)
        # From here on the terminal is the orchestrator's: the passes only log to the file.
        reconciler.report = to_file
        if in_main:
            # The orchestrator shares this process group: a Ctrl-C in it (clearing its input)
            # reaches run too, and must not end the swarm. Its own exit does. A Python handler,
            # not SIG_IGN, so that the orchestrator does not inherit the ignore across exec.
            signal.signal(signal.SIGINT, _ignore)
        proc = subprocess.Popen(argv, cwd=root, env=orchestrator_env(env, port))
        while True:
            try:
                proc.wait(timeout=poll)
                break
            except subprocess.TimeoutExpired:
                pass
            try:
                reconciler.pass_()
            except Exception as exc:  # the loop outlives one bad pass; the next one retries
                to_file(f"failed pass: {exc!r}")
    except _Stop:
        pass
    finally:
        if in_main:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        shutdown = getattr(host, "shutdown", None)
        if callable(shutdown):
            shutdown()
        if receiver is not None:
            receiver.close()
        if conn is not None:
            conn.close()
        lock.close()
    return EXIT_OK
