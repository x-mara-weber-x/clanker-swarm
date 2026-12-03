import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

from clankerswarm.bench import results
from clankerswarm.bench.driver import TaskResult

A = "mwaskom__seaborn.7001ebe7.test_algorithms.1f0181c2.lv1"
R = "mwaskom__seaborn.7001ebe7.test_regression.ce8c62e2.lv1"

TASK_KEYS = {
    "id", "resolved", "f2p_pass_rate", "p2p_pass", "capped", "tokens", "cost_usd",
    "wall_seconds", "items", "items_done", "by_role",
}
# TaskResult's own addition to record §8's entry: why a task failed, or null.
KNOWN_ADDITIONS = {"error"}


def _meta(commit: str = "abcdef1234567890", models: dict | None = None) -> dict:
    return {
        "clankerswarm_commit": commit,
        "roles_hash": "f" * 64,
        "models": {"architect": "opus", "coder": "default"} if models is None else models,
        "claude_code_version": "2.1.332 (Claude Code)",
        "dataset": "LiberCoders/FeatureBench@v1.1",
        "image": "libercoders/featurebench-specs_seaborn-instance_52738fbb",
        "caps": {"max_cost": 15, "max_minutes": 45},
    }


def _task(id_: str, resolved: bool, f2p: float, cost: float, wall: int) -> TaskResult:
    return TaskResult(
        id=id_, resolved=resolved, f2p_pass_rate=f2p, p2p_pass=True, cost_usd=cost,
        wall_seconds=wall, items=3, items_done=2, by_role={"coder": {"cost_usd": cost}},
        patch="diff --git a/x b/x\n",
    )


def test_write_schema(tmp_path: Path) -> None:
    out = tmp_path / "results"
    path = results.write(
        out, "swarm", _meta(),
        [_task(A, True, 1.0, 4.8, 1100), _task(R, False, 0.4, 15.3, 900)],
    )
    assert path.parent == out
    assert re.fullmatch(r"\d{8}-\d{6}-abcdef1\.json", path.name)
    datetime.strptime(path.name[:15], "%Y%m%d-%H%M%S")
    data = json.loads(path.read_text())
    assert set(data) == {
        "kind", "clankerswarm_commit", "roles_hash", "models", "claude_code_version",
        "dataset", "image", "caps", "tasks", "totals",
    }
    assert data["kind"] == "swarm"
    assert data["caps"] == {"max_cost": 15, "max_minutes": 45}
    for entry in data["tasks"]:
        assert set(entry) == TASK_KEYS | KNOWN_ADDITIONS
        assert set(entry["tokens"]) == {"input", "output", "cache_read", "cache_creation"}
        assert "patch" not in entry
    assert data["totals"] == {
        "resolved": 1, "f2p_pass_rate": 0.7, "cost_usd": 20.1, "wall_seconds": 2000,
    }


def test_roles_hash_is_sha256_of_role_bytes_in_name_order(tmp_path: Path) -> None:
    roles = tmp_path / "roles"
    roles.mkdir()
    (roles / "coder.md").write_bytes(b"# coder\n")
    (roles / "architect.md").write_bytes(b"# architect\n")
    (roles / "notes.txt").write_bytes(b"not a role\n")
    expected = hashlib.sha256(b"# architect\n" + b"# coder\n").hexdigest()
    assert results.roles_hash(roles) == expected


def _file(directory: Path, stamp: str, data: dict) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{stamp}-{data['clankerswarm_commit'][:7]}.json").write_text(json.dumps(data))


def _data(kind: str, commit: str, tasks: list[TaskResult], models: dict | None = None) -> dict:
    data = _meta(commit, models) | {"kind": kind, "tasks": [t.entry() for t in tasks]}
    data["totals"] = results.totals(tasks)
    return data


def test_compare_rows_and_baseline(tmp_path: Path) -> None:
    out = tmp_path / "results"
    base_models = {"claude": "default"}
    _file(out, "20261201-090000", _data(
        "baseline", "1111111aaaa", [_task(A, False, 0.2, 2.0, 600), _task(R, False, 0.0, 1.0, 300)],
        base_models,
    ))
    _file(out, "20261202-090000", _data(
        "baseline", "2222222bbbb", [_task(A, True, 1.0, 2.5, 660)], base_models,
    ))
    _file(out, "20261203-100000", _data(
        "swarm", "3333333cccc", [_task(A, True, 1.0, 4.8, 1100), _task(R, False, 0.4, 15.3, 900)],
    ))
    text = results.compare(out)
    lines = text.splitlines()
    rows = [line for line in lines if line.startswith("2026-")]
    assert len(rows) == 3
    # One row per file, oldest first: date, kind, commit, roles, resolved, F2P, cost, time.
    assert rows[2].split() == [
        "2026-12-03", "10:00", "swarm", "3333333", "ffffffff", "1/2", "70%", "$20.10", "33m",
    ]
    assert rows[0].split()[2:6] == ["baseline", "1111111", "ffffffff", "0/2"]
    # The newest baseline per task and model: algorithms from 12-02, regression from 12-01.
    baseline = lines[lines.index(next(x for x in lines if x.startswith("newest baseline"))) + 1:]
    by_task = {line.split()[0]: line.split() for line in baseline if line.strip()}
    assert by_task["test_algorithms"][1:5] == ["claude=default", "2026-12-02", "09:00", "2222222"]
    assert "RESOLVED" in by_task["test_algorithms"]
    assert by_task["test_regression"][1:5] == ["claude=default", "2026-12-01", "09:00", "1111111"]


def test_compare_without_files(tmp_path: Path) -> None:
    assert "no results" in results.compare(tmp_path / "results")
