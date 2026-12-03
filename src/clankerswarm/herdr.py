"""The herdr CLI (0.9.5): workspaces, tabs, agents, notifications; each call's JSON `result`."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from pathlib import Path

from clankerswarm.hosts import HostError


class HerdrError(HostError):
    """herdr failed, answered with an error, or printed something unreadable."""


def _env_args(env: Mapping[str, str]) -> list[str]:
    args: list[str] = []
    for key, value in env.items():
        args += ["--env", f"{key}={value}"]
    return args


def _get(data: dict, *keys: str):
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


class Herdr:
    """The herdr CLI; every method raises `HerdrError` on failure."""

    def __init__(self, bin: str = "herdr") -> None:
        self.bin = bin

    def _call(self, *args: str, timeout: float = 60.0) -> dict:
        argv = [self.bin, *args]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise HerdrError(f"{' '.join(argv[:3])}: {exc}") from exc
        try:
            payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
        except ValueError:
            payload = None
        if isinstance(payload, dict) and payload.get("error"):
            error = payload["error"]
            message = error.get("message") if isinstance(error, dict) else str(error)
            raise HerdrError(f"{' '.join(argv[1:3])}: {message}")
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
            raise HerdrError(f"{' '.join(argv[1:3])}: {detail}")
        if not isinstance(payload, dict):
            raise HerdrError(f"{' '.join(argv[1:3])}: unreadable output {proc.stdout[:200]!r}")
        result = payload.get("result", {})
        return result if isinstance(result, dict) else {}

    def workspaces(self) -> dict[str, str]:
        """Every workspace: id → label."""
        result = self._call("workspace", "list")
        return {w["workspace_id"]: w.get("label", "") for w in result.get("workspaces") or []}

    def tabs(self, workspace: str | None = None) -> list[dict]:
        """The tabs (of one workspace, or all): dicts with `tab_id`, `workspace_id`, `label`."""
        args = ["tab", "list"] + (["--workspace", workspace] if workspace else [])
        return list(self._call(*args).get("tabs") or [])

    def agents(self) -> list[dict]:
        """Every detected agent: `pane_id`, `name`, `agent_status`, `session_id`, `tab_id`."""
        agents = []
        for a in self._call("agent", "list").get("agents") or []:
            agents.append(
                {
                    "pane_id": a.get("pane_id"),
                    "name": a.get("name") or a.get("agent"),
                    "agent_status": a.get("agent_status"),
                    "session_id": _get(a, "agent_session", "value"),
                    "tab_id": a.get("tab_id"),
                    "workspace_id": a.get("workspace_id"),
                }
            )
        return agents

    def create_workspace(
        self, cwd: Path | str, label: str, env: Mapping[str, str]
    ) -> tuple[str, str, str]:
        """A new workspace; returns (workspace_id, its first tab_id, that tab's pane_id)."""
        result = self._call(
            "workspace", "create", "--cwd", str(cwd), "--label", label, *_env_args(env),
            "--no-focus",
        )
        workspace = _get(result, "workspace", "workspace_id")
        tab = _get(result, "tab", "tab_id") or _get(result, "root_pane", "tab_id")
        pane = _get(result, "root_pane", "pane_id")
        if not (workspace and tab and pane):
            raise HerdrError(f"workspace create: no ids in {result!r}")
        return workspace, tab, pane

    def create_tab(
        self, workspace: str, cwd: Path | str, label: str, env: Mapping[str, str]
    ) -> tuple[str, str]:
        """A new tab in `workspace`; returns (tab_id, its pane_id)."""
        result = self._call(
            "tab", "create", "--workspace", workspace, "--cwd", str(cwd), "--label", label,
            *_env_args(env), "--no-focus",
        )
        tab = _get(result, "tab", "tab_id") or _get(result, "root_pane", "tab_id")
        pane = _get(result, "root_pane", "pane_id") or _get(result, "pane", "pane_id")
        if not (tab and pane):
            raise HerdrError(f"tab create: no ids in {result!r}")
        return tab, pane

    def rename_tab(self, tab: str, label: str) -> None:
        self._call("tab", "rename", tab, label)

    def close_tab(self, tab: str) -> None:
        self._call("tab", "close", tab)

    def close_workspace(self, workspace: str) -> None:
        self._call("workspace", "close", workspace)

    def agent_start(
        self, name: str, kind: str, pane: str, args: list[str], timeout_ms: int = 90000
    ) -> None:
        """Start an agent in `pane` (at its shell prompt); returns once it is ready for input."""
        self._call(
            "agent", "start", name, "--kind", kind, "--pane", pane, "--timeout", str(timeout_ms),
            "--", *args,
            timeout=timeout_ms / 1000 + 30,
        )

    def notify(self, title: str, body: str) -> None:
        self._call("notification", "show", title, "--body", body)
