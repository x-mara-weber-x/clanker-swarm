import subprocess
import sys
from pathlib import Path

import pytest

from clankerswarm import liveness

HOLDER = """
import fcntl, sys
f = open(sys.argv[1], "a")
fcntl.flock(f, fcntl.LOCK_EX)
print("held", flush=True)
sys.stdin.readline()
"""


def test_is_live_when_lock_held(repo: Path):
    assert liveness.is_live(repo) is False
    lock = liveness.lock_path(repo)
    child = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(lock)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == "held"
        assert liveness.is_live(repo) is True
    finally:
        child.stdin.close()
        child.wait(timeout=10)
    assert liveness.is_live(repo) is False


def test_hold_run_lock(repo: Path):
    held = liveness.hold_run_lock(repo)
    try:
        assert liveness.is_live(repo) is True
        with pytest.raises(liveness.AlreadyRunning):
            liveness.hold_run_lock(repo)
    finally:
        held.close()
    assert liveness.is_live(repo) is False


PROBE = """
import fcntl, sys
f = open(sys.argv[1], "a")
fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
print("probing", flush=True)
sys.stdin.readline()
"""


def _probe(lock: Path) -> subprocess.Popen:
    child = subprocess.Popen(
        [sys.executable, "-c", PROBE, str(lock)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert child.stdout.readline().strip() == "probing"
    return child


def test_concurrent_probes_read_not_live(repo: Path):
    child = _probe(liveness.lock_path(repo))  # another probe, mid-flight
    try:
        assert liveness.is_live(repo) is False
    finally:
        child.stdin.close()
        child.wait(timeout=10)


def test_hold_run_lock_waits_out_a_probe(repo: Path):
    import threading

    child = _probe(liveness.lock_path(repo))
    threading.Timer(0.2, child.stdin.close).start()
    try:
        held = liveness.hold_run_lock(repo)
        held.close()
    finally:
        child.wait(timeout=10)
