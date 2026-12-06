import subprocess
from pathlib import Path

import pytest

# The testbed is a project of its own (record §10.5): its tests run in its copies, not here. The
# e2e scenarios run in containers through `tests/e2e/run.py` (`just e2e`), never collected here.
collect_ignore_glob = ["e2e/testbed/*", "e2e/scenarios/*"]


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A git repository with one commit on `main`."""
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.email", "test@example.invalid")
    git(path, "config", "user.name", "test")
    git(path, "config", "commit.gpgsign", "false")
    (path / ".gitignore").write_text(".cache/\n")
    (path / "README").write_text("test\n")
    git(path, "add", ".gitignore", "README")
    git(path, "commit", "-q", "-m", "init")
    return path


@pytest.fixture(autouse=True)
def no_engine(monkeypatch):
    """No test starts a real engine: `call` spawns nothing (a test of `ensure_running` patches
    `engine._spawn` itself), and the subprocesses inherit `CLANKERSWARM_ENGINE=off`."""
    from clankerswarm import engine

    spawned: list = []
    monkeypatch.setattr(engine, "_spawn", lambda root: spawned.append(root) or 0)
    monkeypatch.setenv("CLANKERSWARM_ENGINE", "off")
    return spawned
