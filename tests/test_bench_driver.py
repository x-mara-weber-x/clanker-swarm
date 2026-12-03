import io
import json
import os
import subprocess
import tarfile
from pathlib import Path

import pytest
import yaml

from clankerswarm.bench import driver

ID = "mwaskom__seaborn.7001ebe7.test_algorithms.1f0181c2.lv1"
ROW = {"instance_id": ID, "level": 1, "image_name": "seaborn"}


def _event(kind: str, **fields) -> str:
    base = {
        "event": kind, "item": None, "member": None, "status": None, "tokens": 0,
        "cost_usd": 0.0, "elapsed_s": 0, "reason": None,
    }
    return json.dumps(base | fields)


STATS = {
    "since": "2026-12-03T10:00:00Z",
    "totals": {
        "input_tokens": 100, "output_tokens": 200, "cache_read_tokens": 3000,
        "cache_creation_tokens": 400, "cost_usd": 4.8, "request_ms": 0.0, "tool_ms": 0.0,
        "wall_seconds": 1100.0,
    },
    "by_task": [],
    "by_item": [
        {"item": 1, "task": 1, "role": "architect", "status": "done"},
        {"item": 2, "task": 1, "role": "coder", "status": "done"},
        {"item": 3, "task": 1, "role": "code-reviewer", "status": "claimed"},
    ],
    "by_role": [
        {"role": "architect", "cost_usd": 1.0},
        {"role": "coder", "cost_usd": 3.8},
        {"role": None, "cost_usd": 0.0},
    ],
    "by_member": [],
}

REPORT = {
    "resolved": True,
    "pass_rate": 1.0,
    "patch_successfully_applied": True,
    "tests_status": {
        "FAIL_TO_PASS": {"success": ["a"], "failure": []},
        "PASS_TO_PASS": {"success": ["b"], "failure": []},
    },
}

SWARM_LINES = [
    "clankerswarm: host process",
    _event("item_added", item=1, member="orchestrator"),
    _event("item_claimed", item=1, member="architect-1", tokens=10, cost_usd=0.01, elapsed_s=5),
    _event("task_status", status="in_progress", tokens=10, cost_usd=0.01, elapsed_s=5),
    _event("item_done", item=1, member="architect-1", tokens=500, cost_usd=1.0, elapsed_s=300),
    _event("task_status", status="done", tokens=3700, cost_usd=4.8, elapsed_s=1100),
    _event("end", reason="done", tokens=3700, cost_usd=4.8, elapsed_s=1100),
]

BASELINE_LINES = [
    json.dumps({"type": "system", "subtype": "init"}),
    json.dumps({"type": "assistant", "message": {"content": []}}),
    json.dumps({
        "type": "result", "subtype": "success", "total_cost_usd": 2.5, "duration_ms": 600_500,
        "usage": {
            "input_tokens": 11, "output_tokens": 22, "cache_read_input_tokens": 33,
            "cache_creation_input_tokens": 44,
        },
    }),
]


def _members(tar: bytes) -> list[tarfile.TarInfo]:
    with tarfile.open(fileobj=io.BytesIO(tar)) as archive:
        return archive.getmembers()


def _read(tar: bytes, name: str) -> str:
    with tarfile.open(fileobj=io.BytesIO(tar)) as archive:
        return archive.extractfile(name).read().decode()


class FakeFB:
    def __init__(
        self, *, init_ok: bool = True, lines: list[str] | None = None,
        patch: str | None = "diff --git a/x b/x\n", run_exit: int = 0,
        report: dict | None = None,
    ) -> None:
        self.init_ok = init_ok
        self.lines = SWARM_LINES if lines is None else lines
        self.patch = patch
        self.run_exit = run_exit
        self.report = REPORT if report is None else report
        self.calls: list[tuple] = []
        self.tars: dict[str, bytes] = {}
        self.preds: list[dict] = []

    def create_container(self, row: dict) -> str:
        self.calls.append(("create", row["instance_id"]))
        return "ctr"

    def initialize(self, container: str, row: dict) -> bool:
        self.calls.append(("initialize",))
        return self.init_ok

    def exec(self, container, cmd, user="root", stream=None):
        self.calls.append(("exec", user, cmd))
        if "rev-parse --abbrev-ref HEAD" in cmd:
            return 0, "master\n"
        if "clankerswarm run" in cmd or "claude -p" in cmd:
            for line in self.lines:
                stream(line)
            return self.run_exit, ""
        if "stats --json" in cmd:
            return 0, json.dumps(STATS) + "\n"
        return 0, ""

    def put_tar(self, container, path: str, tar: bytes) -> None:
        self.calls.append(("put_tar", path, sorted(m.name for m in _members(tar))))
        self.tars[path] = tar

    def complete(self, container, row) -> str | None:
        self.calls.append(("complete",))
        return self.patch

    def remove(self, container) -> None:
        self.calls.append(("remove",))

    def fetch(self, container, src: str, name: str) -> None:
        self.calls.append(("fetch", src, name))

    def instruction(self, row: dict) -> str:
        return "Implement the bootstrap.\n"

    def evaluate(self, preds: Path, out_dir: Path) -> dict:
        self.calls.append(("evaluate",))
        assert preds.parent == out_dir
        self.preds = [json.loads(line) for line in preds.read_text().splitlines()]
        return {ID: self.report}


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    roles = root / "clankerswarm" / "roles"
    roles.mkdir(parents=True)
    for name in ("architect", "coder", "code-reviewer", "orchestrator"):
        (roles / f"{name}.md").write_text(f"# {name}\n")
    (root / "clankerswarm.yaml").write_text(
        "base: main\nroles:\n  architect: { count: 1, model: opus }\n  coder: { count: 2 }\n"
        "  code-reviewer: { count: 1 }\n"
    )
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / ".credentials.json").write_text('{"token": "secret"}')
    return root


def _run(fb: FakeFB, checkout: Path, tmp_path: Path, mode: str = "swarm", **kw):
    lines: list[str] = []
    result = driver.run_task(
        fb, ROW, mode=mode, caps=driver.Caps(max_cost=15, max_minutes=45),
        checkout=checkout,
        credentials=tmp_path / "home" / ".credentials.json", on_line=lines.append,
        work_dir=tmp_path / "work", **kw,
    )
    return result, lines


def _step(call: tuple) -> str:
    """A call, named by what it does."""
    kind = call[0]
    if kind == "put_tar":
        return f"put_tar {call[1]}"
    if kind == "fetch":
        return f"fetch {call[1]} as {call[2]}"
    if kind != "exec":
        return kind
    user, cmd = call[1], call[2]
    for needle, name in (
        ("chown -R swarm", "chown swarm"),
        ("rev-parse --abbrev-ref HEAD", "base"),
        ("info/exclude", "exclude"),
        ("clankerswarm run", "run"),
        ("claude -p", "claude"),
        ("chown -R root", "chown root"),
        ("merge --ff-only", "fast-forward"),
        ("worktree remove", "remove worktrees"),
        ("stats --json", "stats"),
    ):
        if needle in cmd:
            return f"{name} as {user}"
    return f"exec {cmd!r} as {user}"


def test_swarm_task_steps_in_order(checkout: Path, tmp_path: Path) -> None:
    fb = FakeFB()
    result, lines = _run(fb, checkout, tmp_path)

    assert [_step(c) for c in fb.calls] == [
        "create",
        "initialize",
        "chown swarm as root",
        "base as swarm",
        "put_tar /testbed",
        "exclude as root",
        "put_tar /home/swarm",
        "put_tar /tmp",
        "run as swarm",
        f"fetch /testbed/.cache/clankerswarm/log as {ID}.swarm",
        "chown root as root",
        "fast-forward as root",
        "remove worktrees as root",
        "stats as root",
        "complete",
        "remove",
        "evaluate",
    ]
    # The swarm's config and roles, owned by swarm; never the orchestrator's role file.
    swarm_tar = fb.tars["/testbed"]
    assert {m.name: (m.uid, m.gid) for m in _members(swarm_tar)} == {
        "clankerswarm.yaml": (1001, 1001),
        "clankerswarm": (1001, 1001),
        "clankerswarm/roles": (1001, 1001),
        "clankerswarm/roles/architect.md": (1001, 1001),
        "clankerswarm/roles/coder.md": (1001, 1001),
        "clankerswarm/roles/code-reviewer.md": (1001, 1001),
    }
    cfg = yaml.safe_load(_read(swarm_tar, "clankerswarm.yaml"))
    assert cfg["base"] == "master"
    assert cfg["roles"] == {
        "architect": {"count": 1, "model": "opus", "permission_mode": "bypassPermissions"},
        "coder": {"count": 2, "permission_mode": "bypassPermissions"},
        "code-reviewer": {"count": 1, "permission_mode": "bypassPermissions"},
    }
    exclude = next(c[2] for c in fb.calls if c[0] == "exec" and "info/exclude" in c[2])
    for entry in ("clankerswarm.yaml", "clankerswarm/", ".cache/"):
        assert entry in exclude
    # The credentials: a fresh file owned by swarm, private.
    creds = {m.name: m for m in _members(fb.tars["/home/swarm"])}
    assert set(creds) == {".claude", ".claude/.credentials.json"}
    assert (creds[".claude/.credentials.json"].uid, creds[".claude/.credentials.json"].mode) == (
        1001, 0o600,
    )
    assert _read(fb.tars["/home/swarm"], ".claude/.credentials.json") == '{"token": "secret"}'
    assert "Implement the bootstrap." in _read(
        fb.tars["/tmp"], "clankerswarm-bench/instruction.md"
    )
    run = next(c[2] for c in fb.calls if c[0] == "exec" and "clankerswarm run" in c[2])
    assert "--host process" in run
    assert "CLANKERSWARM_ORCHESTRATOR_CMD=" in run
    assert "clankerswarm.bench.orchestrate" in run
    assert "--max-cost 15" in run and "--max-minutes 45" in run

    assert result.id == ID
    assert result.capped is None and result.error is None
    assert result.patch == "diff --git a/x b/x\n"
    assert result.tokens == {"input": 100, "output": 200, "cache_read": 3000, "cache_creation": 400}
    assert result.cost_usd == 4.8
    assert result.wall_seconds == 1100
    assert (result.items, result.items_done) == (3, 2)
    assert result.by_role == {"architect": {"cost_usd": 1.0}, "coder": {"cost_usd": 3.8}}
    assert (result.resolved, result.f2p_pass_rate, result.p2p_pass) == (True, 1.0, True)
    assert fb.preds == [{
        "instance_id": ID, "model_patch": "diff --git a/x b/x\n",
        "model_name_or_path": "clankerswarm-swarm", "n_attempt": 1,
    }]
    assert lines[0].startswith("[1/1] test_algorithms · prepared /testbed (")
    assert "[1/1] test_algorithms · item 1 claimed by architect-1 · 10 tok · $0.01 · 0m" in lines
    assert not any("clankerswarm: host" in line for line in lines)
    assert sum("task done" in line for line in lines) == 1
    assert lines[-1] == "[1/1] test_algorithms · RESOLVED (F2P 100%)"
    assert "patch" not in result.entry() and result.entry()["id"] == ID


def test_capped_task_still_scored(checkout: Path, tmp_path: Path) -> None:
    fb = FakeFB(
        lines=[_event("end", reason="cost", tokens=9, cost_usd=15.3, elapsed_s=900)],
        report={**REPORT, "resolved": False, "pass_rate": 0.4},
    )
    result, lines = _run(fb, checkout, tmp_path)
    assert result.capped == "cost"
    assert result.patch == "diff --git a/x b/x\n"
    assert ("complete",) in fb.calls and ("evaluate",) in fb.calls
    assert (result.resolved, result.f2p_pass_rate) == (False, 0.4)
    assert any("cost cap reached" in line and "scoring…" in line for line in lines)
    assert lines[-1].endswith("capped: cost")


def test_baseline_reads_result_line(checkout: Path, tmp_path: Path) -> None:
    fb = FakeFB(lines=BASELINE_LINES)
    result, lines = _run(fb, checkout, tmp_path, mode="baseline")
    steps = [_step(c) for c in fb.calls]
    assert steps == [
        "create", "initialize", "chown swarm as root", "put_tar /home/swarm", "put_tar /tmp",
        "claude as swarm", f"fetch /tmp/baseline.jsonl as {ID}.baseline", "chown root as root",
        "complete", "remove", "evaluate",
    ]
    cmd = next(c[2] for c in fb.calls if c[0] == "exec" and "claude -p" in c[2])
    for arg in (
        "--permission-mode bypassPermissions", "--output-format stream-json", "--verbose",
        "--max-budget-usd 15",
    ):
        assert arg in cmd
    assert "clankerswarm" not in cmd.replace("/tmp/clankerswarm-bench", "")
    assert result.tokens == {"input": 11, "output": 22, "cache_read": 33, "cache_creation": 44}
    assert result.cost_usd == 2.5
    assert result.wall_seconds == 600
    assert (result.items, result.items_done, result.by_role) == (0, 0, {})
    assert result.capped is None
    assert fb.preds[0]["model_name_or_path"] == "clankerswarm-baseline"
    assert lines[-1] == "[1/1] test_algorithms · RESOLVED (F2P 100%)"


def test_baseline_time_cap(checkout: Path, tmp_path: Path) -> None:
    fb = FakeFB(lines=BASELINE_LINES[:2], run_exit=124)
    result, _ = _run(fb, checkout, tmp_path, mode="baseline")
    cmd = next(c[2] for c in fb.calls if c[0] == "exec" and "claude -p" in c[2])
    assert "timeout 2700" in cmd
    assert result.capped == "time"
    assert ("complete",) in fb.calls


def test_baseline_cost_cap(checkout: Path, tmp_path: Path) -> None:
    """`--max-budget-usd` stops claude with an `error_max_budget_usd` result: capped, no error."""
    fb = FakeFB(lines=BASELINE_LINES[:2] + [json.dumps({
        "type": "result", "subtype": "error_max_budget_usd", "is_error": True,
        "total_cost_usd": 15.2, "duration_ms": 900_000, "usage": {"input_tokens": 5},
    })], run_exit=1)
    result, lines = _run(fb, checkout, tmp_path, mode="baseline")
    assert result.capped == "cost"
    assert result.error is None
    assert result.cost_usd == 15.2
    assert ("complete",) in fb.calls and ("evaluate",) in fb.calls
    assert any("cost cap reached" in line for line in lines)
    assert lines[-1].endswith("capped: cost")


def test_container_removed_on_failure(checkout: Path, tmp_path: Path) -> None:
    fb = FakeFB(init_ok=False)
    result, lines = _run(fb, checkout, tmp_path)
    assert [c[0] for c in fb.calls] == ["create", "initialize", "remove"]
    assert result.error == "preparing /testbed failed"
    assert (result.resolved, result.patch) == (False, "")
    assert lines[-1] == "[1/1] test_algorithms · FAILED: preparing /testbed failed"


def test_container_removed_when_a_step_raises(checkout: Path, tmp_path: Path) -> None:
    class Broken(FakeFB):
        def put_tar(self, container, path, tar):
            raise RuntimeError("docker went away")

    fb = Broken()
    result, _ = _run(fb, checkout, tmp_path)
    assert fb.calls[-1] == ("remove",)
    assert result.error == "docker went away"


def test_no_patch_is_not_evaluated(checkout: Path, tmp_path: Path) -> None:
    fb = FakeFB(patch=None)
    result, _ = _run(fb, checkout, tmp_path)
    assert ("evaluate",) not in fb.calls
    assert result.error == "patch extraction failed"
    assert (result.resolved, result.f2p_pass_rate, result.p2p_pass) == (False, 0.0, False)


def test_run_tasks_numbers_lines(checkout: Path, tmp_path: Path) -> None:
    rows = [ROW, {**ROW, "instance_id": ID.replace("test_algorithms", "test_regression")}]
    fb = FakeFB()
    fb.evaluate = lambda preds, out_dir: {  # type: ignore[method-assign]
        json.loads(preds.read_text())["instance_id"]: REPORT
    }
    lines: list[str] = []
    results = driver.run_tasks(
        fb, rows, mode="swarm", caps=driver.Caps(15, 45),
        checkout=checkout,
        credentials=tmp_path / "home" / ".credentials.json", on_line=lines.append,
        work_dir=tmp_path / "work", jobs=2,
    )
    assert [r.id for r in results] == [row["instance_id"] for row in rows]
    assert any(line.startswith("[2/2] test_regression · ") for line in lines)
    assert any(line.startswith("[1/2] test_algorithms · ") for line in lines)


def test_featurebench_remove_leaves_removal_to_stop_container() -> None:
    # FeatureBench's `stop_container` stops and removes the container itself; a second
    # `remove` would raise NotFound from Docker on every real task.
    calls: list[str] = []

    class Container:
        def remove(self, force: bool = False) -> None:
            calls.append("container.remove")

    class Manager:
        def stop_container(self, container: object, force: bool = False) -> None:
            calls.append(f"stop_container force={force}")

    fb = object.__new__(driver.FeatureBench)
    fb.cm = Manager()
    fb.remove(Container())
    assert calls == ["stop_container force=True"]


@pytest.mark.parametrize(
    ("lines", "run_exit", "error"),
    [
        (BASELINE_LINES[:2], 1, "claude -p exited 1 without a result line"),
        (
            BASELINE_LINES[:2] + [json.dumps({
                "type": "result", "subtype": "error_during_execution", "is_error": True,
                "total_cost_usd": 0.7, "duration_ms": 30_000, "usage": {"input_tokens": 5},
            })],
            1,
            "claude -p ended in error: error_during_execution",
        ),
    ],
)
def test_baseline_failure_is_an_error(
    checkout: Path, tmp_path: Path, lines: list[str], run_exit: int, error: str,
) -> None:
    fb = FakeFB(lines=lines, run_exit=run_exit)
    result, _ = _run(fb, checkout, tmp_path, mode="baseline")
    assert result.error == error
    assert result.capped is None
    # Whatever it left in /testbed is still extracted and scored.
    assert ("complete",) in fb.calls and ("evaluate",) in fb.calls


@pytest.mark.parametrize(
    ("needle", "error"),
    [
        ("worktree remove", "removing the worktrees failed (1): busy"),
        ("stats --json", "stats failed (1): busy"),
    ],
)
def test_worktrees_and_stats_are_best_effort(
    checkout: Path, tmp_path: Path, needle: str, error: str,
) -> None:
    class Failing(FakeFB):
        def exec(self, container, cmd, user="root", stream=None):
            if needle in cmd:
                self.calls.append(("exec", user, cmd))
                return 1, "busy\n"
            return super().exec(container, cmd, user, stream)

    fb = Failing()
    result, _ = _run(fb, checkout, tmp_path)
    assert result.error == error
    assert result.patch == "diff --git a/x b/x\n"
    assert [_step(c) for c in fb.calls][-6:] == [
        "fast-forward as root", "remove worktrees as root", "stats as root",
        "complete", "remove", "evaluate",
    ]


def test_score_dir_already_there_is_the_tasks_error(checkout: Path, tmp_path: Path) -> None:
    (tmp_path / "work" / ID).mkdir(parents=True)
    fb = FakeFB()
    result, _ = _run(fb, checkout, tmp_path)
    assert ("evaluate",) not in fb.calls
    assert result.error is not None and result.error.startswith("evaluation failed: ")
    assert result.resolved is False


@pytest.mark.parametrize("mode", ["swarm", "baseline"])
def test_a_failing_fetch_does_not_fail_the_task(
    checkout: Path, tmp_path: Path, mode: str,
) -> None:
    """The agents' logs are kept best effort: a fetch that raises leaves the task as it was."""
    class NoLogs(FakeFB):
        def fetch(self, container, src, name):
            self.calls.append(("fetch", src, name))
            raise RuntimeError("no such file")

    fb = NoLogs(lines=BASELINE_LINES if mode == "baseline" else None)
    result, lines = _run(fb, checkout, tmp_path, mode=mode)
    assert any(c[0] == "fetch" for c in fb.calls)
    assert result.error is None
    assert result.patch == "diff --git a/x b/x\n"
    assert ("evaluate",) in fb.calls
    assert lines[-1] == "[1/1] test_algorithms · RESOLVED (F2P 100%)"


def test_baseline_cmd_keeps_its_stream_and_the_timeout_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The baseline's stream is teed to its log, and `timeout`'s 124 is still the command's exit
    (claude's, not tee's), so a time cap still reads as `capped: time`."""
    testbed = tmp_path / "testbed"
    testbed.mkdir()
    instruction = tmp_path / "instruction.md"
    instruction.write_text("Implement it.\n")
    log = tmp_path / "baseline.jsonl"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_timeout = bin_dir / "timeout"
    fake_timeout.write_text('#!/bin/sh\necho \'{"type": "system"}\'\nexit 124\n')
    fake_timeout.chmod(0o755)
    monkeypatch.setattr(driver, "TESTBED", str(testbed))
    monkeypatch.setattr(driver, "INSTRUCTION", str(instruction))
    monkeypatch.setattr(driver, "BASELINE_LOG", str(log))

    cmd = driver._baseline_cmd(driver.Caps(max_cost=15, max_minutes=45))
    done = subprocess.run(
        ["bash", "-c", cmd], capture_output=True, text=True,
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )
    assert done.returncode == driver.TIMEOUT_EXIT
    assert done.stdout == '{"type": "system"}\n'
    assert log.read_text() == '{"type": "system"}\n'
