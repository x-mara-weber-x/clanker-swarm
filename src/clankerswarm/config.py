"""`clankerswarm.yaml`: the swarm's size, roles, call budget and watchdog thresholds; the
project's model tiers."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

CONFIG_FILE = "clankerswarm.yaml"
OMC_CONFIG = Path("omc") / "config.yaml"
DEFAULT_BUDGET_USD = 20.0
# The tiers' models when the project's `omc/config.yaml` names none.
DEFAULT_MODELS = {"low": "sonnet", "medium": "opus", "max": "opus"}
RESERVED_ROLES = {"orchestrator"}
SUPPORTED_PROVIDERS = {"claude"}


class ConfigError(Exception):
    """`clankerswarm.yaml` is invalid."""


class ModelRefused(Exception):
    """A tier that is not one, or a Haiku-class model: never used for any agent."""


@dataclass(frozen=True)
class Role:
    name: str
    count: int
    provider: str = "claude"
    model: str | None = None
    permission_mode: str | None = None


@dataclass(frozen=True)
class Watchdog:
    """The watchdog's thresholds (`watchdog:`, record §6.4): the open calls a tree may hold, the
    minutes a running call may go without a usage event, and a crash loop's restarts in a window."""

    max_open_per_tree: int = 12
    idle_minutes: float = 20.0
    crash_restarts: int = 3
    crash_window_minutes: float = 10.0


@dataclass(frozen=True)
class Config:
    base: str = "main"
    title_model: str = "sonnet"
    roles: dict[str, Role] = field(default_factory=dict)
    budget_usd: float = DEFAULT_BUDGET_USD
    watchdog: Watchdog = field(default_factory=Watchdog)


@dataclass(frozen=True)
class Branching:
    """Where a design branch is cut from and what its name starts with."""

    base: str = "main"
    prefix: str = "feature/"


def config_path(root: Path) -> Path:
    return Path(root) / CONFIG_FILE


def _role(name: str, spec: object) -> Role:
    if name in RESERVED_ROLES:
        raise ConfigError(f"role name {name!r} is reserved")
    if not isinstance(spec, dict):
        raise ConfigError(f"role {name}: expected a mapping with `count`")
    count = spec.get("count")
    if not isinstance(count, int) or isinstance(count, bool):
        raise ConfigError(f"role {name}: `count` is required and must be an integer")
    if count < 0:
        raise ConfigError(f"role {name}: `count` must be >= 0")
    provider = spec.get("provider", "claude")
    if provider not in SUPPORTED_PROVIDERS:
        raise ConfigError(f"role {name}: provider {provider} not supported yet")
    model = spec.get("model")
    permission_mode = spec.get("permission_mode")
    return Role(
        name=name,
        count=count,
        provider=provider,
        model=None if model is None else str(model),
        permission_mode=None if permission_mode is None else str(permission_mode),
    )


def _positive(where: str, value: object, *, integer: bool) -> int | float:
    kinds = int if integer else int | float
    if isinstance(value, bool) or not isinstance(value, kinds) or value <= 0:
        what = "a positive integer" if integer else "a positive number"
        raise ConfigError(f"{CONFIG_FILE}: `{where}` must be {what}")
    return value if integer else float(value)


def _watchdog(data: object) -> Watchdog:
    """`watchdog:` (`max_open_per_tree`, `idle_minutes`, `crash_loop: {restarts,
    window_minutes}`), each key absent taking its default."""
    if data is None:
        return Watchdog()
    if not isinstance(data, dict):
        raise ConfigError(f"{CONFIG_FILE}: `watchdog` must be a mapping")
    crash = data.get("crash_loop") or {}
    if not isinstance(crash, dict):
        raise ConfigError(f"{CONFIG_FILE}: `watchdog.crash_loop` must be a mapping")
    default = Watchdog()
    return Watchdog(
        max_open_per_tree=_positive(
            "watchdog.max_open_per_tree",
            data.get("max_open_per_tree", default.max_open_per_tree), integer=True,
        ),
        idle_minutes=_positive(
            "watchdog.idle_minutes", data.get("idle_minutes", default.idle_minutes),
            integer=False,
        ),
        crash_restarts=_positive(
            "watchdog.crash_loop.restarts", crash.get("restarts", default.crash_restarts),
            integer=True,
        ),
        crash_window_minutes=_positive(
            "watchdog.crash_loop.window_minutes",
            crash.get("window_minutes", default.crash_window_minutes), integer=False,
        ),
    )


def load_config(root: Path) -> Config:
    """Read and validate `clankerswarm.yaml`; the defaults when it is absent."""
    path = config_path(root)
    if not path.exists():
        return Config()
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{CONFIG_FILE}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{CONFIG_FILE}: expected a mapping")
    roles_data = data.get("roles") or {}
    if not isinstance(roles_data, dict):
        raise ConfigError(f"{CONFIG_FILE}: `roles` must be a mapping")
    roles = {str(name): _role(str(name), spec) for name, spec in roles_data.items()}
    budget = data.get("budget_usd", DEFAULT_BUDGET_USD)
    if isinstance(budget, bool) or not isinstance(budget, int | float) or budget <= 0:
        raise ConfigError(f"{CONFIG_FILE}: `budget_usd` must be a positive number")
    return Config(
        base=str(data.get("base", "main")),
        title_model=str(data.get("title_model", "sonnet")),
        roles=roles,
        budget_usd=float(budget),
        watchdog=_watchdog(data.get("watchdog")),
    )


def _omc_config(root: Path) -> dict:
    """The project's `omc/config.yaml` as a mapping; `{}` when it is absent or no mapping."""
    path = Path(root) / OMC_CONFIG
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{OMC_CONFIG}: {exc}") from exc
    return data if isinstance(data, dict) else {}


def branching(root: Path) -> Branching:
    """`base` and `branch_prefix` from the project's `omc/config.yaml` when it names them, else
    `base` from `clankerswarm.yaml`, else the defaults (`main`, `feature/`)."""
    omc = _omc_config(root)
    base = omc.get("base")
    prefix = omc.get("branch_prefix")
    return Branching(
        base=str(base) if base else load_config(root).base,
        prefix=str(prefix) if prefix else Branching.prefix,
    )


def model_for(root: Path, tier: str) -> str:
    """The model of `tier` (`low`, `medium`, `max`) from the project's `omc/config.yaml` `models`.

    A tier the file does not name takes `DEFAULT_MODELS`. Refused (`ModelRefused`): a name that is
    no tier, and a Haiku-class model.
    """
    if tier not in DEFAULT_MODELS:
        raise ModelRefused(f"tier {tier!r} refused: one of {', '.join(DEFAULT_MODELS)}")
    models = _omc_config(root).get("models")
    if not isinstance(models, dict):
        models = {}
    model = str(models.get(tier) or DEFAULT_MODELS[tier])
    if "haiku" in model.lower():
        raise ModelRefused(
            f"tier {tier}: model {model} refused: the Haiku-class tier is never used"
        )
    return model


def config_hash(root: Path) -> str:
    """sha256 of the file's bytes, `""` when absent."""
    path = config_path(root)
    if not path.exists():
        return ""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_content(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")


_COUNT = re.compile(r"(\bcount\s*:\s*)(\d+)")


def bump_count(root: Path, role: str) -> int:
    """Raise `role`'s count by one, editing only that value in the text; return the new count.

    A role not listed is appended under `roles:` as `  <role>: { count: 1 }`.
    """
    path = config_path(root)
    text = path.read_text() if path.exists() else ""
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"

    if any(re.match(r"roles\s*:\s*[^\s#]", line) for line in lines):
        raise ConfigError("`roles:` carries an inline value; write it in block style")
    roles_at = next(
        (i for i, line in enumerate(lines) if re.match(r"roles\s*:\s*(#.*)?$", line.rstrip("\n"))),
        None,
    )
    if roles_at is None:
        lines.append("roles:\n")
        roles_at = len(lines) - 1

    # The roles block: the lines after `roles:` indented deeper than it.
    end = roles_at + 1
    while end < len(lines) and (not _is_content(lines[end]) or _indent(lines[end]) > 0):
        end += 1
    # Trailing blank or comment lines belong after the block.
    while end > roles_at + 1 and not _is_content(lines[end - 1]):
        end -= 1

    role_re = re.compile(rf"\s+{re.escape(role)}\s*:")
    for i in range(roles_at + 1, end):
        if not role_re.match(lines[i]):
            continue
        level = _indent(lines[i])
        j = i
        while j < end:
            if j > i and _is_content(lines[j]) and _indent(lines[j]) <= level:
                break
            match = _COUNT.search(lines[j])
            if match:
                new = int(match.group(2)) + 1
                lines[j] = lines[j][: match.start(2)] + str(new) + lines[j][match.end(2) :]
                path.write_text("".join(lines))
                return new
            j += 1
        raise ConfigError(f"role {role}: no `count` to raise")

    lines.insert(end, f"  {role}: {{ count: 1 }}\n")
    path.write_text("".join(lines))
    return 1
