"""The host auth pre-flight (record §10.7), adapted from omc v2's `tests/e2e/harness/auth.py`
(and its `SPIKE-auth.md`): the owner's Claude login, copied minimal into a temporary folder that
the live scenario containers mount read-only as /creds (the image's `entrypoint.sh` installs it
for user tester).

`prepare()` reads `~/.claude/.credentials.json` and writes into the folder only
  - claude.credentials.json: {"claudeAiOauth": <the host block without refreshToken>}
  - claude.json: {"hasCompletedOnboarding": true, "oauthAccount": <the host's block, if any>}
No other key of either host file is copied (they hold other services' tokens, the owner's
project history and MCP configuration), and no token value is ever printed, logged or put into
an exception. omc v2's spike showed Claude runs on the access token alone, so the refresh token
stays out and no container can rotate the host's.

The need is per container, checked when it starts: its wall-clock limit plus MARGIN_MINUTES.
Nothing here writes the host's `~/.claude` (record §10.7): this module runs no host `claude`,
calls no OAuth endpoint and never touches the refresh token. A token too short for a scenario is
refused, telling the owner to refresh it themselves (any `claude` command run once) and rerun.
"""

import json
import os
import shutil
import tempfile
import time

DEFAULT_LIMIT = 900  # container.TIMEOUT, the wall-clock limit of a scenario's container (seconds)
MARGIN_MINUTES = 10  # the token must outlive the limit by this much (setup, collection, clock skew)
MIN_MINUTES = DEFAULT_LIMIT // 60 + MARGIN_MINUTES
CONTAINER_UID = 1000
CREDENTIALS = "claude.credentials.json"
CONFIG = "claude.json"


class AuthMissing(RuntimeError):
    """No usable Claude login on the host."""


class AuthExpiring(RuntimeError):
    """The host access token is too short-lived for the container; the harness never refreshes
    it (that would write the host's `~/.claude`): the owner does, then reruns."""

    def __init__(self, minutes_left, need=MIN_MINUTES):
        self.minutes_left = minutes_left
        self.need = need
        super().__init__(
            f"the Claude access token has {minutes_left} min left (need {need}); the harness "
            f"never refreshes it on the host: refresh it yourself (run any claude command once, "
            f"e.g. claude -p ok, or claude auth login), then rerun"
        )


class CredsDir:
    """The temporary creds folder: `.path` is the folder to mount as /creds:ro, `.root` the
    temporary directory removed by `close()` (also at context exit, exceptions included)."""

    def __init__(self, root, path):
        self.root = root
        self.path = path

    def close(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def minutes_left(expires_at_ms, now=None):
    """Whole minutes until `expires_at_ms` (ms since the epoch), rounded down; negative once
    expired."""
    now = time.time() if now is None else now
    return int((expires_at_ms / 1000 - now) // 60)


def need_minutes(limit_seconds):
    """The minutes a token must have left for a container limited to `limit_seconds`."""
    return -(-limit_seconds // 60) + MARGIN_MINUTES


def prepare(home=None, container_uid=CONTAINER_UID, need_minutes=MIN_MINUTES):
    """Check the host login has `need_minutes` left (refused when short, never refreshed); the
    CredsDir."""
    home = home or os.path.expanduser("~")
    oauth = read_oauth(home)
    left = minutes_left(oauth["expiresAt"])
    if left < need_minutes:
        raise AuthExpiring(left, need_minutes)
    config = {"hasCompletedOnboarding": True}
    account = read_json(os.path.join(home, ".claude.json")).get("oauthAccount")
    if account is not None:
        config["oauthAccount"] = account
    return write_creds(
        {"claudeAiOauth": {k: v for k, v in oauth.items() if k != "refreshToken"}},
        config,
        container_uid,
    )


def read_json(path):
    """The JSON object at `path`, or {} when it is missing, unreadable or not an object."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read_oauth(home):
    path = os.path.join(home, ".claude", ".credentials.json")
    oauth = read_json(path).get("claudeAiOauth")
    if (
        not isinstance(oauth, dict)
        or not isinstance(oauth.get("accessToken"), str)
        or not oauth["accessToken"]
        or not isinstance(oauth.get("expiresAt"), (int, float))
    ):
        raise AuthMissing(
            f"no Claude login in {path} (a claudeAiOauth access token with its expiry); "
            f"run: claude auth login"
        )
    return oauth


def write_creds(credentials, config, container_uid):
    """Write both files into a fresh temporary folder readable by `container_uid` through a
    read-only bind mount: 0600 files in the 0700 temporary directory when the container user is
    the host user (the usual case); else 0644 files in a 0755 subfolder of the 0700 temporary
    directory, which no other host user can traverse."""
    root = tempfile.mkdtemp(prefix="cse2e-creds-")
    try:
        if container_uid == os.getuid():
            path, dir_mode, file_mode = root, 0o700, 0o600
        else:
            path, dir_mode, file_mode = os.path.join(root, "creds"), 0o755, 0o644
            os.mkdir(path)
        for name, data in ((CREDENTIALS, credentials), (CONFIG, config)):
            target = os.path.join(path, name)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.chmod(target, file_mode)
        os.chmod(path, dir_mode)
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise
    return CredsDir(root, path)
