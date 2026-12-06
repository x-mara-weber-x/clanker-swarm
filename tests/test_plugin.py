"""The Claude Code plugin (`plugin/`), the specialist contract and the testbed (record §6.7,
§10.5)."""

import json
import tomllib
from pathlib import Path

import pytest
import yaml

from clankerswarm import skills

REPO = Path(__file__).resolve().parents[1]
PLUGIN = REPO / "plugin"
TESTBED = REPO / "tests" / "e2e" / "testbed"
OUTCOME_KEYS = (
    '"findings"', '"claim"', '"cite"', '"why"', '"doubts"', '"scope_questions"', '"logs"'
)


def frontmatter(path: Path) -> dict:
    text = path.read_text()
    assert text.startswith("---\n"), f"{path}: no frontmatter"
    head = text.split("---\n", 2)[1]
    data = yaml.safe_load(head)
    assert isinstance(data, dict), f"{path}: frontmatter is no mapping"
    return data


def skill_files() -> list[Path]:
    return sorted(
        [*PLUGIN.glob("skills/*/SKILL.md"), *PLUGIN.glob("specialists/*/SKILL.md")]
    )


def test_manifest_loads():
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())
    assert manifest["name"] == "clankerswarm"
    assert manifest["description"]


def test_the_plugin_ships_its_skills():
    names = {p.parent.name for p in PLUGIN.glob("skills/*/SKILL.md")}
    assert {"invoke", "brainstorm", "primer"} <= names
    assert (PLUGIN / "specialists" / "rules-and-doubts" / "SKILL.md").is_file()


@pytest.mark.parametrize("path", skill_files(), ids=lambda p: p.parent.name)
def test_every_skill_has_a_name_and_description(path):
    data = frontmatter(path)
    assert data.get("name") == path.parent.name
    assert isinstance(data.get("description"), str) and data["description"].strip()


def test_brainstorm_fans_the_primer_out():
    text = (PLUGIN / "skills" / "brainstorm" / "SKILL.md").read_text()
    assert "clankerswarm call" in text
    assert "clankerswarm await" in text
    assert "clankerswarm answer" in text
    assert 'phase = "primer"' in text
    assert "clankerswarm call primer" in text


def test_invoke_names_every_verb_and_forbids_asking_the_user():
    text = (PLUGIN / "skills" / "invoke" / "SKILL.md").read_text()
    for verb in ("call", "await", "return", "ask", "effect"):
        assert f"clankerswarm {verb}" in text
    assert "AskUserQuestion" in text


def test_primer_returns_its_report_through_return():
    text = (PLUGIN / "skills" / "primer" / "SKILL.md").read_text()
    assert "clankerswarm return" in text


def specialists() -> list[Path]:
    return [
        PLUGIN / "specialists" / "rules-and-doubts",
        TESTBED / "clankerswarm" / "agents" / "rules-and-doubts",
        TESTBED / "clankerswarm" / "agents" / "tests",
    ]


@pytest.mark.parametrize("folder", specialists(), ids=lambda p: f"{p.parents[1].name}/{p.name}")
def test_specialist_contract(folder):
    data = frontmatter(folder / "SKILL.md")
    assert data["name"] == folder.name and data["description"]
    text = (folder / "SKILL.md").read_text()
    for key in OUTCOME_KEYS:
        assert key in text, f"{folder}: the outcome names no {key}"
    assert "clankerswarm return" in text
    agent = tomllib.loads((folder / "agent.toml").read_text())
    assert agent["tier"] in ("low", "medium", "max")
    assert agent["effort"]
    assert agent["phase"] == "primer"


def test_testbed_specialists_resolve_from_its_worktree():
    for name in ("rules-and-doubts", "tests"):
        own = TESTBED / "clankerswarm" / "agents" / name / "SKILL.md"
        assert skills.resolve(TESTBED, name) == own
    assert skills.resolve(TESTBED, "primer") == PLUGIN / "skills" / "primer" / "SKILL.md"


def test_testbed_holds_its_project():
    for path in (
        "tasks/add-tags.md",
        "tasks/rename-field.md",
        "omc/config.yaml",
        "docs/decision-log.md",
    ):
        assert (TESTBED / path).is_file(), path
    config = yaml.safe_load((TESTBED / "omc" / "config.yaml").read_text())
    themes = [p for glob in config["paths"]["themes"] for p in TESTBED.glob(glob)]
    assert len(themes) == 3
    for theme in themes:
        assert "R-" in theme.read_text(), f"{theme}: no rule ids"
    stories = list(TESTBED.glob("docs/stories/*.md"))
    assert len(stories) == 2
    for fault in ("deep-call", "doubt", "budget"):
        folder = TESTBED / "faults" / fault
        assert folder.is_dir() and any(folder.rglob("*")), fault
