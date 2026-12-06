"""`clankerswarm design <brief>` (record §6.7): the slug, the branch from `origin/<base>`, its
worktree, the brief, the engine ensured, then the lead in a herdr tab or the foreground."""

import json
import os
import sys
from pathlib import Path

import pytest
from conftest import git
from fakes import FakeHerdr

from clankerswarm import cli, design, providers, skills

SHIM = """#!{python}
import json, os, sys
with open(os.environ["SHIM_LOG"], "a") as handle:
    marks = {{k: v for k, v in os.environ.items() if k.startswith("CLANKERSWARM_")}}
    title = os.environ.get("CLAUDE_CODE_DISABLE_TERMINAL_TITLE")
    handle.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(), "marks": marks,
                              "title_off": title}}) + "\\n")
if sys.argv[1:2] == ["-p"]:
    path = os.environ["SHIM_SLUGS"]
    lines = open(path).read().splitlines()
    print(lines[0] if lines else "")
    open(path, "w").write("".join(line + "\\n" for line in lines[1:]))
"""


@pytest.fixture
def primary(repo: Path, tmp_path: Path, monkeypatch) -> Path:
    """The primary checkout, its `origin` one commit ahead of its local `main`."""
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "-q", "--bare", str(repo), str(origin))
    git(repo, "remote", "add", "origin", str(origin))
    (repo / "AHEAD").write_text("only on origin/main\n")
    git(repo, "add", "AHEAD")
    git(repo, "commit", "-q", "-m", "ahead")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "reset", "-q", "--hard", "HEAD~1")
    for key in list(os.environ):
        if key.startswith(("CLANKERSWARM_CALL", "HERDR_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("TERM_PROGRAM", raising=False)
    monkeypatch.chdir(repo)
    return repo


@pytest.fixture
def shim(tmp_path: Path, monkeypatch):
    """A `claude` first on PATH: logs every argv; `-p` answers the next line of `SHIM_SLUGS`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    path = bin_dir / "claude"
    path.write_text(SHIM.format(python=sys.executable))
    path.chmod(0o755)
    log, slugs = tmp_path / "shim.jsonl", tmp_path / "slugs.txt"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("SHIM_LOG", str(log))
    monkeypatch.setenv("SHIM_SLUGS", str(slugs))

    class Shim:
        def answers(self, *lines: str) -> None:
            slugs.write_text("".join(line + "\n" for line in lines))

        def runs(self) -> list[dict]:
            if not log.exists():
                return []
            return [json.loads(line) for line in log.read_text().splitlines()]

    return Shim()


@pytest.fixture
def ensured(monkeypatch) -> list:
    roots: list = []
    monkeypatch.setattr(design.engine, "ensure_running", lambda root: roots.append(root) or 0)
    return roots


def lead_argv(slug: str) -> list[str]:
    return [
        "claude", "-n", slug, "--plugin-dir", str(skills.PLUGIN_DIR), "--permission-mode", "auto",
        "/clankerswarm:brainstorm .cache/omc/brief.md",
    ]


def test_free_text_asks_the_slug_cuts_the_branch_and_starts_the_lead(primary, shim, ensured):
    shim.answers("add-tags-to-notes")
    assert design.start(primary, "Add tags to the notes") == 0
    worktree = primary / ".cache" / "clankerswarm" / "design" / "add-tags-to-notes"
    assert git(worktree, "rev-parse", "--abbrev-ref", "HEAD") == "feature/add-tags-to-notes"
    assert git(worktree, "rev-parse", "HEAD") == git(primary, "rev-parse", "origin/main")
    assert (worktree / "AHEAD").is_file()  # from origin/main, not the local main
    assert (worktree / ".cache" / "omc" / "brief.md").read_text() == "Add tags to the notes\n"
    assert ensured == [primary]
    runs = shim.runs()
    # The slug is the provider's one-shot: the low tier's model, the caller's title kept.
    assert runs[0]["argv"][:3] == ["-p", "--model", "sonnet"]
    assert "Add tags to the notes" in runs[0]["argv"][-1]
    assert runs[0]["title_off"] == "1"
    assert runs[-1]["argv"] == lead_argv("add-tags-to-notes")[1:]
    assert Path(runs[-1]["cwd"]).resolve() == worktree.resolve()
    assert len(runs) == 2


def test_wrong_slug_asked_once_more(primary, shim, ensured):
    shim.answers("Tags!", "add-tags-to-notes")
    assert design.start(primary, "Add tags to the notes") == 0
    assert [r["argv"][0] for r in shim.runs()] == ["-p", "-p", "-n"]


def test_invalid_slug_twice_refused_before_anything_is_written(primary, shim, ensured, capsys):
    shim.answers("tags", "Add Tags To Notes")
    assert cli.main(["design", "Add", "tags", "to", "the", "notes"]) == cli.EXIT_REFUSED
    assert "refused" in capsys.readouterr().err
    assert not (primary / ".cache" / "clankerswarm" / "design").exists()
    assert "feature/" not in git(primary, "branch", "--list")
    assert ensured == []
    assert [r["argv"][0] for r in shim.runs()] == ["-p", "-p"]


def test_the_branch_prefix_and_base_come_from_omc_config(primary, shim, ensured):
    (primary / "omc").mkdir()
    (primary / "omc" / "config.yaml").write_text("base: main\nbranch_prefix: work/\n")
    (primary / "clankerswarm.yaml").write_text("base: no-such-branch\n")
    shim.answers("add-tags-to-notes")
    assert design.start(primary, "Add tags to the notes") == 0
    worktree = primary / ".cache" / "clankerswarm" / "design" / "add-tags-to-notes"
    assert git(worktree, "rev-parse", "--abbrev-ref", "HEAD") == "work/add-tags-to-notes"
    assert git(worktree, "rev-parse", "HEAD") == git(primary, "rev-parse", "origin/main")


def test_brief_file_gives_its_name_and_text(primary, shim, ensured):
    brief = primary / "tasks" / "rename-the-field.md"
    brief.parent.mkdir()
    brief.write_text("# Rename the field\n")
    assert design.start(primary, "tasks/rename-the-field.md") == 0
    worktree = primary / ".cache" / "clankerswarm" / "design" / "rename-the-field"
    assert (worktree / ".cache" / "omc" / "brief.md").read_text() == "# Rename the field\n"
    assert [r["argv"] for r in shim.runs()] == [lead_argv("rename-the-field")[1:]]


def test_existing_branch_entered_again(primary, shim, ensured):
    shim.answers("add-tags-to-notes", "add-tags-to-notes")
    assert design.start(primary, "Add tags to the notes") == 0
    assert design.start(primary, "Add tags to the notes, again") == 0
    worktree = primary / ".cache" / "clankerswarm" / "design" / "add-tags-to-notes"
    assert (worktree / ".cache" / "omc" / "brief.md").read_text() == (
        "Add tags to the notes, again\n"
    )


def test_inside_herdr_the_lead_gets_a_tab_beside_the_callers(primary, shim, ensured, monkeypatch):
    herdr = FakeHerdr()
    workspace, tab, _ = herdr.create_workspace(primary, "mine", {})
    monkeypatch.setenv("TERM_PROGRAM", "herdr")
    monkeypatch.setenv("HERDR_TAB_ID", tab)
    monkeypatch.setattr(design.hosts, "choose_host", lambda env, choice, root=None: herdr)
    monkeypatch.setattr(providers.get_provider("claude"), "herdr_kind", "claude-kind")
    shim.answers("add-tags-to-notes")
    assert design.start(primary, "Add tags to the notes") == 0
    worktree = primary / ".cache" / "clankerswarm" / "design" / "add-tags-to-notes"
    created = [c for c in herdr.calls if c[0] == "create_tab"]
    assert created == [("create_tab", workspace, str(worktree), "add-tags-to-notes", {})]
    started = [c for c in herdr.calls if c[0] == "agent_start"]
    assert len(started) == 1
    assert started[0][2] == "claude-kind" and started[0][4] == lead_argv("add-tags-to-notes")[1:]
    assert [r["argv"][0] for r in shim.runs()] == ["-p"]  # the lead runs in the tab, not here
    assert ensured == [primary]


def test_the_lead_inherits_no_roster_markers(primary, shim, ensured, monkeypatch):
    """The lead is no roster agent: none of the base's agent markers reach it."""
    for key, value in (("CLANKERSWARM_AGENT", "1"), ("CLANKERSWARM_ROLE", "coder"),
                       ("CLANKERSWARM_AGENT_ID", "coder-1")):
        monkeypatch.setenv(key, value)
    shim.answers("add-tags-to-notes")
    assert design.start(primary, "Add tags to the notes") == 0
    marks = shim.runs()[-1]["marks"]
    assert not {"CLANKERSWARM_AGENT", "CLANKERSWARM_ROLE", "CLANKERSWARM_AGENT_ID"} & set(marks)


def test_a_worker_never_starts_a_design(primary, shim, ensured, monkeypatch, capsys):
    monkeypatch.setenv("CLANKERSWARM_CALL", "3")
    assert cli.main(["design", "Add tags"]) == cli.EXIT_REFUSED
    assert shim.runs() == []
