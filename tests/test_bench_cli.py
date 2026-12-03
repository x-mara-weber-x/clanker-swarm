import json
import sys
from pathlib import Path

import pytest

from clankerswarm import cli
from clankerswarm.bench import cli as bench_cli
from clankerswarm.bench.driver import Caps, TaskResult
from clankerswarm.bench.tasks import LITE_IDS, SEABORN_IMAGE

FOREIGN = "astropy__astropy.b0db0daa.test_basic_rgb.067e927c.lv1"
ROWS = [{"instance_id": i, "image_name": SEABORN_IMAGE} for i in LITE_IDS] + [
    {"instance_id": FOREIGN, "image_name": "libercoders/featurebench-specs_astropy"},
]


class Calls:
    def __init__(self) -> None:
        self.containers = 0
        self.layer = 0
        self.run: dict | None = None


@pytest.fixture
def bench(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Calls:
    """A checkout with roles, a logged-in home, docker on PATH, featurebench importable;
    every Docker and FeatureBench step faked."""
    roles = repo / "clankerswarm" / "roles"
    roles.mkdir(parents=True)
    for name in ("architect", "coder", "orchestrator"):
        (roles / f"{name}.md").write_text(f"# {name}\n")
    (repo / "clankerswarm.yaml").write_text(
        "roles:\n  architect: { count: 1, model: opus }\n  coder: { count: 2 }\n"
    )
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / ".credentials.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(repo)
    monkeypatch.setattr(sys, "version_info", (3, 12, 4, "final", 0))
    monkeypatch.setattr(bench_cli, "_which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(bench_cli, "_importable", lambda name: True)
    monkeypatch.setattr(bench_cli, "load_rows", lambda: ROWS)
    monkeypatch.setattr(bench_cli, "claude_version", lambda image: "2.1.332 (Claude Code)")
    calls = Calls()

    def ensure_layer(docker, source_dir):
        calls.layer += 1
        return "clankerswarm-bench:0123456789ab"

    class FakeFB:
        def __init__(self, image: str, log_dir: Path) -> None:
            calls.containers += 1

    def run_tasks(fb, rows, *, mode, caps, checkout, credentials, on_line, work_dir, jobs):
        calls.run = {
            "mode": mode, "caps": caps, "jobs": jobs, "ids": [r["instance_id"] for r in rows],
            "checkout": checkout, "credentials": credentials,
        }
        on_line("[1/3] test_algorithms · prepared /testbed (41s)")
        return [TaskResult(id=r["instance_id"], cost_usd=1.0) for r in rows]

    monkeypatch.setattr(bench_cli, "ensure_layer", ensure_layer)
    monkeypatch.setattr(bench_cli, "FeatureBench", FakeFB)
    monkeypatch.setattr(bench_cli, "run_tasks", run_tasks)
    return calls


def _refused(capsys, calls: Calls, argv: list[str], needle: str) -> None:
    assert cli.main(argv) == cli.EXIT_REFUSED
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1, err
    assert needle in err[0]
    assert (calls.containers, calls.layer, calls.run) == (0, 0, None)


def test_bench_refusals(bench: Calls, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setattr(sys, "version_info", (3, 11, 9, "final", 0))
    _refused(capsys, bench, ["bench", "run"], "Python >= 3.12")
    monkeypatch.setattr(sys, "version_info", (3, 12, 4, "final", 0))

    monkeypatch.setattr(bench_cli, "_importable", lambda name: name != "featurebench")
    _refused(capsys, bench, ["bench", "run"], "clankerswarm[bench]")
    monkeypatch.setattr(bench_cli, "_importable", lambda name: True)

    credentials = Path.home() / ".claude" / ".credentials.json"
    credentials.rename(credentials.with_name("moved.json"))
    _refused(capsys, bench, ["bench", "run"], ".credentials.json")
    credentials.with_name("moved.json").rename(credentials)

    monkeypatch.setattr(bench_cli, "_which", lambda name: None)
    _refused(capsys, bench, ["bench", "run"], "docker")
    monkeypatch.setattr(bench_cli, "_which", lambda name: f"/usr/bin/{name}")

    _refused(capsys, bench, ["bench", "run", "--tasks", FOREIGN], FOREIGN)


def test_bench_run_defaults(bench: Calls, repo: Path, capsys) -> None:
    assert cli.main(["bench", "run"]) == cli.EXIT_OK
    assert bench.run is not None
    assert bench.run["mode"] == "swarm"
    assert bench.run["caps"] == Caps(max_cost=15, max_minutes=45)
    assert bench.run["jobs"] == 1
    assert bench.run["ids"] == LITE_IDS
    assert bench.run["checkout"] == repo
    assert bench.run["credentials"] == Path.home() / ".claude" / ".credentials.json"
    out = capsys.readouterr().out
    assert "[1/3] test_algorithms · prepared /testbed (41s)" in out
    files = list((repo / "bench" / "results").glob("*.json"))
    assert len(files) == 1
    assert str(files[0].relative_to(repo)) in out
    data = json.loads(files[0].read_text())
    assert data["kind"] == "swarm"
    assert data["caps"] == {"max_cost": 15, "max_minutes": 45}
    assert data["models"] == {"architect": "opus", "coder": "default"}
    assert data["claude_code_version"] == "2.1.332 (Claude Code)"
    assert data["dataset"] == "LiberCoders/FeatureBench@v1.1"
    assert data["image"] == SEABORN_IMAGE
    commit = data["clankerswarm_commit"]
    assert len(commit) == 40
    assert files[0].name.endswith(f"-{commit[:7]}.json")
    assert [t["id"] for t in data["tasks"]] == LITE_IDS


def test_bench_run_options(bench: Calls, repo: Path) -> None:
    argv = [
        "bench", "run", "--tasks", "all", "--baseline", "--max-cost", "5",
        "--max-minutes", "20", "--jobs", "2",
    ]
    assert cli.main(argv) == cli.EXIT_OK
    assert bench.run is not None
    assert bench.run["mode"] == "baseline"
    assert bench.run["caps"] == Caps(max_cost=5, max_minutes=20)
    assert bench.run["jobs"] == 2
    assert bench.run["ids"] == LITE_IDS
    data = json.loads(next((repo / "bench" / "results").glob("*.json")).read_text())
    assert data["kind"] == "baseline"
    assert data["models"] == {"claude": "default"}


def test_bench_compare(bench: Calls, repo: Path, capsys) -> None:
    assert cli.main(["bench", "compare"]) == cli.EXIT_OK
    assert "no results" in capsys.readouterr().out
