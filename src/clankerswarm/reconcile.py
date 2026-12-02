"""Reconcile planning: `clankerswarm.yaml` and the DB against herdr, as a list of actions (pure)."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field

from clankerswarm.config import Config
from clankerswarm.db import write_tx

IDLE_TITLE = "idle"


@dataclass(frozen=True)
class CreateRoleWorkspace:
    role: str


@dataclass(frozen=True)
class Hire:
    role: str
    agent_id: str


@dataclass(frozen=True)
class Relaunch:
    agent_id: str


@dataclass(frozen=True)
class MarkRetiring:
    agent_id: str


@dataclass(frozen=True)
class Retire:
    agent_id: str


@dataclass(frozen=True)
class CloseTab:
    agent_id: str


@dataclass(frozen=True)
class CloseRoleWorkspace:
    role: str


@dataclass(frozen=True)
class Rename:
    agent_id: str
    label: str


@dataclass(frozen=True)
class NotifyBlocked:
    agent_id: str


Action = (
    CreateRoleWorkspace
    | Hire
    | Relaunch
    | MarkRetiring
    | Retire
    | CloseTab
    | CloseRoleWorkspace
    | Rename
    | NotifyBlocked
)


@dataclass(frozen=True)
class AgentRow:
    """One agent member as the DB holds it (retired ones included: their IDs are never reused)."""

    id: str
    role: str
    state: str  # active | retiring | retired
    has_open_item: bool
    title: str | None
    herdr_tab: str | None
    herdr_pane: str | None
    session_id: str | None
    blocked_notified: bool = False


@dataclass
class HerdrView:
    """What herdr shows now: workspace ids, tab ids, agent status by pane, tab labels by tab."""

    workspaces: set[str]
    tabs: set[str]
    agents_by_pane: dict[str, str]
    tab_labels: dict[str, str] = field(default_factory=dict)


def agent_number(agent_id: str) -> int:
    """The `n` of `{role}-{n}`; 0 when the ID has no number."""
    tail = agent_id.rsplit("-", 1)[-1]
    return int(tail) if tail.isdigit() else 0


def tab_label(agent: AgentRow) -> str:
    """`<agent-id> · <title>`; `idle` when the agent holds no item (or the item has no title)."""
    title = agent.title if agent.has_open_item and agent.title else IDLE_TITLE
    return f"{agent.id} · {title}"


def _alive(agent: AgentRow, view: HerdrView) -> bool:
    """The agent's tab exists and herdr still detects its Claude in the pane."""
    return (
        agent.herdr_tab is not None
        and agent.herdr_tab in view.tabs
        and agent.herdr_pane is not None
        and agent.herdr_pane in view.agents_by_pane
    )


def _plan_role(
    role: str,
    desired: int,
    agents: list[AgentRow],
    view: HerdrView,
    workspace: str | None,
) -> list[Action]:
    agents = sorted(agents, key=lambda a: agent_number(a.id))
    active = [a for a in agents if a.state == "active"]
    retiring = [a for a in agents if a.state == "retiring"]
    retired = [a for a in agents if a.state == "retired"]

    # Fewer: the highest-numbered idle agents go first; only when too few are idle do the
    # highest-numbered busy ones go too, marked retiring to finish their item.
    excess = max(0, len(active) - desired)
    by_number_desc = sorted(active, key=lambda a: agent_number(a.id), reverse=True)
    idle_first = [a for a in by_number_desc if not a.has_open_item] + [
        a for a in by_number_desc if a.has_open_item
    ]
    victims = idle_first[:excess]
    kept = [a for a in active if a not in victims]
    retirements: list[Action] = [
        MarkRetiring(a.id) if a.has_open_item else Retire(a.id) for a in victims
    ]
    retirements += [Retire(a.id) for a in retiring if not a.has_open_item]
    draining = [a for a in victims if a.has_open_item] + [a for a in retiring if a.has_open_item]
    keepers = sorted(kept + draining, key=lambda a: agent_number(a.id))

    # More: the next IDs after every ID the role ever had.
    top = max((agent_number(a.id) for a in agents), default=0)
    hires: list[Action] = [
        Hire(role, f"{role}-{top + i}") for i in range(1, desired - len(kept) + 1)
    ]

    actions: list[Action] = []
    workspace_alive = workspace is not None and workspace in view.workspaces
    if (keepers or hires) and not workspace_alive:
        actions.append(CreateRoleWorkspace(role))
        actions += [Relaunch(a.id) for a in keepers]
    else:
        for a in keepers:
            if not _alive(a, view):
                actions.append(Relaunch(a.id))
                continue
            label = tab_label(a)
            if view.tab_labels.get(a.herdr_tab) != label:
                actions.append(Rename(a.id, label))
            if view.agents_by_pane.get(a.herdr_pane) == "blocked" and not a.blocked_notified:
                actions.append(NotifyBlocked(a.id))
    actions += hires
    actions += retirements

    # Retired agents: their tab closes once their Claude is no longer working.
    if workspace_alive:
        open_tabs = [a for a in retired if a.herdr_tab is not None and a.herdr_tab in view.tabs]
        stopped = [a for a in open_tabs if view.agents_by_pane.get(a.herdr_pane) != "working"]
        nothing_left = desired == 0 and not active and not retiring
        if nothing_left and len(stopped) == len(open_tabs):
            actions.append(CloseRoleWorkspace(role))
        else:
            actions += [CloseTab(a.id) for a in stopped]
    return actions


def plan(
    config: Config,
    agents: list[AgentRow],
    herdr_view: HerdrView,
    *,
    role_workspaces: Mapping[str, str | None] | None = None,
) -> list[Action]:
    """The actions that bring herdr and the DB to `config`; pure.

    `agents` are the agent members (not the orchestrator or guests), retired ones included;
    `role_workspaces` the stored herdr workspace id per role (`roles.herdr_workspace`).
    Roles in the config order first, then the roles no longer configured, by name.
    """
    role_workspaces = role_workspaces or {}
    removed = sorted({a.role for a in agents} - set(config.roles))
    actions: list[Action] = []
    for role in [*config.roles, *removed]:
        desired = config.roles[role].count if role in config.roles else 0
        actions += _plan_role(
            role,
            desired,
            [a for a in agents if a.role == role],
            herdr_view,
            role_workspaces.get(role),
        )
    return actions


def next_agent_id(conn: sqlite3.Connection, role: str) -> str:
    """The role's next agent ID, counted in `roles.next_n` and never reused; increments it."""

    def take() -> str:
        row = conn.execute("SELECT next_n FROM roles WHERE name = ?", (role,)).fetchone()
        stored = row["next_n"] if row is not None and row["next_n"] is not None else 1
        ids = conn.execute(
            "SELECT id FROM members WHERE kind = 'agent' AND role = ?", (role,)
        ).fetchall()
        used = max(
            (agent_number(r["id"]) for r in ids if r["id"].startswith(f"{role}-")), default=0
        )
        n = max(stored, used + 1)
        conn.execute(
            "INSERT INTO roles(name, next_n) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET next_n = excluded.next_n",
            (role, n + 1),
        )
        return f"{role}-{n}"

    if conn.in_transaction:
        return take()
    with write_tx(conn):
        return take()
