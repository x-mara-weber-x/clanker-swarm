import pytest

from clankerswarm import config

RECORD_YAML = """\
base: main                 # the branch task worktrees are cut from
title_model: sonnet        # five-word titles
roles:
  architect:   { count: 1 }
  coder:       { count: 3 }
  code-reviewer: { count: 1, permission_mode: default }
"""


def write(root, text):
    (root / "clankerswarm.yaml").write_text(text)


def test_load_config_roles(tmp_path):
    write(tmp_path, RECORD_YAML)
    cfg = config.load_config(tmp_path)
    assert cfg.base == "main"
    assert cfg.title_model == "sonnet"
    assert set(cfg.roles) == {"architect", "coder", "code-reviewer"}
    assert cfg.roles["coder"].count == 3
    assert cfg.roles["coder"].provider == "claude"
    assert cfg.roles["coder"].model is None
    assert cfg.roles["code-reviewer"].permission_mode == "default"


def test_load_config_defaults_when_absent(tmp_path):
    cfg = config.load_config(tmp_path)
    assert cfg.base == "main"
    assert cfg.title_model == "sonnet"
    assert cfg.roles == {}


def test_branching_defaults(tmp_path):
    assert config.branching(tmp_path) == config.Branching(base="main", prefix="feature/")


def test_branching_base_from_clankerswarm_yaml_without_omc_config(tmp_path):
    write(tmp_path, "base: trunk\n")
    assert config.branching(tmp_path) == config.Branching(base="trunk", prefix="feature/")


def test_branching_from_omc_config_first(tmp_path):
    write(tmp_path, "base: trunk\n")
    (tmp_path / "omc").mkdir()
    (tmp_path / "omc" / "config.yaml").write_text("base: develop\nbranch_prefix: work/\n")
    assert config.branching(tmp_path) == config.Branching(base="develop", prefix="work/")


def test_branching_omc_config_without_the_keys_falls_back(tmp_path):
    write(tmp_path, "base: trunk\n")
    (tmp_path / "omc").mkdir()
    (tmp_path / "omc" / "config.yaml").write_text("models: {low: sonnet}\n")
    assert config.branching(tmp_path) == config.Branching(base="trunk", prefix="feature/")


def test_config_rejects_orchestrator_role(tmp_path):
    write(tmp_path, "roles:\n  orchestrator: { count: 1 }\n")
    with pytest.raises(config.ConfigError, match="orchestrator"):
        config.load_config(tmp_path)


def test_config_rejects_negative_count(tmp_path):
    write(tmp_path, "roles:\n  coder: { count: -1 }\n")
    with pytest.raises(config.ConfigError):
        config.load_config(tmp_path)


def test_config_rejects_codex(tmp_path):
    write(tmp_path, "roles:\n  coder: { count: 1, provider: codex }\n")
    with pytest.raises(config.ConfigError, match="not supported yet"):
        config.load_config(tmp_path)


def test_config_hash(tmp_path):
    assert config.config_hash(tmp_path) == ""
    write(tmp_path, RECORD_YAML)
    first = config.config_hash(tmp_path)
    assert len(first) == 64
    write(tmp_path, RECORD_YAML + "# changed\n")
    assert config.config_hash(tmp_path) != first


def test_bump_count_keeps_comments(tmp_path):
    write(tmp_path, "# keep me\n" + RECORD_YAML)
    assert config.bump_count(tmp_path, "coder") == 4
    text = (tmp_path / "clankerswarm.yaml").read_text()
    assert "# keep me" in text
    assert "# five-word titles" in text
    assert config.load_config(tmp_path).roles["coder"].count == 4
    assert config.bump_count(tmp_path, "tester") == 1
    text = (tmp_path / "clankerswarm.yaml").read_text()
    assert "  tester: { count: 1 }" in text
    cfg = config.load_config(tmp_path)
    assert cfg.roles["tester"].count == 1
    assert cfg.roles["coder"].count == 4
    assert cfg.roles["architect"].count == 1


def test_bump_count_block_style(tmp_path):
    write(tmp_path, "roles:\n  coder:\n    model: opus\n    count: 2  # two\nbase: main\n")
    assert config.bump_count(tmp_path, "coder") == 3
    assert "count: 3  # two" in (tmp_path / "clankerswarm.yaml").read_text()
    assert config.bump_count(tmp_path, "architect") == 1
    cfg = config.load_config(tmp_path)
    assert cfg.roles["architect"].count == 1
    assert cfg.roles["coder"].count == 3
    assert cfg.base == "main"


def test_bump_count_refuses_flow_style_roles(tmp_path):
    original = "roles: { coder: { count: 2 } }\nbase: main\n"
    write(tmp_path, original)
    with pytest.raises(config.ConfigError, match="roles"):
        config.bump_count(tmp_path, "coder")
    assert (tmp_path / "clankerswarm.yaml").read_text() == original
