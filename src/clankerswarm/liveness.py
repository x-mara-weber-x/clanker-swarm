"""The swarm is live exactly while `clankerswarm run` holds `run.lock`."""

from __future__ import annotations

import fcntl
import time
from pathlib import Path
from typing import IO

from clankerswarm.paths import state_dir

LOCK_FILE = "run.lock"
RUN_LOCK_WAIT = 1.0  # seconds `hold_run_lock` waits out a concurrent probe


class AlreadyRunning(Exception):
    """Another `clankerswarm run` holds the lock."""


def lock_path(root: Path) -> Path:
    return state_dir(root) / LOCK_FILE


def _try_lock(root: Path, mode: int) -> IO | None:
    handle = open(lock_path(root), "a")  # held open by the caller
    try:
        fcntl.flock(handle, mode | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def is_live(root: Path) -> bool:
    """True while `run` holds `run.lock` exclusively.

    Probed with a non-blocking shared lock: probes never exclude each other, `run`'s
    exclusive lock excludes them all.
    """
    handle = _try_lock(root, fcntl.LOCK_SH)
    if handle is None:
        return True
    handle.close()
    return False


def hold_run_lock(root: Path) -> IO:
    """Take `run.lock` for the caller's life (closing the handle releases it).

    Retries for up to `RUN_LOCK_WAIT` seconds, so a probe's brief shared lock never
    refuses a starting run.
    """
    deadline = time.monotonic() + RUN_LOCK_WAIT
    handle = _try_lock(root, fcntl.LOCK_EX)
    while handle is None and time.monotonic() < deadline:
        time.sleep(0.02)
        handle = _try_lock(root, fcntl.LOCK_EX)
    if handle is None:
        raise AlreadyRunning(f"clankerswarm run is already running for {root}")
    return handle
