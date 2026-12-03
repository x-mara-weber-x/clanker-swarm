"""End-to-end: real Claude (Sonnet), one coder, a task and an item, shutdown and resume; under
herdr (skipped outside a herdr pane) and under the process host (skipped without `claude` on
PATH). Run by `verify` only (marker `e2e`)."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
from contextlib import closing
from pathlib import Path

import pytest

from clankerswarm import liveness
from clankerswarm.herdr import Herdr

pytestmark = pytest.mark.e2e

PROJECT = Path(__file__).resolve().parent.parent
RUN_TIMEOUT = 600

ORCHESTRATOR_SCRIPT = textwrap.dedent(
    """
    import json, subprocess, sys, time

    CLANKERSWARM_ARGV = {clankerswarm_argv!r}
    RESULT = {result!r}

    def clankerswarm(*args):
        out = subprocess.run([*CLANKERSWARM_ARGV, *args, "--json"], capture_output=True, text=True)
        if out.returncode != 0:
            raise SystemExit(f"clankerswarm {{args}}: exit {{out.returncode}}: {{out.stderr}}")
        return json.loads(out.stdout)

    def finish(**result):
        with open(RESULT, "w") as handle:
            json.dump(result, handle)
        sys.exit(0)

    try:
        task = clankerswarm("task", "add", "Say hi in a file", "--slug", "hello")["task"]
        item = clankerswarm(
            "item", "add", "--task", str(task["id"]), "--role", "coder",
            "create hello.txt containing hi and commit it",
        )["item"]
        deadline = time.monotonic() + 300
        status = None
        while time.monotonic() < deadline:
            items = clankerswarm("item", "list", "--task", str(task["id"]))["items"]
            status = next(i["status"] for i in items if i["id"] == item)
            if status == "done":
                break
            time.sleep(2)
        if status != "done":
            finish(ok=False, error=f"item {{item}} still {{status}} after 300 s")
        shown = subprocess.run(
            ["git", "show", task["branch"] + ":hello.txt"], capture_output=True, text=True
        )
        if shown.returncode != 0 or shown.stdout.strip() != "hi":
            finish(ok=False, error=f"hello.txt on {{task['branch']}}: {{shown.stdout!r}} "
                   f"{{shown.stderr!r}}")
        finish(ok=True, branch=task["branch"])
    except BaseException as exc:
        if isinstance(exc, SystemExit) and exc.code == 0:
            raise
        finish(ok=False, error=repr(exc))
    """
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _clankerswarm_argv() -> list[str]:
    found = shutil.which("clankerswarm")
    return [found] if found else [sys.executable, "-m", "clankerswarm.cli"]


def _make_repo(root: Path, clankerswarm_argv: list[str]) -> None:
    """A git repo on `main` with one `coder` (Sonnet), its role file and its permissions."""
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "e2e@example.invalid")
    _git(root, "config", "user.name", "e2e")
    _git(root, "config", "commit.gpgsign", "false")
    (root / ".gitignore").write_text(".cache/\n")
    (root / "clankerswarm.yaml").write_text(
        "base: main\ntitle_model: sonnet\nroles:\n  coder: { count: 1, model: sonnet }\n"
    )
    roles = root / "clankerswarm" / "roles"
    roles.mkdir(parents=True)
    command = shlex.join(clankerswarm_argv)
    (roles / "coder.md").write_text(
        textwrap.dedent(
            f"""\
            You are a coder in a clankerswarm swarm. There is no user: never ask questions.
            Run clankerswarm as `{command}`.
            A work item arrives when you end your turn. Do it only in the sub-worktree it names:
            make the change, commit it there, run `git merge` of the task branch it names, then
            `{command} item done <id> "<summary>"`. Then end your turn.
            """
        )
    )
    claude = root / ".claude"
    claude.mkdir()
    (claude / "settings.json").write_text(
        json.dumps({"permissions": {"allow": ["Bash", "Edit", "Write", "Read"]}}, indent=2)
    )
    _git(root, "add", ".gitignore", "clankerswarm.yaml", "clankerswarm", ".claude")
    _git(root, "commit", "-q", "-m", "init")


def _run(
    root: Path, orchestrator: str, *run_args: str, outside_herdr: bool = False
) -> subprocess.CompletedProcess:
    """`clankerswarm run` in `root`, its orchestrator replaced; never renames this test's tab.
    `outside_herdr`: without herdr's variables, as from a plain terminal."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("CLANKERSWARM_")
        and k != "HERDR_TAB_ID"
        and not (outside_herdr and (k.startswith("HERDR_") or k == "TERM_PROGRAM"))
    }
    env["CLANKERSWARM_ORCHESTRATOR_CMD"] = orchestrator
    return subprocess.run(
        [*_clankerswarm_argv(), "run", *run_args],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=RUN_TIMEOUT,
    )


# Claude's startup dialogs in a folder it has not seen: the temp repo is a git repo of its own,
# so it does not inherit this checkout's trust, and this checkout's CLAUDE.md is an ancestor
# import. The owner answers them in the agent's tab (design §11); here the test does: trust the
# folder (the second option), decline the external imports (the first).
STARTUP_DIALOGS = (
    ("Yes, I trust this folder", ("down", "enter")),
    ("Allow external CLAUDE.md file imports?", ("enter",)),
)


def _herdr_json(*args: str) -> dict:
    out = subprocess.run(["herdr", *args], capture_output=True, text=True, timeout=30)
    return json.loads(out.stdout or "{}").get("result") or {}


def _answer_startup_dialogs(root: Path, stop: threading.Event) -> None:
    """Until `stop`: answer the startup dialogs of every agent pane whose cwd is in `root`."""
    while not stop.wait(1.0):
        try:
            agents = _herdr_json("agent", "list").get("agents") or []
            for agent in agents:
                if not str(agent.get("cwd") or "").startswith(str(root)):
                    continue
                pane = agent["pane_id"]
                screen = subprocess.run(
                    ["herdr", "pane", "read", pane, "--source", "visible"],
                    capture_output=True, text=True, timeout=30,
                ).stdout
                for marker, keys in STARTUP_DIALOGS:
                    if marker in screen:
                        subprocess.run(
                            ["herdr", "pane", "send-keys", pane, *keys],
                            capture_output=True, timeout=30,
                        )
                        stop.wait(2.0)
                        break
        except (OSError, ValueError, subprocess.SubprocessError):
            continue


def _state(root: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(root / ".cache" / "clankerswarm" / "swarm.sqlite")
    conn.row_factory = sqlite3.Row
    return conn


def test_e2e_swarm_roundtrip() -> None:
    if os.environ.get("TERM_PROGRAM") != "herdr":
        pytest.skip("needs a herdr pane")
    herdr = Herdr()
    before = set(herdr.workspaces())
    # Under the project's own .cache: nothing lands in a shared /tmp.
    scratch = PROJECT / ".cache" / "e2e"
    scratch.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="swarm-", dir=scratch)).resolve()
    stop = threading.Event()
    owner = threading.Thread(target=_answer_startup_dialogs, args=(root, stop), daemon=True)
    owner.start()
    try:
        clankerswarm_argv = _clankerswarm_argv()
        _make_repo(root, clankerswarm_argv)
        result = root / ".cache" / "e2e-result.json"
        script = scratch / f"{root.name}-orchestrator.py"
        script.write_text(
            ORCHESTRATOR_SCRIPT.format(clankerswarm_argv=clankerswarm_argv, result=str(result))
        )

        first = _run(root, shlex.join([sys.executable, str(script)]))
        assert first.returncode == 0, first.stderr
        outcome = json.loads(result.read_text())
        assert outcome["ok"], outcome.get("error")

        assert liveness.is_live(root) is False
        with closing(_state(root)) as conn:
            agent = conn.execute("SELECT * FROM members WHERE id = 'coder-1'").fetchone()
            workspace = conn.execute(
                "SELECT herdr_workspace FROM roles WHERE name = 'coder'"
            ).fetchone()["herdr_workspace"]
        assert agent is not None and agent["herdr_tab"]
        assert agent["herdr_tab"] in {t["tab_id"] for t in herdr.tabs()}
        workspaces = set(herdr.workspaces())
        assert workspace in workspaces

        second = _run(root, shlex.join([sys.executable, "-c", "pass"]))
        assert second.returncode == 0, second.stderr
        assert set(herdr.workspaces()) == workspaces
        with closing(_state(root)) as conn:
            again = conn.execute(
                "SELECT herdr_workspace FROM roles WHERE name = 'coder'"
            ).fetchone()["herdr_workspace"]
        assert again == workspace
        assert liveness.is_live(root) is False
    finally:
        stop.set()
        owner.join(timeout=60)
        try:
            for created in set(herdr.workspaces()) - before:
                herdr.close_workspace(created)
        finally:
            shutil.rmtree(root, ignore_errors=True)
            for leftover in scratch.glob(f"{root.name}-*"):
                leftover.unlink(missing_ok=True)


def test_e2e_swarm_roundtrip_process_host() -> None:
    """The same round trip with `--host process` outside herdr: `claude -p` subprocesses, stopped
    when `run` exits, resumed (`--resume`) by the next `run`."""
    if shutil.which("claude") is None:
        pytest.skip("needs `claude` on PATH")
    scratch = PROJECT / ".cache" / "e2e"
    scratch.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="swarm-proc-", dir=scratch)).resolve()
    try:
        clankerswarm_argv = _clankerswarm_argv()
        _make_repo(root, clankerswarm_argv)
        result = root / ".cache" / "e2e-result.json"
        script = scratch / f"{root.name}-orchestrator.py"
        script.write_text(
            ORCHESTRATOR_SCRIPT.format(clankerswarm_argv=clankerswarm_argv, result=str(result))
        )

        orchestrator = shlex.join([sys.executable, str(script)])
        first = _run(root, orchestrator, "--host", "process", outside_herdr=True)
        assert first.returncode == 0, first.stderr
        outcome = json.loads(result.read_text())
        assert outcome["ok"], outcome.get("error")

        assert liveness.is_live(root) is False
        with closing(_state(root)) as conn:
            agent = conn.execute("SELECT * FROM members WHERE id = 'coder-1'").fetchone()
        assert agent is not None
        assert agent["herdr_tab"] == agent["herdr_pane"] == "proc:coder-1"
        log = root / ".cache" / "clankerswarm" / "log"
        assert (log / "coder-1.jsonl").read_text().strip()
        host_log = (log / "host.log").read_text()
        assert "start coder-1" in host_log

        second = _run(
            root, shlex.join([sys.executable, "-c", "import time; time.sleep(5)"]),
            "--host", "process", outside_herdr=True,
        )
        assert second.returncode == 0, second.stderr
        starts = [
            line for line in (log / "host.log").read_text().splitlines() if "start coder-1" in line
        ]
        assert len(starts) >= 2
        with closing(_state(root)) as conn:
            again = conn.execute("SELECT * FROM members WHERE id = 'coder-1'").fetchone()
        assert again["session_id"] == agent["session_id"]
        assert liveness.is_live(root) is False
    finally:
        shutil.rmtree(root, ignore_errors=True)
        for leftover in scratch.glob(f"{root.name}-*"):
            leftover.unlink(missing_ok=True)
