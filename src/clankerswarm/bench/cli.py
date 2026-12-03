"""`clankerswarm bench run` and `bench compare`.

`run` refuses, with one line and before any image or container, on Python below 3.12, without
featurebench, without `~/.claude/.credentials.json`, without `docker`, or with a task id not of
the seaborn image; then builds the layer (when missing), runs the tasks through the driver with
live output, and writes the results file under `bench/results/`.
"""

from __future__ import annotations

import argparse
import importlib.util
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import yaml

from clankerswarm import paths, runner
from clankerswarm.bench import BenchError, results
from clankerswarm.bench.driver import Caps, FeatureBench, run_tasks, swarm_config
from clankerswarm.bench.image import DockerCli, ensure_layer
from clankerswarm.bench.tasks import (
    DATASET,
    INSTALL_HINT,
    REVISION,
    SEABORN_IMAGE,
    load_rows,
    select,
)

RESULTS_DIR = Path("bench") / "results"
BASELINE_MODELS = {"claude": "default"}  # the baseline's `claude -p` runs without --model

__all__ = [
    "FeatureBench", "add_parser", "claude_version", "compare", "ensure_layer", "load_rows",
    "run", "run_tasks",
]


def add_parser(sub: argparse._SubParsersAction) -> None:
    bench = sub.add_parser("bench", help="score the swarm on FeatureBench's seaborn tasks")
    bench_sub = bench.add_subparsers(dest="bench_command", required=True)
    run_cmd = bench_sub.add_parser("run", help="run, score and record tasks in containers")
    run_cmd.add_argument(
        "--tasks", nargs="+", default=["lite"], metavar="lite|all|ID",
        help="lite (the default 3), all (the 9 seaborn tasks) or task ids",
    )
    run_cmd.add_argument(
        "--baseline", action="store_true", help="one plain `claude -p` per task, no swarm"
    )
    run_cmd.add_argument("--max-cost", type=float, default=15.0, help="USD per task (15)")
    run_cmd.add_argument("--max-minutes", type=float, default=45.0, help="per task (45)")
    run_cmd.add_argument("--jobs", type=int, default=1, help="tasks in parallel (1)")
    bench_sub.add_parser("compare", help="the results files side by side")


# Seams, faked in the tests.


def _which(name: str) -> str | None:
    return shutil.which(name)


def _importable(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def claude_version(image: str) -> str:
    """`claude --version` in the layer image (a throwaway container), or "unknown"."""
    out = subprocess.run(
        ["docker", "run", "--rm", "--user", "swarm", "--entrypoint", "claude", image,
         "--version"],
        capture_output=True, text=True,
    )
    return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else "unknown"


def _commit(root: Path) -> str:
    out = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True
    )
    return out.stdout.strip() or "unknown"


def _root() -> Path:
    root = paths.checkout_root(Path.cwd())
    if root is None:
        raise BenchError("run bench from a clankerswarm checkout")
    return root


def _credentials() -> Path:
    return Path.home() / ".claude" / ".credentials.json"


def _preflight(args: argparse.Namespace) -> list[dict]:
    """Every refusal before anything is built or started; the selected rows."""
    if tuple(sys.version_info[:2]) < (3, 12):
        version = ".".join(str(n) for n in sys.version_info[:2])
        raise BenchError(f"bench needs Python >= 3.12 (featurebench); this is {version}")
    if not _importable("featurebench"):
        raise BenchError(f"bench needs featurebench: {INSTALL_HINT}")
    if not _credentials().is_file():
        raise BenchError(f"no {_credentials()}: log in with `claude` first")
    if _which("docker") is None:
        raise BenchError("bench needs docker on PATH")
    if args.max_cost <= 0 or args.max_minutes <= 0 or args.jobs < 1:
        raise BenchError("--max-cost and --max-minutes must be > 0, --jobs >= 1")
    return select(load_rows(), args.tasks)


def run(args: argparse.Namespace) -> int:
    """A refusal raises `BenchError` (exit 4 in the caller); a later failure exits 1."""
    rows = _preflight(args)
    root = _root()
    try:
        return _run(args, rows, root)
    except BenchError as exc:
        print(f"clankerswarm: bench: {exc}", file=sys.stderr)
        return 1


def _run(args: argparse.Namespace, rows: list[dict], root: Path) -> int:
    mode = "baseline" if args.baseline else "swarm"
    caps = Caps(max_cost=args.max_cost, max_minutes=args.max_minutes)
    if mode == "swarm":
        roles = yaml.safe_load(swarm_config(root, "main"))["roles"]
        models = {name: spec.get("model") or "default" for name, spec in roles.items()}
    else:
        models = dict(BASELINE_MODELS)

    image = ensure_layer(DockerCli(), root)
    stamp = datetime.now().strftime(results.STAMP)
    cache = root / ".cache" / "bench"
    fb = FeatureBench(image, cache / "logs" / stamp)
    print(
        f"bench: {len(rows)} task(s), {mode}, caps ${caps.max_cost:g} and "
        f"{caps.max_minutes:g} min per task, jobs {args.jobs}", flush=True,
    )
    tasks = run_tasks(
        fb, rows, mode=mode, caps=caps, checkout=root, credentials=_credentials(),
        on_line=lambda line: print(line, flush=True), work_dir=cache / "eval" / stamp,
        jobs=args.jobs,
    )
    meta = {
        "clankerswarm_commit": _commit(root),
        "roles_hash": results.roles_hash(runner.roles_dir(root)),
        "models": models,
        "claude_code_version": claude_version(image),
        "dataset": f"{DATASET}@{REVISION}",
        "image": SEABORN_IMAGE,
        "caps": {"max_cost": caps.max_cost, "max_minutes": caps.max_minutes},
    }
    path = results.write(root / RESULTS_DIR, mode, meta, tasks)
    total = results.totals(tasks)
    print(
        f"bench: {total['resolved']}/{len(tasks)} resolved, ${total['cost_usd']:.2f}; "
        f"results in {path.relative_to(root)}"
    )
    return 0


def compare(args: argparse.Namespace) -> int:
    print(results.compare(_root() / RESULTS_DIR))
    return 0
