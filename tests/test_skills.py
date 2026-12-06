"""Where a called skill resolves, and the tier's model."""

from pathlib import Path

import pytest

from clankerswarm import cli, config, db, skills
from clankerswarm.calls import CallError


def write_skill(path: Path, name: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {name}\ndescription: test\n---\n")
    return path


def test_worktree_agent_wins_over_plugin_skill(tmp_path):
    worktree, plugin = tmp_path / "wt", tmp_path / "plugin"
    own = write_skill(worktree / "clankerswarm" / "agents" / "primer" / "SKILL.md", "primer")
    write_skill(plugin / "skills" / "primer" / "SKILL.md", "primer")
    shipped = write_skill(plugin / "skills" / "invoke" / "SKILL.md", "invoke")
    assert skills.resolve(worktree, "primer", plugin=plugin) == own
    assert skills.resolve(worktree, "invoke", plugin=plugin) == shipped


def test_unknown_or_unsafe_name_refused(tmp_path):
    worktree, plugin = tmp_path / "wt", tmp_path / "plugin"
    write_skill(tmp_path / "SKILL.md", "outside")
    for name in ("nowhere", "../..", "a/b", "", ".hidden"):
        with pytest.raises(CallError):
            skills.resolve(worktree, name, plugin=plugin)


def test_default_plugin_dir_is_the_repos_plugin():
    assert skills.PLUGIN_DIR == Path(__file__).resolve().parents[1] / "plugin"


def test_unknown_skill_refused_by_call_and_no_row_written(repo, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    monkeypatch.delenv("CLANKERSWARM_CALL", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "lead-a")
    code = cli.main(["call", "nowhere", "--json"])
    _, err = capsys.readouterr()
    assert code == 4
    assert "nowhere" in err
    conn = db.connect(repo)
    try:
        assert conn.execute("SELECT count(*) FROM calls").fetchone()[0] == 0
    finally:
        conn.close()


def omc_config(root: Path, text: str) -> None:
    (root / "omc").mkdir(exist_ok=True)
    (root / "omc" / "config.yaml").write_text(text)


def test_model_for_defaults_without_a_project_config(tmp_path):
    assert config.model_for(tmp_path, "low") == "sonnet"
    assert config.model_for(tmp_path, "medium") == "opus"
    assert config.model_for(tmp_path, "max") == "opus"


def test_model_for_reads_the_projects_tiers(tmp_path):
    omc_config(tmp_path, "models:\n  max: fable\n  medium: opus\n  low: sonnet\n")
    assert config.model_for(tmp_path, "max") == "fable"
    omc_config(tmp_path, "models:\n  low: claude-sonnet-4-6\n")
    assert config.model_for(tmp_path, "low") == "claude-sonnet-4-6"
    assert config.model_for(tmp_path, "medium") == "opus"


def test_model_for_refuses_haiku_and_unknown_tiers(tmp_path):
    omc_config(tmp_path, "models:\n  low: claude-Haiku-4-5\n")
    with pytest.raises(config.ModelRefused):
        config.model_for(tmp_path, "low")
    with pytest.raises(config.ModelRefused):
        config.model_for(tmp_path, "haiku")
    with pytest.raises(config.ModelRefused):
        config.model_for(tmp_path, "cheap")


def test_budget_usd_default_and_override(tmp_path):
    assert config.load_config(tmp_path).budget_usd == 20.0
    (tmp_path / "clankerswarm.yaml").write_text("budget_usd: 7.5\n")
    assert config.load_config(tmp_path).budget_usd == 7.5
    (tmp_path / "clankerswarm.yaml").write_text("budget_usd: -1\n")
    with pytest.raises(config.ConfigError):
        config.load_config(tmp_path)
