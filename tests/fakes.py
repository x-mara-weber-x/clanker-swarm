"""Test doubles shared by the tests."""

from __future__ import annotations

import itertools
import sys

from clankerswarm.herdr import HerdrError


def _flag_value(args: list[str], flag: str) -> str | None:
    if flag in args:
        index = args.index(flag)
        if index + 1 < len(args):
            return args[index + 1]
    return None


class FakeHerdr:
    """An in-memory herdr with the interface of `clankerswarm.herdr.Herdr`; records every call.

    State: `workspace_labels` (id → label), `tab_rows` (tab id → workspace, label, env, pane),
    `agent_rows` (pane id → name, kind, agent_status, session_id, args), `notifications`.
    """

    def __init__(self) -> None:
        self.bin = sys.executable  # an executable that exists, for `run`'s herdr-on-PATH check
        self.calls: list[tuple] = []
        self.workspace_labels: dict[str, str] = {}
        self.tab_rows: dict[str, dict] = {}
        self.agent_rows: dict[str, dict] = {}
        self.notifications: list[tuple[str, str]] = []
        self._ids = itertools.count(1)

    def _new_tab(self, workspace: str, label: str, env: dict) -> tuple[str, str]:
        n = next(self._ids)
        tab_id, pane_id = f"{workspace}:t{n}", f"{workspace}:p{n}"
        self.tab_rows[tab_id] = {
            "tab_id": tab_id,
            "workspace_id": workspace,
            "label": label,
            "env": dict(env),
            "pane_id": pane_id,
        }
        return tab_id, pane_id

    def workspaces(self) -> dict[str, str]:
        self.calls.append(("workspaces",))
        return dict(self.workspace_labels)

    def tabs(self, workspace: str | None = None) -> list[dict]:
        self.calls.append(("tabs", workspace))
        return [
            {"tab_id": t["tab_id"], "workspace_id": t["workspace_id"], "label": t["label"]}
            for t in self.tab_rows.values()
            if workspace is None or t["workspace_id"] == workspace
        ]

    def agents(self) -> list[dict]:
        self.calls.append(("agents",))
        return [
            {
                "pane_id": pane,
                "name": a["name"],
                "agent_status": a["agent_status"],
                "session_id": a["session_id"],
            }
            for pane, a in self.agent_rows.items()
        ]

    def create_workspace(self, cwd, label: str, env: dict) -> tuple[str, str, str]:
        self.calls.append(("create_workspace", str(cwd), label, dict(env)))
        workspace = f"wF{next(self._ids)}"
        self.workspace_labels[workspace] = label
        tab_id, pane_id = self._new_tab(workspace, "1", env)
        return workspace, tab_id, pane_id

    def create_tab(self, workspace: str, cwd, label: str, env: dict) -> tuple[str, str]:
        self.calls.append(("create_tab", workspace, str(cwd), label, dict(env)))
        if workspace not in self.workspace_labels:
            raise HerdrError(f"workspace {workspace} not found")
        return self._new_tab(workspace, label, env)

    def rename_tab(self, tab: str, label: str) -> None:
        self.calls.append(("rename_tab", tab, label))
        if tab not in self.tab_rows:
            raise HerdrError(f"tab {tab} not found")
        self.tab_rows[tab]["label"] = label

    def close_tab(self, tab: str) -> None:
        self.calls.append(("close_tab", tab))
        row = self.tab_rows.pop(tab, None)
        if row is None:
            raise HerdrError(f"tab {tab} not found")
        self.agent_rows.pop(row["pane_id"], None)

    def close_workspace(self, workspace: str) -> None:
        self.calls.append(("close_workspace", workspace))
        if self.workspace_labels.pop(workspace, None) is None:
            raise HerdrError(f"workspace {workspace} not found")
        for tab in [t for t, row in self.tab_rows.items() if row["workspace_id"] == workspace]:
            self.agent_rows.pop(self.tab_rows.pop(tab)["pane_id"], None)

    def agent_start(
        self, name: str, kind: str, pane: str, args: list[str], timeout_ms: int = 90000
    ) -> None:
        self.calls.append(("agent_start", name, kind, pane, list(args)))
        if not any(row["pane_id"] == pane for row in self.tab_rows.values()):
            raise HerdrError(f"pane {pane} not found")
        self.agent_rows[pane] = {
            "name": name,
            "kind": kind,
            "agent_status": "idle",
            "session_id": _flag_value(args, "--session-id") or _flag_value(args, "--resume"),
            "args": list(args),
        }

    def notify(self, title: str, body: str) -> None:
        self.calls.append(("notify", title, body))
        self.notifications.append((title, body))

    # Test helpers: what happens in herdr behind the swarm's back.
    def kill_agent(self, pane: str) -> None:
        self.agent_rows.pop(pane, None)

    def drop_tab(self, tab: str) -> None:
        row = self.tab_rows.pop(tab)
        self.agent_rows.pop(row["pane_id"], None)


class FakeProvider:
    """Claude's launch arguments with the transcripts it knows of in memory (`sessions`)."""

    def __init__(self, sessions: set[str] | None = None, *, all_exist: bool = False) -> None:
        from clankerswarm.providers.claude import ClaudeProvider

        self._claude = ClaudeProvider()
        self.name = self._claude.name
        self.herdr_kind = self._claude.herdr_kind
        self.sessions = set(sessions or ())
        self.all_exist = all_exist
        self.checked: list[tuple[str, str]] = []

    def launch_args(self, **kwargs) -> list[str]:
        return self._claude.launch_args(**kwargs)

    def hook_settings(self, command: str) -> dict:
        return self._claude.hook_settings(command)

    def session_exists(self, cwd, session_id: str) -> bool:
        self.checked.append((str(cwd), session_id))
        return self.all_exist or session_id in self.sessions

    def __call__(self, name: str) -> FakeProvider:
        """Stands in for `get_provider`."""
        return self


class FlakyHerdr(FakeHerdr):
    """A FakeHerdr whose first `failures` agent starts fail."""

    def __init__(self, failures: int = 1) -> None:
        super().__init__()
        self.failures = failures

    def agent_start(self, name, kind, pane, args, timeout_ms=90000) -> None:
        if self.failures > 0:
            self.failures -= 1
            self.calls.append(("agent_start", name, kind, pane, list(args)))
            raise HerdrError("agent start timed out")
        super().agent_start(name, kind, pane, args, timeout_ms)


class HeldStartHerdr(FakeHerdr):
    """A FakeHerdr whose first `held` agent starts leave the Claude running in the pane, held
    at a startup dialog (`blocked`), and report the start as failed (herdr's agent_not_ready)."""

    def __init__(self, held: int = 1) -> None:
        super().__init__()
        self.held = held

    def agent_start(self, name, kind, pane, args, timeout_ms=90000) -> None:
        super().agent_start(name, kind, pane, args, timeout_ms)
        if self.held > 0:
            self.held -= 1
            self.agent_rows[pane]["agent_status"] = "blocked"
            raise HerdrError("agent_not_ready: agent is blocked")


FAKE_CLAUDE = """#!{python}
import json, os, signal, sys, time

if os.environ.get("FAKE_CLAUDE_IGNORE_TERM"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
record = os.environ.get("FAKE_CLAUDE_ARGV")
if record:
    with open(record, "a") as handle:
        handle.write(json.dumps(sys.argv[1:]) + "\\n")
print(json.dumps({{"type": "system", "agent": os.environ.get("CLANKERSWARM_AGENT_ID")}}))
sys.stdout.flush()
print("fake claude stderr", file=sys.stderr)
time.sleep(float(os.environ.get("FAKE_CLAUDE_SLEEP", "0")))
"""


def write_fake_claude(directory) -> str:
    """A fake `claude` for the process host: appends its argv as one JSON line to
    `$FAKE_CLAUDE_ARGV` (when set), prints one stream-json line, sleeps `$FAKE_CLAUDE_SLEEP`
    seconds; ignores SIGTERM when `$FAKE_CLAUDE_IGNORE_TERM` is set. Returns its path."""
    from pathlib import Path

    path = Path(directory) / "claude"
    path.write_text(FAKE_CLAUDE.format(python=sys.executable))
    path.chmod(0o755)
    return str(path)
