from pathlib import Path

import pytest
from test_cli_messaging import as_member, run  # noqa: F401  (fixture and helper)

from clankerswarm import config, db, reconcile
from clankerswarm.config import Config, Role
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


def cfg(**counts: int) -> Config:
    return Config(roles={name: Role(name=name, count=n) for name, n in counts.items()})


def agent(
    agent_id: str,
    *,
    state: str = "active",
    busy: bool = False,
    title: str | None = None,
    blocked_notified: bool = False,
) -> AgentRow:
    role, n = agent_id.rsplit("-", 1)
    return AgentRow(
        id=agent_id,
        role=role,
        state=state,
        has_open_item=busy,
        title=title,
        herdr_tab=f"w{role}:t{n}",
        herdr_pane=f"w{role}:p{n}",
        session_id=f"sid-{agent_id}",
        blocked_notified=blocked_notified,
    )


def view_of(agents: list[AgentRow], *, status: str = "idle", **overrides: str) -> HerdrView:
    """herdr as it looks when every agent's tab and Claude are alive, labels matching."""
    live = [a for a in agents if a.state != "retired"]
    statuses = {a.herdr_pane: overrides.get(a.id, status) for a in agents}
    return HerdrView(
        workspaces={f"w{a.role}" for a in agents},
        tabs={a.herdr_tab for a in agents},
        agents_by_pane=statuses,
        tab_labels={a.herdr_tab: reconcile.tab_label(a) for a in live},
    )


def workspaces_of(agents: list[AgentRow]) -> dict[str, str]:
    return {a.role: f"w{a.role}" for a in agents}


def plan(config_, agents, view=None, role_workspaces=None):
    view = view if view is not None else view_of(agents)
    ws = role_workspaces if role_workspaces is not None else workspaces_of(agents)
    return reconcile.plan(config_, agents, view, role_workspaces=ws)


def test_plan_fresh_creates_workspace_and_hires():
    actions = reconcile.plan(cfg(coder=2), [], HerdrView(set(), set(), {}))
    assert actions == [
        CreateRoleWorkspace("coder"),
        Hire("coder", "coder-1"),
        Hire("coder", "coder-2"),
    ]


def test_plan_noop_when_converged():
    agents = [agent("coder-1"), agent("coder-2", busy=True, title="Refresh Token Endpoint")]
    assert plan(cfg(coder=2), agents) == []


def test_plan_relaunch_when_tab_gone():
    agents = [agent("coder-1"), agent("coder-2")]
    view = view_of(agents)
    view.tabs.discard("wcoder:t2")
    view.agents_by_pane.pop("wcoder:p2")
    assert plan(cfg(coder=2), agents, view) == [Relaunch("coder-2")]


def test_plan_relaunch_when_claude_gone():
    agents = [agent("coder-1")]
    view = view_of(agents)
    view.agents_by_pane.clear()
    assert plan(cfg(coder=1), agents, view) == [Relaunch("coder-1")]


def test_plan_workspace_gone_recreates_and_relaunches():
    agents = [agent("coder-1")]
    actions = reconcile.plan(
        cfg(coder=1), agents, HerdrView(set(), set(), {}), role_workspaces={"coder": "wcoder"}
    )
    assert actions == [CreateRoleWorkspace("coder"), Relaunch("coder-1")]


def test_plan_retire_idle_highest_first():
    agents = [agent("coder-1"), agent("coder-2"), agent("coder-3")]
    assert plan(cfg(coder=2), agents) == [Retire("coder-3")]


def test_plan_retire_busy_highest_marks_retiring():
    # The highest-numbered idle agent goes first; the busy coder-3 keeps working.
    agents = [agent("coder-1"), agent("coder-2"), agent("coder-3", busy=True, title="Do Thing")]
    actions = plan(cfg(coder=2), agents)
    assert actions == [Retire("coder-2")]
    assert MarkRetiring("coder-3") not in actions


def test_plan_marks_busy_retiring_when_not_enough_idle():
    agents = [agent("coder-1", busy=True, title="Do Thing"), agent("coder-2")]
    assert plan(cfg(), agents) == [Retire("coder-2"), MarkRetiring("coder-1")]


def test_plan_retiring_agent_retired_once_its_item_is_done():
    agents = [agent("coder-1"), agent("coder-2", state="retiring")]
    assert plan(cfg(coder=1), agents) == [Retire("coder-2")]
    agents = [agent("coder-1"), agent("coder-2", state="retiring", busy=True, title="X")]
    assert plan(cfg(coder=1), agents) == []


def test_plan_retiring_agent_does_not_count():
    agents = [agent("coder-1"), agent("coder-2", state="retiring", busy=True, title="X")]
    assert plan(cfg(coder=2), agents) == [Hire("coder", "coder-3")]


def test_plan_retired_tab_closed_when_it_stopped():
    agents = [agent("coder-1"), agent("coder-2", state="retired")]
    assert plan(cfg(coder=1), agents) == [CloseTab("coder-2")]
    working = view_of(agents, **{"coder-2": "working"})
    assert plan(cfg(coder=1), agents, working) == []


def test_plan_role_removed_retires_all_then_closes_workspace():
    agents = [agent("coder-1"), agent("coder-2", busy=True, title="X")]
    assert plan(cfg(), agents) == [Retire("coder-1"), MarkRetiring("coder-2")]
    agents = [agent("coder-1", state="retired"), agent("coder-2", state="retiring", busy=True)]
    assert plan(cfg(), agents) == [CloseTab("coder-1")]
    agents = [agent("coder-1", state="retired"), agent("coder-2", state="retiring")]
    view = view_of(agents)
    view.tabs.discard("wcoder:t1")
    assert plan(cfg(), agents, view) == [Retire("coder-2")]
    agents = [agent("coder-1", state="retired"), agent("coder-2", state="retired")]
    assert plan(cfg(), agents) == [CloseRoleWorkspace("coder")]
    # Once herdr has closed it, nothing more.
    assert plan(cfg(), agents, HerdrView(set(), set(), {})) == []


def test_plan_rename_on_title_change():
    agents = [agent("coder-1"), agent("coder-2")]
    view = view_of(agents)
    busy = [agent("coder-1"), agent("coder-2", busy=True, title="Refresh Token Endpoint")]
    assert plan(cfg(coder=2), busy, view) == [Rename("coder-2", "coder-2 · Refresh Token Endpoint")]
    view = view_of(busy)
    assert plan(cfg(coder=2), agents, view) == [Rename("coder-2", "coder-2 · idle")]


def test_tab_label():
    assert reconcile.tab_label(agent("coder-2", busy=True, title="Refresh Token Endpoint")) == (
        "coder-2 · Refresh Token Endpoint"
    )
    assert reconcile.tab_label(agent("coder-2", title="Stale Title")) == "coder-2 · idle"
    assert reconcile.tab_label(agent("coder-2", busy=True)) == "coder-2 · idle"


def test_plan_notify_blocked_once():
    agents = [agent("coder-1")]
    view = view_of(agents, status="blocked")
    assert plan(cfg(coder=1), agents, view) == [NotifyBlocked("coder-1")]
    notified = [agent("coder-1", blocked_notified=True)]
    assert plan(cfg(coder=1), notified, view) == []


def test_plan_hyphenated_role():
    agents = [agent("code-reviewer-1")]
    assert plan(cfg(**{"code-reviewer": 2}), agents) == [
        Hire("code-reviewer", "code-reviewer-2")
    ]


@pytest.fixture
def conn(repo: Path):
    connection = db.connect(repo)
    yield connection
    connection.close()


def test_next_agent_id_never_reused(conn):
    assert [reconcile.next_agent_id(conn, "coder") for _ in range(3)] == [
        "coder-1",
        "coder-2",
        "coder-3",
    ]
    conn.execute(
        "INSERT INTO members(id, kind, role, state, created_at) "
        "VALUES ('coder-3', 'agent', 'coder', 'retired', ?)",
        (db.now_iso(),),
    )
    assert reconcile.next_agent_id(conn, "coder") == "coder-4"
    assert reconcile.next_agent_id(conn, "architect") == "architect-1"


def test_next_agent_id_skips_existing_members(conn):
    conn.execute(
        "INSERT INTO members(id, kind, role, state, created_at) "
        "VALUES ('coder-5', 'agent', 'coder', 'retired', ?)",
        (db.now_iso(),),
    )
    assert reconcile.next_agent_id(conn, "coder") == "coder-6"


def test_plan_after_retirement_hires_next_id():
    agents = [agent("coder-1"), agent("coder-2"), agent("coder-3", state="retired")]
    view = view_of(agents)
    view.tabs.discard("wcoder:t3")
    assert plan(cfg(coder=3), agents, view) == [Hire("coder", "coder-4")]


def test_add_agent_refused_in_agent(repo: Path, monkeypatch, capsys, as_member):  # noqa: F811
    (repo / "clankerswarm.yaml").write_text("roles:\n  coder: { count: 1 }\n")
    monkeypatch.chdir(repo)
    as_member(agent="coder-1")
    code, _, err = run(capsys, "add-agent", "--role", "coder")
    assert code == 4
    assert "agents never hire" in err
    assert config.load_config(repo).roles["coder"].count == 1


def test_add_agent_bumps_count(repo: Path, monkeypatch, capsys, as_member):  # noqa: F811
    (repo / "clankerswarm.yaml").write_text("roles:\n  coder: { count: 1 }  # the coders\n")
    monkeypatch.chdir(repo)
    as_member("s")
    code, out, _ = run(capsys, "add-agent", "--role", "coder")
    assert code == 0
    assert "2" in out
    text = (repo / "clankerswarm.yaml").read_text()
    assert text == "roles:\n  coder: { count: 2 }  # the coders\n"


def test_add_agent_new_role_needs_role_file(repo: Path, monkeypatch, capsys, as_member):  # noqa: F811
    (repo / "clankerswarm.yaml").write_text("roles:\n  coder: { count: 1 }\n")
    monkeypatch.chdir(repo)
    as_member("s")
    code, _, err = run(capsys, "add-agent", "--role", "architect")
    assert code == 1
    assert "clankerswarm/roles/architect.md" in err
    (repo / "clankerswarm" / "roles").mkdir(parents=True)
    (repo / "clankerswarm" / "roles" / "architect.md").write_text("You design.\n")
    code, out, _ = run(capsys, "add-agent", "--role", "architect", "--json")
    assert code == 0
    assert '"count": 1' in out
    assert config.load_config(repo).roles["architect"].count == 1


def test_add_agent_reserved_role(repo: Path, monkeypatch, capsys, as_member):  # noqa: F811
    monkeypatch.chdir(repo)
    as_member("s")
    code, _, err = run(capsys, "add-agent", "--role", "orchestrator")
    assert code == 1
    assert "reserved" in err
