from conftest import git

from clankerswarm import paths


def test_workspace_root_from_worktree(repo, tmp_path):
    wt = tmp_path / "other-checkout"
    git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    assert paths.workspace_root(wt) == repo.resolve()
    assert paths.workspace_root(repo) == repo.resolve()
    assert paths.workspace_root(repo / ".") == repo.resolve()
    assert paths.checkout_root(wt) == wt.resolve()


def test_checkout_root_outside_git(tmp_path):
    assert paths.checkout_root(tmp_path) is None


def test_state_dir_created(repo):
    state = paths.state_dir(repo)
    assert state == repo / ".cache" / "clankerswarm"
    assert state.is_dir()


def test_ensure_checkout_cache(repo, tmp_path):
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    sub = wt / "sub"
    sub.mkdir()
    paths.ensure_checkout_cache(sub)
    assert (wt / ".cache" / "clankerswarm").is_dir()
