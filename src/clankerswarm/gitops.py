"""The git operations of tasks and work items."""

from __future__ import annotations

import subprocess
from pathlib import Path


class GitError(Exception):
    """A git command failed."""


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        raise GitError(f"git {' '.join(args)} failed: {detail}") from exc


def add_worktree(repo: Path, path: Path, branch: str, start: str) -> None:
    """`git worktree add -b <branch> <path> <start>`."""
    _git(repo, "worktree", "add", "-q", "-b", branch, str(path), start)


def add_existing_worktree(repo: Path, path: Path, branch: str) -> None:
    """`git worktree add <path> <branch>`: a worktree of a branch that exists."""
    _git(repo, "worktree", "add", "-q", str(path), branch)


def branch_exists(repo: Path, branch: str) -> bool:
    """Whether the local branch `branch` exists."""
    result = subprocess.run(
        ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def fetch(repo: Path, remote: str, ref: str) -> None:
    """`git fetch <remote> <ref>`."""
    _git(repo, "fetch", "-q", remote, ref)


def is_clean(path: Path) -> bool:
    """No uncommitted changes and no untracked files (ignored ones do not count)."""
    return _git(path, "status", "--porcelain").stdout.strip() == ""


def is_ancestor(repo: Path, a: str, b: str) -> bool:
    """Whether commit `a` is an ancestor of (or equal to) `b`."""
    result = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", a, b],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode in (0, 1):
        return result.returncode == 0
    raise GitError(f"git merge-base --is-ancestor {a} {b} failed: {result.stderr.strip()}")


def ff_merge(worktree: Path, branch: str) -> None:
    """`git -C <worktree> merge --ff-only <branch>`."""
    _git(worktree, "merge", "--ff-only", "-q", branch)


def remove_worktree(repo: Path, path: Path, branch: str) -> None:
    """Remove the worktree and delete its branch; a worktree whose directory is gone is pruned."""
    if Path(path).exists():
        _git(repo, "worktree", "remove", "--force", str(path))
    else:
        _git(repo, "worktree", "prune")
    _git(repo, "branch", "-D", branch)
