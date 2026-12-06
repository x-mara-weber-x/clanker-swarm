"""The chaos runs (record §10.3): the protocol scenario under each fault kind keeps the six
invariants, a trace replays exactly, and every regression trace replays green.

What it does not prove: real processes, signals and herdr (the scenario runs in-process, its
workers the scripted agent's steps played on a seeded schedule; the container tier runs them
for real), and orderings the seed never draws (the TLA+ model checks those).
"""

import json
from pathlib import Path

import pytest
from chaos import invariants
from chaos import run as chaos_run

from clankerswarm import chaos

REGRESSIONS = sorted((Path(__file__).parent / "chaos" / "traces").glob("*.json"))


@pytest.mark.parametrize("kind", chaos.FAULTS)
def test_each_fault_kind_keeps_invariants(kind, tmp_path):
    trace = chaos_run.run(seed=1, faults=[{"point": kind, "hit": 1}], workdir=tmp_path)
    assert [fault["point"] for fault in trace["faults"]] == [kind]  # the fault fired
    assert trace["breaks"] == []
    assert trace["settled"] is True


def test_replay_is_exact(tmp_path):
    trace = chaos_run.run(
        seed=7,
        faults=[{"point": "worker.mid_turn", "hit": 1}, {"point": "engine.tick", "hit": 2}],
        workdir=tmp_path / "first",
    )
    path = tmp_path / "trace.json"
    path.write_text(json.dumps(trace))
    again = chaos_run.replay(json.loads(path.read_text()), workdir=tmp_path / "again")
    assert again["events"] == trace["events"]
    assert again["faults"] == trace["faults"]
    assert len(trace["events"]) > 20


def test_unfaulted_run_settles_with_every_call_returned(tmp_path):
    trace = chaos_run.run(seed=3, faults=[], workdir=tmp_path)
    assert trace["faults"] == []
    assert trace["breaks"] == []
    assert trace["settled"] is True
    assert trace["outcomes"] == {"parent": "done", "plain": "done", "asker": "done",
                                 "effector": "done"}


@pytest.mark.parametrize("path", REGRESSIONS, ids=lambda p: p.name)
def test_regression_traces_green(path, tmp_path):
    trace = json.loads(path.read_text())
    again = chaos_run.replay(trace, workdir=tmp_path)
    assert again["breaks"] == []
    assert again["events"] == trace["events"]


def test_point_is_inert_without_the_variable(monkeypatch):
    monkeypatch.delenv(chaos.ENV, raising=False)
    previous = chaos.activate(chaos.Plan([{"point": "engine.tick", "hit": 1}]))
    try:
        chaos.point("engine.tick")  # nothing fires, nothing counts
        assert chaos._plan.hits["engine.tick"] == 0
    finally:
        chaos.activate(previous)


def test_plan_fires_on_its_hit_once(monkeypatch):
    monkeypatch.setenv(chaos.ENV, "in-process")
    monkeypatch.setenv("CLANKERSWARM_CALL", "5")
    plan = chaos.Plan([{"point": "worker.stall", "hit": 2}])
    previous = chaos.activate(plan)
    try:
        chaos.point("worker.stall")
        with pytest.raises(chaos.Fault) as fired:
            chaos.point("worker.stall")
        assert (fired.value.name, fired.value.hit) == ("worker.stall", 2)
        chaos.point("worker.stall")
        assert plan.fired == [{"point": "worker.stall", "hit": 2, "call": "5"}]
    finally:
        chaos.activate(previous)


def test_plan_read_from_the_variable(monkeypatch, tmp_path):
    path = tmp_path / "plan.json"
    path.write_text(json.dumps({"faults": [{"point": "engine.tick", "hit": 1}]}))
    monkeypatch.setenv(chaos.ENV, str(path))
    previous = chaos.activate(None)
    try:
        with pytest.raises(chaos.Fault):
            chaos.point("engine.tick")
    finally:
        chaos.activate(previous)


def test_plan_refuses_an_unknown_point():
    with pytest.raises(chaos.ChaosError):
        chaos.Plan([{"point": "worker.sneeze", "hit": 1}])


def _store(workdir: Path):
    from clankerswarm import db

    return db.connect(workdir / "project")


def _call_of(conn, skill: str) -> int:
    return conn.execute("SELECT id FROM calls WHERE skill = ?", (skill,)).fetchone()["id"]


def test_run_counts_each_side_effect_run(tmp_path):
    for name, plan in (("plain", []),
                       ("killed", [{"point": "worker.between_effect_marks", "hit": 1}])):
        run = chaos_run.ChaosRun(seed=3, fault_list=plan, workdir=tmp_path / name)
        trace = run.go()
        assert trace["breaks"] == []
        conn = _store(tmp_path / name)
        try:
            assert run.seen.effect_runs == {(_call_of(conn, "effector"), "push"): 1}
        finally:
            conn.close()


def test_effect_run_twice_breaks_invariant_3(tmp_path):
    run = chaos_run.ChaosRun(seed=3, fault_list=[], workdir=tmp_path)
    run.go()
    conn = _store(tmp_path)
    try:
        effector = _call_of(conn, "effector")
        run.seen.effect_runs[(effector, "push")] = 2
        assert f"3: effect push of call {effector} ran 2 times" in invariants.check(
            conn, run.seen
        )
    finally:
        conn.close()


def test_answer_reaches_its_asker_once(tmp_path):
    run = chaos_run.ChaosRun(seed=3, fault_list=[], workdir=tmp_path)
    run.go()
    conn = _store(tmp_path)
    try:
        asker = _call_of(conn, "asker")
        assert invariants.check(conn, run.seen) == []
        handed = [text for channel, text in run.seen.inputs[asker] if "answered: left" in text]
        assert len(handed) == 1
        lost = invariants.Seen(inputs={**run.seen.inputs, asker: []},
                               effect_runs=run.seen.effect_runs)
        assert any(line.startswith(f"4: call {asker} returned without the answer")
                   for line in invariants.check(conn, lost))
        twice = invariants.Seen(inputs={**run.seen.inputs,
                                        asker: run.seen.inputs[asker] * 2},
                                effect_runs=run.seen.effect_runs)
        assert any(line.startswith("4: the answer to question") and "2 times" in line
                   for line in invariants.check(conn, twice))
    finally:
        conn.close()


@pytest.mark.parametrize("hit", [1, 2])
def test_stop_hook_dying_with_an_answer_is_seen(hit, tmp_path, monkeypatch):
    # With SessionStart played the resumed worker sees where its call stands: green.
    trace = chaos_run.run(seed=1, faults=[{"point": "hook.stop.deliver", "hit": hit}],
                          workdir=tmp_path / "played")
    assert trace["breaks"] == []
    if hit != 1:
        return
    # Hit 1 (seed 1) is the asker's answer: without SessionStart, its lost hand-over is a break
    # of invariant 4.
    monkeypatch.setattr(chaos_run.callhooks, "session_start", lambda *args, **kwargs: "")
    again = chaos_run.run(seed=1, faults=[{"point": "hook.stop.deliver", "hit": 1}],
                          workdir=tmp_path / "unplayed")
    assert any(line.startswith("4: ") and "returned without the answer" in line
               for line in again["breaks"])


def test_seed_from_the_variable(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(chaos_run, "CACHE", tmp_path)
    monkeypatch.setenv("CLANKERSWARM_CHAOS_SEED", "5")
    assert chaos_run.main(["run"]) == 0
    assert sorted(p.name for p in (tmp_path / "traces").iterdir()) == ["0005.json"]
    assert json.loads((tmp_path / "traces" / "0005.json").read_text())["seed"] == 5
    monkeypatch.setenv("CLANKERSWARM_CHAOS_SEED", "five")
    with pytest.raises(SystemExit):
        chaos_run.main(["run"])
