"""The bench driver, on the host: one FeatureBench task through the swarm (or the baseline).

Per task (record §8 "One task, step by step"): a container from the layer image, `/testbed`
prepared by FeatureBench as root, handed to `swarm` with the swarm's config and roles (kept out of
the patch through `.git/info/exclude`), the owner's credentials copied in, `clankerswarm run --host
process` as `swarm` with the bench orchestrator, then `/testbed` back to root, the base branch
fast-forwarded to the task branch, the worktrees removed, `stats --json`, the patch extracted, the
container removed; last, the patch scored by FeatureBench's evaluator. The baseline runs one plain
`claude -p` instead of the swarm. Docker and FeatureBench sit behind `FeatureBenchLike`.
"""

from __future__ import annotations

import io
import json
import shlex
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

import yaml

from clankerswarm import config, runner
from clankerswarm.bench import BenchError, live
from clankerswarm.bench.tasks import REVISION, SPLIT, level

TESTBED = "/testbed"
SWARM_UID = 1001
SWARM_HOME = "/home/swarm"
SCRATCH = "/tmp/clankerswarm-bench"
INSTRUCTION = f"{SCRATCH}/instruction.md"
# The agents' own output, fetched beside the task's log before the container goes.
SWARM_LOG = f"{TESTBED}/.cache/clankerswarm/log"
BASELINE_LOG = "/tmp/baseline.jsonl"
ORCHESTRATOR_PYTHON = "/opt/clankerswarm/bin/python"
EXCLUDED = ("clankerswarm.yaml", "clankerswarm/", ".cache/")
TOKEN_KEYS = ("input", "output", "cache_read", "cache_creation")
STATS_TOKENS = {
    "input": "input_tokens", "output": "output_tokens", "cache_read": "cache_read_tokens",
    "cache_creation": "cache_creation_tokens",
}
RESULT_TOKENS = {
    "input": "input_tokens", "output": "output_tokens", "cache_read": "cache_read_input_tokens",
    "cache_creation": "cache_creation_input_tokens",
}
TIMEOUT_EXIT = 124
# The result line's subtype when `--max-budget-usd` stopped `claude -p`.
BUDGET_SUBTYPE = "error_max_budget_usd"

Mode = Literal["swarm", "baseline"]


class FeatureBenchLike(Protocol):
    def create_container(self, row: dict) -> Any: ...
    def initialize(self, container: Any, row: dict) -> bool: ...
    def exec(
        self, container: Any, cmd: str, user: str = "root",
        stream: Callable[[str], None] | None = None,
    ) -> tuple[int, str]: ...
    def put_tar(self, container: Any, path: str, tar: bytes) -> None: ...
    def complete(self, container: Any, row: dict) -> str | None: ...
    def remove(self, container: Any) -> None: ...
    def fetch(self, container: Any, src: str, name: str) -> None: ...
    def instruction(self, row: dict) -> str: ...
    def evaluate(self, preds: Path, out_dir: Path) -> dict[str, dict]: ...


@dataclass(frozen=True)
class Caps:
    max_cost: float = 15.0
    max_minutes: float = 45.0


@dataclass
class TaskResult:
    """One `tasks[]` entry of the results file (record §8 "Results"), plus the patch."""

    id: str
    resolved: bool = False
    f2p_pass_rate: float = 0.0
    p2p_pass: bool = False
    capped: str | None = None
    tokens: dict[str, int] = field(default_factory=lambda: dict.fromkeys(TOKEN_KEYS, 0))
    cost_usd: float = 0.0
    wall_seconds: int = 0
    items: int = 0
    items_done: int = 0
    by_role: dict[str, dict[str, float]] = field(default_factory=dict)
    error: str | None = None
    patch: str = ""

    def entry(self) -> dict:
        """The results file's entry: every field but the patch."""
        data = asdict(self)
        del data["patch"]
        return data


# The swarm's files in /testbed.


def swarm_config(checkout: Path, base: str) -> str:
    """`clankerswarm.yaml` for `/testbed`: the checkout's roles with a role file, each with its
    count and model, `permission_mode: bypassPermissions`, `base` the prepared branch."""
    loaded = config.load_config(checkout)
    files = {path.stem for path in runner.roles_dir(checkout).glob("*.md")} - config.RESERVED_ROLES
    if loaded.roles:
        chosen = [(name, role.count, role.model) for name, role in loaded.roles.items()
                  if name in files]
    else:
        chosen = [(name, 1, None) for name in sorted(files)]
    roles = {}
    for name, count, model in chosen:
        spec: dict[str, Any] = {"count": count}
        if model is not None:
            spec["model"] = model
        spec["permission_mode"] = "bypassPermissions"
        roles[name] = spec
    return yaml.safe_dump({"base": base, "roles": roles}, sort_keys=False)


def _tar(entries: list[tuple[str, bytes | None, int]]) -> bytes:
    """A tar of `(name, content or None for a directory, mode)`, every entry owned by swarm."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, content, mode in entries:
            info = tarfile.TarInfo(name)
            info.uid = info.gid = SWARM_UID
            info.uname = info.gname = "swarm"
            info.mode = mode
            info.mtime = int(time.time())
            if content is None:
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
            else:
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def _swarm_tar(checkout: Path, base: str) -> bytes:
    text = swarm_config(checkout, base)
    entries: list[tuple[str, bytes | None, int]] = [
        ("clankerswarm.yaml", text.encode(), 0o644),
        ("clankerswarm", None, 0o755),
        ("clankerswarm/roles", None, 0o755),
    ]
    for name in yaml.safe_load(text)["roles"]:
        entries.append(
            (f"clankerswarm/roles/{name}.md", runner.role_file(checkout, name).read_bytes(), 0o644)
        )
    return _tar(entries)


def _credentials_tar(credentials: Path) -> bytes:
    return _tar([
        (".claude", None, 0o700),
        (".claude/.credentials.json", credentials.read_bytes(), 0o600),
    ])


def _instruction_tar(instruction: str) -> bytes:
    return _tar([
        ("clankerswarm-bench", None, 0o755),
        ("clankerswarm-bench/instruction.md", instruction.encode(), 0o644),
    ])


# The commands run in the container.


def _orchestrator_cmd(caps: Caps) -> str:
    return (
        f"{ORCHESTRATOR_PYTHON} -m clankerswarm.bench.orchestrate --instruction-file "
        f"{INSTRUCTION} --max-cost {caps.max_cost:g} --max-minutes {caps.max_minutes:g}"
    )


def _run_cmd(caps: Caps) -> str:
    return (
        f"cd {TESTBED} && HOME={SWARM_HOME} "
        f"CLANKERSWARM_ORCHESTRATOR_CMD={shlex.quote(_orchestrator_cmd(caps))} "
        "clankerswarm run --host process"
    )


def _baseline_cmd(caps: Caps) -> str:
    return (
        f"cd {TESTBED} && HOME={SWARM_HOME} timeout {int(caps.max_minutes * 60)} "
        f'claude -p "$(cat {INSTRUCTION})" --permission-mode bypassPermissions '
        f"--output-format stream-json --verbose --max-budget-usd {caps.max_cost:g} < /dev/null"
        # The stream kept for the audit; claude's exit (124 when `timeout` stopped it) kept too.
        f" | tee {BASELINE_LOG}; exit ${{PIPESTATUS[0]}}"
    )


EXCLUDE_CMD = (
    f"printf '%s\\n' {' '.join(shlex.quote(e) for e in EXCLUDED)} "
    f">> {TESTBED}/.git/info/exclude"
)
# Only work that reached the task branch counts: the base fast-forwards to it (a sub-item
# branch, `<task branch>--<member>-item-<n>`, is never the task's).
FAST_FORWARD_CMD = (
    f"cd {TESTBED} && branch=$(git for-each-ref --format='%(refname:short)' "
    "'refs/heads/swarm/*' | grep -v -- '--' | head -n 1) && "
    'if [ -n "$branch" ]; then git merge --ff-only -q "$branch"; fi'
)
REMOVE_WORKTREES_CMD = (
    f"cd {TESTBED} && git worktree list --porcelain | sed -n 's/^worktree //p' | tail -n +2 | "
    'while read -r w; do git worktree remove --force "$w"; done; git worktree prune'
)


def _json_line(line: str) -> dict | None:
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        data = json.loads(line)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _from_stats(result: TaskResult, data: dict) -> None:
    totals = data.get("totals") or {}
    result.tokens = {key: int(totals.get(column) or 0) for key, column in STATS_TOKENS.items()}
    result.cost_usd = float(totals.get("cost_usd") or 0.0)
    items = [row for row in data.get("by_item") or [] if row.get("task") is not None]
    result.items = len(items)
    result.items_done = sum(1 for row in items if row.get("status") == "done")
    result.by_role = {
        row["role"]: {"cost_usd": float(row.get("cost_usd") or 0.0)}
        for row in data.get("by_role") or [] if row.get("role")
    }


def _swarm_files(fb: FeatureBenchLike, container: Any, checkout: Path) -> None:
    """The swarm's config and roles into `/testbed`, `base` the branch the preparation made,
    and kept out of the patch."""
    # As swarm: `/testbed` is swarm's by now, and the image's git refuses another user's repository.
    code, out = fb.exec(container, f"git -C {TESTBED} rev-parse --abbrev-ref HEAD", user="swarm")
    base = out.strip()
    if code != 0 or not base:
        raise BenchError(f"no branch in {TESTBED}: {out.strip()}")
    fb.put_tar(container, TESTBED, _swarm_tar(checkout, base))
    _check(fb.exec(container, EXCLUDE_CMD), "excluding the swarm's files")


def _check(outcome: tuple[int, str], what: str) -> str:
    code, out = outcome
    if code != 0:
        raise BenchError(f"{what} failed ({code}): {out.strip()[-300:]}")
    return out


def run_task(
    fb: FeatureBenchLike,
    row: dict,
    *,
    mode: Mode,
    caps: Caps,
    checkout: Path,
    credentials: Path,
    on_line: Callable[[str], None],
    work_dir: Path | None = None,
    index: int = 1,
    total: int = 1,
) -> TaskResult:
    """One task through the swarm (or the baseline), extracted and scored.

    A cap reached still extracts and scores the work as it stands (`capped`); a failed step
    marks the result `error`; the container is removed whatever happens. `work_dir` holds the
    evaluator's input and output (a fresh temp dir when None).
    """
    instance_id = row["instance_id"]
    short = live.short_id(instance_id)
    result = TaskResult(id=instance_id)

    def show(event: dict) -> None:
        on_line(live.format(index, total, short, event))

    container = None
    try:
        started = time.monotonic()
        container = fb.create_container(row)
        if not fb.initialize(container, row):
            raise BenchError("preparing /testbed failed")
        show({"event": "prepared", "elapsed_s": int(time.monotonic() - started)})
        _check(fb.exec(container, f"chown -R swarm:swarm {TESTBED}"), "chown to swarm")
        if mode == "swarm":
            _swarm_files(fb, container, checkout)
        fb.put_tar(container, SWARM_HOME, _credentials_tar(credentials))
        fb.put_tar(container, "/tmp", _instruction_tar(fb.instruction(row)))

        agents_started = time.monotonic()
        if mode == "swarm":
            end = _run_swarm(fb, container, caps, result, show)
        else:
            end = _run_baseline(fb, container, caps, result, show)
        if end is not None:
            result.capped = end.get("reason") if end.get("reason") in ("cost", "time") else None
            result.wall_seconds = int(end.get("elapsed_s") or 0)
        else:
            result.wall_seconds = int(time.monotonic() - agents_started)

        _keep_logs(fb, container, row, mode)
        # The image's git refuses a repository another user owns; the rest runs as root.
        _check(fb.exec(container, f"chown -R root:root {TESTBED}"), "chown to root")
        if mode == "swarm":
            _check(fb.exec(container, FAST_FORWARD_CMD), "fast-forwarding the base")
            # Best effort: the patch is still extracted and scored when these fail.
            try:
                _check(fb.exec(container, REMOVE_WORKTREES_CMD), "removing the worktrees")
            except BenchError as exc:
                result.error = result.error or str(exc)
            try:
                out = _check(fb.exec(container, f"cd {TESTBED} && clankerswarm stats --json"),
                             "stats")
            except BenchError as exc:
                result.error = result.error or str(exc)
            else:
                stats = _json_line(out.strip().splitlines()[-1] if out.strip() else "")
                if stats is not None:
                    _from_stats(result, stats)
        patch = fb.complete(container, row)
        if patch is None:
            result.error = "patch extraction failed"
        else:
            result.patch = patch
    except Exception as exc:  # one task's failure never ends the run
        result.error = str(exc) or type(exc).__name__
    finally:
        if container is not None:
            try:
                fb.remove(container)
            except Exception as exc:
                result.error = result.error or f"removing the container failed: {exc}"

    if result.error is not None and not result.patch:
        show({"event": "failed", "reason": result.error})
        return result
    _score(fb, result, mode, work_dir)
    show({
        "event": "scored", "resolved": result.resolved, "f2p_pass_rate": result.f2p_pass_rate,
        "p2p_pass": result.p2p_pass, "capped": result.capped,
    })
    return result


def _keep_logs(fb: FeatureBenchLike, container: Any, row: dict, mode: Mode) -> None:
    """The agents' own output into the task's log directory as `<id>.<mode>`; best effort, never
    the task's failure."""
    src = SWARM_LOG if mode == "swarm" else BASELINE_LOG
    try:
        fb.fetch(container, src, f"{row['instance_id']}.{mode}")
    except Exception:  # an audit aid only: the patch is still extracted and scored
        pass


def _run_swarm(
    fb: FeatureBenchLike, container: Any, caps: Caps, result: TaskResult,
    show: Callable[[dict], None],
) -> dict | None:
    """`clankerswarm run` as swarm; its orchestrator's progress lines shown; the `end` event."""
    end: dict | None = None

    def line(text: str) -> None:
        nonlocal end
        event = _json_line(text)
        if event is None or "event" not in event:
            return
        if event["event"] == "task_status" and event.get("status") == "done":
            return  # the `end` line right after it says so
        if event["event"] == "end":
            end = event
        show(event)

    code, _ = fb.exec(container, _run_cmd(caps), user="swarm", stream=line)
    if end is None:
        # Whatever reached the task branch is still extracted and scored.
        result.error = f"clankerswarm run exited {code} without an end event"
    return end


def _run_baseline(
    fb: FeatureBenchLike, container: Any, caps: Caps, result: TaskResult,
    show: Callable[[dict], None],
) -> dict | None:
    """One plain `claude -p` as swarm, capped by `timeout` and `--max-budget-usd`; tokens, cost
    and time from its stream's `result` line."""
    final: dict | None = None

    def line(text: str) -> None:
        nonlocal final
        data = _json_line(text)
        if data is not None and data.get("type") == "result":
            final = data

    code, _ = fb.exec(container, _baseline_cmd(caps), user="swarm", stream=line)
    if final is not None:
        usage = final.get("usage") or {}
        result.tokens = {key: int(usage.get(col) or 0) for key, col in RESULT_TOKENS.items()}
        result.cost_usd = float(final.get("total_cost_usd") or 0.0)
    if code == TIMEOUT_EXIT:
        reason = "time"
    elif final is not None and final.get("subtype") == BUDGET_SUBTYPE:
        reason = "cost"
    else:
        reason = "done"
    if final is None and reason != "time":
        # Whatever it left in /testbed is still extracted and scored.
        result.error = f"claude -p exited {code} without a result line"
        return None
    if final is not None and final.get("is_error") and reason != "cost":
        result.error = f"claude -p ended in error: {final.get('subtype') or 'unknown'}"
    end = {
        "event": "end", "reason": reason, "tokens": sum(result.tokens.values()),
        "cost_usd": result.cost_usd,
        "elapsed_s": int((final or {}).get("duration_ms") or caps.max_minutes * 60_000) // 1000,
    }
    show(end)
    return end


def _score(fb: FeatureBenchLike, result: TaskResult, mode: Mode, work_dir: Path | None) -> None:
    """The patch through FeatureBench's evaluator, in a fresh directory of its own."""
    try:
        base = (Path(tempfile.mkdtemp(prefix="clankerswarm-bench-")) if work_dir is None
                else work_dir)
        out_dir = base / result.id
        preds = out_dir / "output.jsonl"
        out_dir.mkdir(parents=True, exist_ok=False)
        preds.write_text(json.dumps({
            "instance_id": result.id, "model_patch": result.patch,
            "model_name_or_path": f"clankerswarm-{mode}", "n_attempt": 1,
        }) + "\n")
        report = fb.evaluate(preds, out_dir).get(result.id)
    except Exception as exc:
        result.error = result.error or f"evaluation failed: {exc}"
        return
    if report is None:
        result.error = result.error or "the evaluator reported nothing for the task"
        return
    status = report.get("tests_status") or {}
    p2p = status.get("PASS_TO_PASS") or {}
    result.resolved = bool(report.get("resolved"))
    result.f2p_pass_rate = float(report.get("pass_rate") or 0.0)
    result.p2p_pass = bool(report.get("patch_successfully_applied")) and not p2p.get("failure")


def run_tasks(
    fb: FeatureBenchLike,
    rows: list[dict],
    *,
    mode: Mode,
    caps: Caps,
    checkout: Path,
    credentials: Path,
    on_line: Callable[[str], None],
    work_dir: Path | None = None,
    jobs: int = 1,
) -> list[TaskResult]:
    """Every row through `run_task`, `jobs` at a time; the results in the rows' order."""
    lock = threading.Lock()

    def say(text: str) -> None:
        with lock:
            on_line(text)

    def one(index: int, row: dict) -> TaskResult:
        return run_task(
            fb, row, mode=mode, caps=caps, checkout=checkout, credentials=credentials,
            on_line=say, work_dir=work_dir, index=index, total=len(rows),
        )

    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futures = [pool.submit(one, i, row) for i, row in enumerate(rows, start=1)]
        return [future.result() for future in futures]


class FeatureBench:
    """`FeatureBenchLike` over FeatureBench itself (the `bench` extra) and Docker.

    The container comes from the layer image (`image`); FeatureBench's `ContainerManager`,
    `RuntimeHandler` and `TaskInstance` prepare `/testbed` and extract the patch; `fb eval`
    scores. Its logs go to `log_dir`.
    """

    def __init__(self, image: str, log_dir: Path) -> None:
        try:
            from featurebench.infer.container import ContainerManager
            from featurebench.infer.models import TaskInstance
            from featurebench.infer.runtime import RuntimeHandler
        except ImportError as exc:
            raise BenchError("bench needs featurebench: uv pip install 'clankerswarm[bench]' "
                             "(needs Python >= 3.12)") from exc
        self.image = image
        self.log_dir = log_dir
        log_dir.mkdir(parents=True, exist_ok=True)
        self._task = TaskInstance
        self.cm = ContainerManager()
        self.rt = RuntimeHandler(self.cm)

    def _instance(self, row: dict) -> Any:
        return self._task.from_dict({**row, "level": level(row["instance_id"])})

    def _log(self, row: dict) -> Path:
        return self.log_dir / f"{row['instance_id']}.log"

    def create_container(self, row: dict) -> Any:
        return self.cm.create_container(
            self.image, docker_runtime_config=self._instance(row).get_docker_runtime_config()
        )

    def initialize(self, container: Any, row: dict) -> bool:
        return bool(self.rt.initialize_runtime(container, self._instance(row), self._log(row)))

    def exec(
        self, container: Any, cmd: str, user: str = "root",
        stream: Callable[[str], None] | None = None,
    ) -> tuple[int, str]:
        api = self.cm.client.api
        exec_id = api.exec_create(container.id, ["bash", "-c", cmd], user=user)["Id"]
        output: list[str] = []
        pending = ""
        for chunk in api.exec_start(exec_id, stream=True):
            text = pending + chunk.decode("utf-8", errors="replace")
            *lines, pending = text.split("\n")
            for line in lines:
                output.append(line)
                if stream is not None:
                    stream(line)
        if pending:
            output.append(pending)
            if stream is not None:
                stream(pending)
        code = api.exec_inspect(exec_id).get("ExitCode")
        return (-1 if code is None else int(code)), "\n".join(output)

    def put_tar(self, container: Any, path: str, tar: bytes) -> None:
        if not container.put_archive(path, tar):
            raise BenchError(f"copying into {path} failed")

    def complete(self, container: Any, row: dict) -> str | None:
        return self.rt.complete_runtime(container, self._instance(row), self._log(row))

    def remove(self, container: Any) -> None:
        # `stop_container` kills and removes the container itself.
        self.cm.stop_container(container, force=True)

    def fetch(self, container: Any, src: str, name: str) -> None:
        if not self.cm.copy_from_container(container, src, self.log_dir / name):
            raise BenchError(f"copying {src} out failed")

    def instruction(self, row: dict) -> str:
        # FeatureBench's inference gives its agents the task's problem statement as it is
        # (`run_infer`, without the white-box and no-interface options).
        return self._instance(row).problem_statement

    def evaluate(self, preds: Path, out_dir: Path) -> dict[str, dict]:
        """`fb eval` on `preds` (its output lands beside it, in `out_dir`), each task's report."""
        if preds.parent != out_dir:
            raise BenchError("the evaluator writes beside its predictions: preds in out_dir")
        ids = [json.loads(line)["instance_id"] for line in preds.read_text().splitlines()]
        with open(out_dir / "eval.log", "w") as log:
            subprocess.run(
                [sys.executable, "-m", "featurebench.cli", "eval", "--predictions-path",
                 str(preds), "--split", SPLIT, "--data-version", REVISION],
                cwd=out_dir, stdout=log, stderr=subprocess.STDOUT, check=False,
            )
        reports: dict[str, dict] = {}
        for instance_id in ids:
            path = out_dir / "eval_outputs" / instance_id / "attempt-1" / "report.json"
            if path.is_file():
                data = json.loads(path.read_text())
                if instance_id in data:
                    reports[instance_id] = data[instance_id]
        return reports
