"""Where a called skill's text lives: the worktree's own agents first, then the plugin's skills."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from clankerswarm.calls import CallError

# This repository's Claude Code plugin (`plugin/skills/<name>/SKILL.md`).
PLUGIN_DIR = Path(__file__).resolve().parents[2] / "plugin"
AGENTS_DIR = Path("clankerswarm") / "agents"
DEFAULT_TIER = "medium"
# Claude Code's `--effort` levels.
EFFORTS = ("low", "medium", "high", "xhigh", "max")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def resolve(worktree: Path, name: str, *, plugin: Path | None = None) -> Path:
    """`<worktree>/clankerswarm/agents/<name>/SKILL.md`, else `<plugin>/skills/<name>/SKILL.md`.

    A name that is not a plain name, or found in neither place, is refused (`CallError`).
    """
    if not _NAME.fullmatch(name or ""):
        raise CallError(f"skill {name!r} refused: not a skill name")
    candidates = (
        Path(worktree) / AGENTS_DIR / name / "SKILL.md",
        Path(plugin or PLUGIN_DIR) / "skills" / name / "SKILL.md",
    )
    for path in candidates:
        if path.is_file():
            return path
    raise CallError(
        f"skill {name} refused: neither {AGENTS_DIR / name / 'SKILL.md'} in {worktree} "
        f"nor the plugin's skills/{name}/SKILL.md"
    )


def _agent_toml(skill_file: Path) -> dict:
    """The `agent.toml` beside a skill's `SKILL.md`, parsed (`{}` when there is none)."""
    path = skill_file.parent / "agent.toml"
    if not path.is_file():
        return {}
    try:
        return tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise CallError(f"{path}: {exc}") from exc


def tier_of(skill_file: Path) -> str:
    """The `tier` of the `agent.toml` beside a skill's `SKILL.md`, else `DEFAULT_TIER`."""
    return str(_agent_toml(skill_file).get("tier") or DEFAULT_TIER)


def effort_of(skill_file: Path) -> str | None:
    """The `effort` of the `agent.toml` beside a skill's `SKILL.md` (one of `EFFORTS`), else
    None (the worker runs at Claude Code's default). Any other value is refused (`CallError`)."""
    effort = _agent_toml(skill_file).get("effort")
    if effort is None:
        return None
    if effort not in EFFORTS:
        raise CallError(
            f"{skill_file.parent / 'agent.toml'}: effort {effort!r} refused: "
            f"one of {', '.join(EFFORTS)}"
        )
    return effort
