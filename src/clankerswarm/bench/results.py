"""The bench's results files and `bench compare` (record §8 "Results").

`bench/results/<YYYYMMDD-HHMMSS>-<short-sha>.json`, one per `bench run`, committed by the owner
when they want the data point. Each task entry is record §8's plus `error` (why it failed, or null).
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

from clankerswarm.bench.driver import TaskResult
from clankerswarm.bench.live import short_id

STAMP = "%Y%m%d-%H%M%S"
META_KEYS = (
    "clankerswarm_commit", "roles_hash", "models", "claude_code_version", "dataset", "image",
    "caps",
)


def roles_hash(roles_dir: Path) -> str:
    """The sha256 of the role files' bytes (`*.md`), in name order."""
    digest = hashlib.sha256()
    for path in sorted(roles_dir.glob("*.md"), key=lambda p: p.name):
        digest.update(path.read_bytes())
    return digest.hexdigest()


def totals(tasks: list[TaskResult]) -> dict:
    """Resolved count, mean F2P pass rate, summed cost and wall time."""
    count = len(tasks)
    return {
        "resolved": sum(1 for t in tasks if t.resolved),
        "f2p_pass_rate": round(sum(t.f2p_pass_rate for t in tasks) / count, 4) if count else 0.0,
        "cost_usd": round(sum(t.cost_usd for t in tasks), 4),
        "wall_seconds": sum(t.wall_seconds for t in tasks),
    }


def write(dir: Path, kind: str, meta: dict, tasks: list[TaskResult]) -> Path:
    """The results file of one run, named by the time and the commit's short sha."""
    data: dict = {"kind": kind}
    data.update({key: meta.get(key) for key in META_KEYS})
    data["tasks"] = [task.entry() for task in tasks]
    data["totals"] = totals(tasks)
    dir.mkdir(parents=True, exist_ok=True)
    stem = f"{datetime.now().strftime(STAMP)}-{str(meta.get('clankerswarm_commit') or '')[:7]}"
    path = dir / f"{stem}.json"
    n = 1
    while path.exists():  # two runs in one second
        n += 1
        path = dir / f"{stem}-{n}.json"
    path.write_text(json.dumps(data, indent=2) + "\n")
    return path


def _date(path: Path) -> str:
    try:
        return datetime.strptime(path.name[:15], STAMP).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return "?"


def _model(models: dict | None) -> str:
    return ",".join(f"{k}={v}" for k, v in sorted((models or {}).items())) or "-"


def _load(dir: Path) -> list[tuple[Path, dict]]:
    loaded = []
    for path in sorted(dir.glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except ValueError:
            continue
        if isinstance(data, dict):
            loaded.append((path, data))
    return loaded


def compare(dir: Path) -> str:
    """One row per results file, oldest first (date, kind, commit, roles hash, resolved, mean
    F2P, cost, time), then the newest baseline per task and model."""
    loaded = _load(dir)
    if not loaded:
        return f"no results in {dir}"
    lines = [
        f"{'date':<16}  {'kind':<8}  {'commit':<7}  {'roles':<8}  {'resolved':>8}  "
        f"{'F2P':>4}  {'cost':>8}  {'time':>5}"
    ]
    newest: dict[tuple[str, str], tuple[Path, dict, dict]] = {}
    for path, data in loaded:
        tasks = [t for t in data.get("tasks") or [] if isinstance(t, dict)]
        total = data.get("totals") or {}
        f2p = round(float(total.get("f2p_pass_rate") or 0.0) * 100)
        resolved = f"{int(total.get('resolved') or 0)}/{len(tasks)}"
        cost = f"${float(total.get('cost_usd') or 0.0):.2f}"
        wall = f"{int(total.get('wall_seconds') or 0) // 60}m"
        commit = str(data.get("clankerswarm_commit") or "?")[:7]
        roles = str(data.get("roles_hash") or "?")[:8]
        kind = str(data.get("kind") or "?")
        lines.append(
            f"{_date(path):<16}  {kind:<8}  {commit:<7}  {roles:<8}  {resolved:>8}  "
            f"{str(f2p) + '%':>4}  {cost:>8}  {wall:>5}"
        )
        if data.get("kind") == "baseline":
            for task in tasks:
                newest[(str(task.get("id")), _model(data.get("models")))] = (path, data, task)
    if newest:
        lines += ["", "newest baseline per task and model:"]
        for (task_id, model), (path, data, task) in sorted(newest.items()):
            verdict = "RESOLVED" if task.get("resolved") else "not-resolved"
            lines.append(
                f"{short_id(task_id)}  {model}  {_date(path)}  "
                f"{str(data.get('clankerswarm_commit') or '?')[:7]}  {verdict}  "
                f"F2P {round(float(task.get('f2p_pass_rate') or 0.0) * 100)}%  "
                f"${float(task.get('cost_usd') or 0.0):.2f}  "
                f"{int(task.get('wall_seconds') or 0) // 60}m"
            )
    return "\n".join(lines)
