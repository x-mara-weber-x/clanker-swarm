"""Where the swarm's agents live: a `Host` (herdr, or plain `claude -p` subprocesses).

`runner` and `reconcile` talk to the surface of `herdr.Herdr` (workspaces, tabs, panes, agents);
the process host carries it with synthetic ids: `proc:<role>` per role, `proc:<agent>` for an
agent's tab and pane.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import IO, Protocol, runtime_checkable

from clankerswarm.db import append_log
from clankerswarm.paths import state_dir

HOST_CHOICES = ("herdr", "process")
PREFIX = "proc:"
KILL_AFTER = 10.0
HOST_LOG = "host.log"
PRINT_ARGS = ("-p", "--output-format", "stream-json", "--verbose")


class HostError(Exception):
    """A host operation failed (`herdr.HerdrError` is one)."""


@runtime_checkable
class Host(Protocol):
    """The operations `runner` uses; the signatures of `herdr.Herdr`."""

    def workspaces(self) -> dict[str, str]: ...

    def tabs(self, workspace: str | None = None) -> list[dict]: ...

    def agents(self) -> list[dict]: ...

    def create_workspace(
        self, cwd: Path | str, label: str, env: Mapping[str, str]
    ) -> tuple[str, str, str]: ...

    def create_tab(
        self, workspace: str, cwd: Path | str, label: str, env: Mapping[str, str]
    ) -> tuple[str, str]: ...

    def rename_tab(self, tab: str, label: str) -> None: ...

    def close_tab(self, tab: str) -> None: ...

    def close_workspace(self, workspace: str) -> None: ...

    def agent_start(
        self, name: str, kind: str, pane: str, args: list[str], timeout_ms: int = 90000
    ) -> None: ...

    def notify(self, title: str, body: str) -> None: ...


class ProcessHost:
    """Agents as `claude -p` subprocesses of `run`, their output in `.cache/clankerswarm/log/`.

    A running process is `working`; an exited one is absent from `agents()` (gone), so the
    reconciler relaunches it. There is no `blocked`. Renames and notifications only log.
    """

    def __init__(self, root: Path, claude: str = "claude") -> None:
        self.root = Path(root)
        self.claude = claude
        self._workspaces: dict[str, str] = {}
        self._tabs: dict[str, dict] = {}
        self._procs: dict[str, subprocess.Popen] = {}
        self._lock = threading.Lock()

    def _log_dir(self) -> Path:
        path = state_dir(self.root) / "log"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _log(self, line: str) -> None:
        append_log(self.root, HOST_LOG, line)

    def _new_tab(self, workspace: str, cwd: Path | str, label: str, env: Mapping[str, str]) -> str:
        agent = env.get("CLANKERSWARM_AGENT_ID") or label.split(" ")[0]
        tab = f"{PREFIX}{agent}"
        self._tabs[tab] = {
            "tab_id": tab,
            "workspace_id": workspace,
            "label": label,
            "cwd": str(cwd),
            "env": dict(env),
        }
        return tab

    def workspaces(self) -> dict[str, str]:
        return dict(self._workspaces)

    def tabs(self, workspace: str | None = None) -> list[dict]:
        return [
            {"tab_id": t["tab_id"], "workspace_id": t["workspace_id"], "label": t["label"]}
            for t in self._tabs.values()
            if workspace is None or t["workspace_id"] == workspace
        ]

    def agents(self) -> list[dict]:
        with self._lock:
            live = [(pane, proc) for pane, proc in self._procs.items() if proc.poll() is None]
        return [
            {
                "pane_id": pane,
                "name": pane.removeprefix(PREFIX),
                "agent_status": "working",
                "session_id": None,
                "tab_id": pane,
                "workspace_id": self._tabs.get(pane, {}).get("workspace_id"),
            }
            for pane, proc in live
        ]

    def create_workspace(
        self, cwd: Path | str, label: str, env: Mapping[str, str]
    ) -> tuple[str, str, str]:
        role = env.get("CLANKERSWARM_ROLE") or label.split(" ")[0]
        workspace = f"{PREFIX}{role}"
        self._workspaces[workspace] = label
        tab = self._new_tab(workspace, cwd, label, env)
        return workspace, tab, tab

    def create_tab(
        self, workspace: str, cwd: Path | str, label: str, env: Mapping[str, str]
    ) -> tuple[str, str]:
        if workspace not in self._workspaces:
            raise HostError(f"workspace {workspace} not found")
        tab = self._new_tab(workspace, cwd, label, env)
        return tab, tab

    def rename_tab(self, tab: str, label: str) -> None:
        if tab in self._tabs:
            self._tabs[tab]["label"] = label
        self._log(f"rename {tab}: {label}")

    def close_tab(self, tab: str) -> None:
        if tab not in self._tabs:
            raise HostError(f"tab {tab} not found")
        self._stop([tab])
        del self._tabs[tab]

    def close_workspace(self, workspace: str) -> None:
        if self._workspaces.pop(workspace, None) is None:
            raise HostError(f"workspace {workspace} not found")
        tabs = [t for t, row in self._tabs.items() if row["workspace_id"] == workspace]
        self._stop(tabs)
        for tab in tabs:
            del self._tabs[tab]

    def agent_start(
        self, name: str, kind: str, pane: str, args: list[str], timeout_ms: int = 90000
    ) -> None:
        tab = self._tabs.get(pane)
        if tab is None:
            raise HostError(f"pane {pane} not found")
        with self._lock:
            running = self._procs.get(pane)
            if running is not None and running.poll() is None:
                raise HostError(f"pane {pane}: an agent already runs")
        log = self._log_dir()
        env = {**os.environ, **tab["env"]}
        argv = [self.claude, *PRINT_ARGS, *args]
        out: IO | None = None
        err: IO | None = None
        try:
            out = open(log / f"{name}.jsonl", "ab")
            err = open(log / f"{name}.err", "ab")
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                cwd=tab["cwd"] or self.root,  # the tab's directory: a call's worktree
                env=env,
                start_new_session=True,  # a Ctrl-C in run's terminal does not reach the agents
            )
        except OSError as exc:
            raise HostError(f"agent start {name}: {exc}") from exc
        finally:
            for handle in (out, err):
                if handle is not None:
                    handle.close()
        with self._lock:
            self._procs[pane] = proc
        self._log(f"start {name} in {pane}: pid {proc.pid}")

    def notify(self, title: str, body: str) -> None:
        self._log(f"notify {title}: {body}")

    def shutdown(self) -> None:
        """Stop every agent: SIGTERM, then SIGKILL after 10 s."""
        self._stop(list(self._procs))

    def _stop(self, panes: list[str]) -> None:
        with self._lock:
            procs = [self._procs[p] for p in panes if p in self._procs]
        live = [p for p in procs if p.poll() is None]
        for proc in live:
            _signal_group(proc, signal.SIGTERM)
        deadline = time.monotonic() + KILL_AFTER
        for proc in live:
            try:
                proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                _signal_group(proc, signal.SIGKILL)
                proc.wait()
        for proc in procs:
            proc.poll()


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    """The agent's whole process group (its tools' children too), else the process alone."""
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        try:
            proc.send_signal(sig)
        except ProcessLookupError:
            pass


def choose_host(
    env: Mapping[str, str], choice: str | None, *, root: Path | None = None
) -> Host | str:
    """`--host` when given, else herdr inside a herdr pane and the process host outside;
    a `str` is the refusal's text. `root` is the process host's (default: the cwd)."""
    if choice is None:
        choice = "herdr" if env.get("TERM_PROGRAM") == "herdr" else "process"
    if choice == "process":
        return ProcessHost(Path(root) if root is not None else Path.cwd())
    if choice != "herdr":
        return f"unknown host {choice!r} (one of {', '.join(HOST_CHOICES)})"
    from clankerswarm.herdr import Herdr

    if env.get("TERM_PROGRAM") != "herdr":
        return "--host herdr runs in a herdr pane"
    herdr = Herdr()
    if shutil.which(herdr.bin, path=env.get("PATH", os.defpath)) is None:
        return f"no `{herdr.bin}` on PATH"
    return herdr
