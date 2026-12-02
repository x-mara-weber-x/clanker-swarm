from pathlib import Path

import pytest
from conftest import git

from clankerswarm import gitops


def commit(path: Path, name: str) -> None:
    (path / name).write_text(name + "\n")
    git(path, "add", name)
    git(path, "commit", "-q", "-m", name)


def test_add_worktree_and_remove(repo: Path):
    wt = repo / ".cache" / "wt"
    gitops.add_worktree(repo, wt, "swarm/x-1", "main")
    assert git(wt, "rev-parse", "--abbrev-ref", "HEAD") == "swarm/x-1"
    assert gitops.is_clean(wt)
    gitops.remove_worktree(repo, wt, "swarm/x-1")
    assert not wt.exists()
    assert git(repo, "branch", "--list", "swarm/x-1") == ""


def test_is_clean_sees_changes(repo: Path):
    assert gitops.is_clean(repo)
    (repo / "new").write_text("x\n")
    assert not gitops.is_clean(repo)


def test_is_ancestor_and_ff_merge(repo: Path):
    wt = repo / ".cache" / "wt"
    gitops.add_worktree(repo, wt, "feat", "main")
    commit(wt, "a")
    assert gitops.is_ancestor(repo, "main", "feat")
    assert not gitops.is_ancestor(repo, "feat", "main")
    gitops.ff_merge(repo, "feat")
    assert git(repo, "rev-parse", "main") == git(repo, "rev-parse", "feat")


def test_git_failure_raises(repo: Path):
    with pytest.raises(gitops.GitError):
        gitops.ff_merge(repo, "no-such-branch")
