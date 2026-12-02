"""Where the workspace and the swarm's state live."""

from __future__ import annotations

import subprocess
from pathlib import Path

STATE_SUBDIR = Path(".cache") / "clankerswarm"


class WorkspaceError(Exception):
    """The directory is not inside a git checkout."""


def _git(cwd: Path, *args: str) -> str | None:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def workspace_root(cwd: Path) -> Path:
    """The primary checkout: the parent of the absolute git common dir."""
    common = _git(Path(cwd), "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common:
        raise WorkspaceError(f"not inside a git checkout: {cwd}")
    return Path(common).resolve().parent


def checkout_root(cwd: Path) -> Path | None:
    """The top level of the checkout `cwd` is in, or None outside git."""
    top = _git(Path(cwd), "rev-parse", "--show-toplevel")
    return Path(top).resolve() if top else None


def state_dir(root: Path) -> Path:
    """`<root>/.cache/clankerswarm/`, created when missing."""
    path = Path(root) / STATE_SUBDIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def ensure_checkout_cache(cwd: Path) -> None:
    """Create `.cache/clankerswarm/` in the checkout `cwd` is in (nothing outside git)."""
    top = checkout_root(cwd)
    if top is not None:
        state_dir(top)
