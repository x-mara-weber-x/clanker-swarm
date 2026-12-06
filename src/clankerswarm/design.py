"""`clankerswarm design <brief>` (record §6.7): what `just design` does, then the lead.

The slug: a brief file (an existing `*.md`) gives its name, kebab-case; free text gives one
one-shot answer of the provider on the low tier's model (kebab-case, three to six words), asked
once more, then refused, as omc v2's `omc/tools/design.py`. The base and the branch prefix come
from `omc/config.yaml` when it names them (`config.branching`). Then `git fetch origin <base>`,
branch `<prefix><slug>` cut from
`origin/<base>` in its worktree `.cache/clankerswarm/design/<slug>` of the primary checkout (an
existing branch or worktree is entered again), the brief written to its `.cache/omc/brief.md`, the
project's engine ensured, and the lead started: inside herdr in a new tab beside the caller's
(its workspace, else a new one), outside it in the foreground. The lead is the owner's session,
never a worker: the engine does not launch, restart or resume it.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

from clankerswarm import config, engine, gitops, hosts, paths, skills
from clankerswarm.providers import get_provider

PROVIDER = "claude"
SLUG_TIER = "low"
SLUG_TIMEOUT = 120
BRIEF = Path(".cache") / "omc" / "brief.md"
WORKTREES = paths.STATE_SUBDIR / "design"
SESSION = f"/clankerswarm:brainstorm {BRIEF}"
KEBAB = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
SLUG_FORM = re.compile(r"[a-z0-9]+(-[a-z0-9]+){2,5}")  # three to six words
PROMPT = (
    "Reply with only a git branch slug for this piece of work: kebab-case, three to six "
    "lowercase ASCII words or numbers, nothing else. The work: {text}"
)
# What the lead never inherits: a caller's worker mark (a worker never starts a design anyway)
# and the roster's agent markers (the lead is no roster agent).
LEAD_ENV_DROPPED = ("CLANKERSWARM_CALL", *engine.ROSTER_MARKERS)


class DesignError(Exception):
    """The start is refused; nothing more is written."""


def say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def asker(model: str) -> Callable[[str], str]:
    """The provider's one-shot on `model`, its failures a `DesignError`."""
    one_shot = get_provider(PROVIDER).one_shot

    def ask(prompt: str) -> str:
        try:
            return one_shot(model, prompt, SLUG_TIMEOUT)
        except OSError as exc:
            raise DesignError(f"cannot run claude: {exc.strerror}") from exc
        except subprocess.TimeoutExpired as exc:
            raise DesignError(f"claude -p gave no answer in {SLUG_TIMEOUT} s") from exc
        except subprocess.CalledProcessError as exc:
            lines = (exc.stderr or "").strip().splitlines()
            raise DesignError(
                f"claude -p exited {exc.returncode}" + (f": {lines[-1]}" if lines else "")
            ) from exc

    return ask


def ask_slug(text: str, ask: Callable[[str], str]) -> str:
    """The slug `ask` gives for `text`, asked once more when its form is wrong, then refused."""
    answers = []
    for _ in range(2):
        answer = ask(PROMPT.format(text=text.strip())).strip()
        if SLUG_FORM.fullmatch(answer):
            return answer
        answers.append(answer)
    raise DesignError(
        "claude gave no slug of three to six kebab-case words, twice: "
        + ", ".join(repr(a) for a in answers)
    )


def slug_of(brief: str, ask: Callable[[str], str], *, cwd: Path) -> tuple[str, str]:
    """(the slug, the brief's text): an existing `*.md` file gives its name and text; anything
    else is free text, its slug asked of `ask`."""
    path = Path(cwd) / brief
    if brief.endswith(".md") and path.is_file():
        name = path.name[: -len(".md")]
        if not KEBAB.fullmatch(name):
            raise DesignError(f"the brief's name {name!r} is not kebab-case")
        try:
            return name, path.read_text()
        except (OSError, UnicodeDecodeError) as exc:
            raise DesignError(f"cannot read {brief}: {exc}") from exc
    text = brief.strip()
    if not text:
        raise DesignError("nothing to start: the brief is empty")
    return ask_slug(text, ask), text + "\n"


def lead_argv(slug: str) -> list[str]:
    """`claude -n <slug> --plugin-dir <repo>/plugin --permission-mode auto
    '/clankerswarm:brainstorm .cache/omc/brief.md'`."""
    return [
        "claude", "-n", slug, "--plugin-dir", str(skills.PLUGIN_DIR),
        "--permission-mode", engine.PERMISSION_MODE, SESSION,
    ]


def worktree(root: Path, slug: str, base: str, prefix: str) -> Path:
    """`<prefix><slug>`'s worktree: cut from `origin/<base>` (fetched first), or entered again."""
    path = Path(root) / WORKTREES / slug
    branch = prefix + slug
    try:
        gitops.fetch(root, "origin", base)
        if path.is_dir():
            return path
        if gitops.branch_exists(root, branch):
            gitops.add_existing_worktree(root, path, branch)
        else:
            gitops.add_worktree(root, path, branch, f"origin/{base}")
    except gitops.GitError as exc:
        raise DesignError(str(exc)) from exc
    return path


def _launch_in_herdr(env: Mapping[str, str], root: Path, cwd: Path, slug: str) -> int:
    host = hosts.choose_host(env, "herdr", root=root)
    if isinstance(host, str):
        raise DesignError(host)
    args = lead_argv(slug)[1:]
    try:
        mine = env.get("HERDR_TAB_ID")
        workspace = next(
            (t["workspace_id"] for t in host.tabs() if mine and t["tab_id"] == mine), None
        )
        if workspace is None:
            workspace, tab, pane = host.create_workspace(cwd, slug, {})
            host.rename_tab(tab, slug)
        else:
            tab, pane = host.create_tab(workspace, cwd, slug, {})
        host.agent_start(f"lead-{slug}", get_provider(PROVIDER).herdr_kind, pane, args)
    except hosts.HostError as exc:
        raise DesignError(f"the lead's tab: {exc}") from exc
    say(f"→ lead: herdr tab {slug} [ok]")
    return 0


def start(root: Path, brief: str, *, env: Mapping[str, str] | None = None) -> int:
    """The start; the lead's exit code in the foreground, 0 once it runs in its herdr tab.
    `DesignError` on a refusal."""
    env = dict(os.environ if env is None else env)
    root = Path(root)
    try:
        model = config.model_for(root, SLUG_TIER)
        branching = config.branching(root)
    except (config.ConfigError, config.ModelRefused) as exc:
        raise DesignError(str(exc)) from exc
    slug, text = slug_of(brief, asker(model), cwd=Path.cwd())
    say(f"→ slug: {slug} [ok]")
    path = worktree(root, slug, branching.base, branching.prefix)
    say(f"→ worktree: {branching.prefix}{slug} from origin/{branching.base} in {path} [ok]")
    target = path / BRIEF
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    except OSError as exc:
        raise DesignError(f"cannot write {target}: {exc.strerror}") from exc
    try:
        engine.ensure_running(root)
    except OSError as exc:
        say(f"[warn] the engine did not start: {exc}")
    if env.get("TERM_PROGRAM") == "herdr":
        return _launch_in_herdr(env, root, path, slug)
    lead_env = {k: v for k, v in env.items() if k not in LEAD_ENV_DROPPED}
    try:
        return subprocess.run(lead_argv(slug), cwd=path, env=lead_env, check=False).returncode
    except OSError as exc:
        raise DesignError(f"cannot run claude: {exc.strerror}") from exc
