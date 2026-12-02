from pathlib import Path

import pytest

from clankerswarm import db, identity, messaging, render
from clankerswarm.messaging import Delivery


def guest(conn, repo: Path, session: str) -> identity.Member:
    env = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": session}
    return identity.resolve_member(conn, env, repo, repo)


def source(repo: Path, member: identity.Member) -> identity.Source:
    return identity.source_for({}, repo, member.id)


@pytest.fixture
def conn(repo: Path):
    connection = db.connect(repo)
    yield connection
    connection.close()


def texts(deliveries: list[Delivery]) -> list[str]:
    return [d.text for d in deliveries]


def test_create_topic_announces(conn, repo: Path):
    reader = guest(conn, repo, "reader")
    messaging.create_topic(conn, "auth", "the auth work", "user", "guest-x")
    row = conn.execute("SELECT * FROM topics WHERE name = 'auth'").fetchone()
    assert row["summary"] == "the auth work"
    assert row["kind"] == "user"
    got = messaging.checkpoint(conn, reader, repo)
    assert [(d.topic, d.text) for d in got] == [
        ("topics", "New topic #auth created with summary: the auth work")
    ]
    # a second create is a no-op: no second announcement
    messaging.create_topic(conn, "auth", "other", "user", "guest-x")
    assert messaging.checkpoint(conn, reader, repo) == []


def test_create_topic_rejects_bad_name(conn):
    with pytest.raises(messaging.MessagingError):
        messaging.create_topic(conn, "Bad Name", "s", "user", None)


def test_checkpoint_returns_unseen_not_own(conn, repo: Path):
    a = guest(conn, repo, "a")
    b = guest(conn, repo, "b")
    messaging.post(conn, source(repo, a), "from a", topic="global")
    messaging.post(conn, source(repo, b), "from b", topic="global")
    got = messaging.checkpoint(conn, b, repo)
    assert texts(got) == ["from a"]
    assert got[0].kind == "message"
    assert got[0].sender == a.id


def test_checkpoint_marks_seen(conn, repo: Path):
    a = guest(conn, repo, "a")
    b = guest(conn, repo, "b")
    messaging.post(conn, source(repo, a), "one", topic="global")
    assert texts(messaging.checkpoint(conn, b, repo)) == ["one"]
    assert messaging.checkpoint(conn, b, repo) == []


def test_subscribe_from_start_sees_history(conn, repo: Path):
    a = guest(conn, repo, "a")
    b = guest(conn, repo, "b")
    c = guest(conn, repo, "c")
    messaging.create_topic(conn, "auth", "auth", "user", a.id)
    messaging.post(conn, source(repo, a), "early", topic="auth")
    messaging.checkpoint(conn, b, repo)
    messaging.checkpoint(conn, c, repo)
    messaging.subscribe(conn, b.id, "auth", from_start=True)
    messaging.subscribe(conn, c.id, "auth")
    messaging.post(conn, source(repo, a), "late", topic="auth")
    assert texts(messaging.checkpoint(conn, b, repo)) == ["early", "late"]
    assert texts(messaging.checkpoint(conn, c, repo)) == ["late"]


def test_unsubscribe(conn, repo: Path):
    a = guest(conn, repo, "a")
    b = guest(conn, repo, "b")
    messaging.unsubscribe(conn, b.id, "global")
    messaging.post(conn, source(repo, a), "hi", topic="global")
    assert messaging.checkpoint(conn, b, repo) == []


def test_unsubscribe_topics_refused(conn, repo: Path):
    a = guest(conn, repo, "a")
    with pytest.raises(messaging.Refused):
        messaging.unsubscribe(conn, a.id, "topics")


def test_subscribe_unknown_topic(conn, repo: Path):
    a = guest(conn, repo, "a")
    with pytest.raises(messaging.MessagingError, match="unknown topic"):
        messaging.subscribe(conn, a.id, "nope")


def test_direct_message_only_to_target(conn, repo: Path):
    a = guest(conn, repo, "a")
    b = guest(conn, repo, "b")
    c = guest(conn, repo, "c")
    messaging.post(conn, source(repo, a), "psst", to=b.id)
    got = messaging.checkpoint(conn, b, repo)
    assert texts(got) == ["psst"]
    assert got[0].topic is None and got[0].to_member == b.id
    assert messaging.checkpoint(conn, c, repo) == []


def test_post_to_unknown_member_or_topic(conn, repo: Path):
    a = guest(conn, repo, "a")
    with pytest.raises(messaging.MessagingError):
        messaging.post(conn, source(repo, a), "x", to="nobody")
    with pytest.raises(messaging.MessagingError):
        messaging.post(conn, source(repo, a), "x", topic="nope")


def test_post_stores_source(conn, repo: Path):
    a = guest(conn, repo, "a")
    src = identity.source_for({"HERDR_PANE_ID": "p9"}, repo, a.id)
    msg = messaging.post(conn, src, "hello", topic="global", reply_to=None)
    row = conn.execute("SELECT * FROM messages WHERE id = ?", (msg,)).fetchone()
    assert row["sender"] == a.id
    assert row["herdr_pane"] == "p9"
    assert row["branch"] == "main"
    assert row["worktree"] == str(repo.resolve())


def test_checkpoint_claim_first_for_agents(conn, repo: Path):
    with db.write_tx(conn):
        conn.execute(
            "INSERT INTO members(id, kind, role, state, created_at) "
            "VALUES ('coder-1', 'agent', 'coder', 'active', 'now')"
        )
        conn.execute("INSERT INTO subscriptions(member, topic) VALUES ('coder-1', 'global')")
    agent = identity.Member("coder-1", "agent", "coder")
    a = guest(conn, repo, "a")
    messaging.post(conn, source(repo, a), "news", topic="global")
    item = Delivery("work_item", "Work item 1", None, None)
    got = messaging.checkpoint(conn, agent, repo, claim=lambda c, m: item)
    assert got == [item] + got[1:]
    assert texts(got) == ["Work item 1", "news"]
    # guests never claim
    called = []
    messaging.checkpoint(conn, a, repo, claim=lambda c, m: called.append(m))
    assert called == []


def test_checkpoint_retired_agent_gets_notice(conn, repo: Path):
    with db.write_tx(conn):
        conn.execute(
            "INSERT INTO members(id, kind, role, state, created_at) "
            "VALUES ('coder-3', 'agent', 'coder', 'retired', 'now')"
        )
    agent = identity.Member("coder-3", "agent", "coder")
    got = messaging.checkpoint(conn, agent, repo, claim=lambda c, m: pytest.fail("claimed"))
    assert got == [Delivery("notice", messaging.RETIRED_TEXT, None, None)]


def test_receive_blocks_until_message(conn, repo: Path):
    a = guest(conn, repo, "a")
    b = guest(conn, repo, "b")
    clock = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds
        if len(sleeps) == 2:
            messaging.post(conn, source(repo, a), "finally", topic="global")

    got = messaging.receive(
        conn, b, repo, poll=1.0, now=lambda: clock[0], sleep=sleep, is_live=lambda r: True
    )
    assert texts(got) == ["finally"]
    assert len(sleeps) == 2


def test_receive_times_out_empty(conn, repo: Path):
    b = guest(conn, repo, "b")
    clock = [0.0]

    def sleep(seconds):
        clock[0] += seconds

    got = messaging.receive(
        conn, b, repo, timeout=5, now=lambda: clock[0], sleep=sleep, is_live=lambda r: True
    )
    assert got == []
    assert clock[0] >= 5


def test_receive_blocks_while_shut_down(conn, repo: Path):
    a = guest(conn, repo, "a")
    b = guest(conn, repo, "b")
    messaging.post(conn, source(repo, a), "waiting", topic="global")
    clock = [0.0]
    polls = []

    def is_live(root):
        polls.append(clock[0])
        return len(polls) >= 4

    def sleep(seconds):
        clock[0] += seconds

    got = messaging.receive(conn, b, repo, now=lambda: clock[0], sleep=sleep, is_live=is_live)
    assert texts(got) == ["waiting"]
    assert len(polls) == 4


def test_ensure_worktree_topic_root_is_none(conn, repo: Path):
    a = guest(conn, repo, "a")
    assert messaging.ensure_worktree_topic(conn, a, repo, repo) is None


def test_ensure_worktree_topic_sibling(conn, repo: Path):
    from conftest import git

    sibling = repo.parent / "repo.feat"
    git(repo, "worktree", "add", "-q", "-b", "feat", str(sibling))
    a = guest(conn, sibling, "a")
    assert messaging.ensure_worktree_topic(conn, a, sibling, repo) == "repo.feat"
    row = conn.execute("SELECT * FROM topics WHERE name = 'repo.feat'").fetchone()
    assert row["summary"] == "worktree repo.feat"
    assert row["kind"] == "worktree"
    sub = conn.execute(
        "SELECT 1 FROM subscriptions WHERE member = ? AND topic = 'repo.feat'", (a.id,)
    ).fetchone()
    assert sub is not None


def test_ensure_worktree_topic_task_and_subworktree(conn, repo: Path):
    from conftest import git

    task_wt = repo / ".cache" / "clankerswarm" / "tasks" / "fix-login-7"
    git(repo, "worktree", "add", "-q", "-b", "swarm/fix-login-7", str(task_wt))
    sub_wt = task_wt / ".cache" / "clankerswarm" / "worktrees" / "coder-1-item-3"
    git(
        task_wt, "worktree", "add", "-q", "-b",
        "swarm/fix-login-7--coder-1-item-3", str(sub_wt),
    )
    a = guest(conn, sub_wt, "a")
    assert messaging.ensure_worktree_topic(conn, a, sub_wt, repo) == "fix-login-7"
    assert messaging.ensure_worktree_topic(conn, a, task_wt, repo) == "fix-login-7"
    assert conn.execute(
        "SELECT kind FROM topics WHERE name = 'fix-login-7'"
    ).fetchone()["kind"] == "task"


def test_render_text():
    d = Delivery(
        "message", "hello", 812, "auth", sender="coder-2", created_at="2026-12-02T12:04:31Z"
    )
    assert render.text([d]) == "[#auth] coder-2 (12:04:31) #msg 812: hello"
    direct = Delivery(
        "message", "psst", 9, None, sender="a", created_at="2026-12-02T01:02:03Z",
        to_member="b",
    )
    assert render.text([direct]) == "[@b] a (01:02:03) #msg 9: psst"
    item = Delivery("work_item", "Work item 1\nWork only in x.", None, None)
    assert render.text([item, d]).startswith("Work item 1\nWork only in x.\n[#auth]")


def test_render_json_round_trip():
    import json

    d = Delivery("message", "hi", 1, "global", sender="a", created_at="t")
    data = json.loads(render.json([d], message_id=5))
    assert data["message_id"] == 5
    assert [Delivery(**x) for x in data["deliveries"]] == [d]
