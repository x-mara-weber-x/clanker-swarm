"""The e2e image and one scenario's container (record §10.7), adapted from omc v2's
`tests/e2e/harness/container.py` and `image.py`.

**The image** `clankerswarm-e2e:<sha12>`: built from `tests/e2e/Dockerfile` with the pins of
`tests/e2e/versions.env` as build arguments, reused while its inputs are unchanged. The tag hashes
`hashed_files()`: the pins, the Dockerfile, the entrypoint, and this checkout's `pyproject.toml`
and `uv.lock` (whose packages the image pre-fetches, so a container syncs offline).

    python tests/e2e/harness/container.py build   # build when missing; print the tag
    python tests/e2e/harness/container.py tag     # the tag the current inputs give

**A container** (a context manager): a fresh container of the image with this checkout's working
tree (without `.git`, `.cache` and `.venv`) copied to /v2 and synced offline (`/v2/.venv`, its
`clankerswarm` first on PATH), and the testbed (`tests/e2e/testbed/`, without `faults/`) copied
to /work/project, the chosen fault folders applied over it, committed on `main` and pushed to the
bare /srv/origin.git. It is driven through `docker exec` as `tester`, and removed on exit with its
artifacts collected: `status.txt`, `container.log`, `project-cache/` (the project's
`.cache/clankerswarm/`: the store, the logs), `store.txt` (the store's calls, questions, waits and
effects), `claude-projects/` (the session transcripts), each passed through `report.redact`.

**The footprint check** (container tier): setup ends by touching `/v2/.cache/e2e-start`;
`changed_files()` lists every file of the container's own file system newer than it, and
`check_footprint` fails the scenario when one is outside the work tree (/v2) and the project's
`.cache/clankerswarm/`.
"""

from __future__ import annotations

import atexit
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path, PurePosixPath
from typing import NamedTuple

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harness import auth, report  # noqa: E402

EH = report.EH
REPO = report.REPO
IMAGE = "clankerswarm-e2e"
WORK_TREE = "/v2"
PROJECT = "/work/project"
STORE = f"{PROJECT}/.cache/clankerswarm"
MARKER = f"{WORK_TREE}/.cache/e2e-start"
LEAD = "lead-e2e"
TIMEOUT = 900
SLOW_TIMEOUT = 2400
IDLE_MARGIN = 900
TAIL = 40
COLLECT_TIMEOUT = 120
PRUNED = ("/proc", "/sys", "/dev")

_tag_lock = threading.Lock()
_tag = None
_live: set[str] = set()
_live_lock = threading.Lock()


# --- the image -------------------------------------------------------------------------------


def hashed_files() -> list[Path]:
    return [EH / n for n in ("versions.env", "Dockerfile", "entrypoint.sh")] + [
        REPO / n for n in ("pyproject.toml", "uv.lock")
    ]


def versions() -> dict[str, str]:
    lines = (EH / "versions.env").read_text(encoding="utf-8").splitlines()
    return dict(
        line.strip().split("=", 1) for line in lines if line.strip() and not line.startswith("#")
    )


def compute_tag(files: list[Path] | None = None, *, root: Path = REPO) -> str:
    """`clankerswarm-e2e:<sha12>` of the files' names (relative to `root`) and bytes."""
    digest = hashlib.sha256()
    for path in files if files is not None else hashed_files():
        data = Path(path).read_bytes()
        digest.update(f"{os.path.relpath(path, root)}\0{len(data)}\0".encode())
        digest.update(data)
    return f"{IMAGE}:{digest.hexdigest()[:12]}"


def image_exists(tag: str) -> bool:
    return subprocess.run(["docker", "image", "inspect", tag], capture_output=True).returncode == 0


def ensure_image(*, stream: bool = False) -> str:
    """The tag of the image for the current inputs, built when missing."""
    tag = compute_tag()
    if not image_exists(tag):
        build_image(tag, stream=stream)
    return tag


def build_image(tag: str, *, stream: bool) -> None:
    with tempfile.TemporaryDirectory(prefix="cse2e-image-") as ctx:
        for name in ("Dockerfile", "entrypoint.sh"):
            shutil.copy(EH / name, ctx)
        py = Path(ctx) / "cs-py"
        py.mkdir()
        for name in ("pyproject.toml", "uv.lock"):
            shutil.copy(REPO / name, py)
        cmd = ["docker", "build", "--progress", "plain", "-t", tag]
        for key, value in versions().items():
            cmd += ["--build-arg", f"{key}={value}"]
        cmd.append(ctx)
        if stream:
            subprocess.run(cmd, check=True)
            return
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError(
                f"docker build of {tag} failed ({r.returncode}):\n{(r.stdout + r.stderr)[-6000:]}"
            )


def image_tag() -> str:
    """The image the containers run: $CSE2E_IMAGE (run.py sets it once), else `ensure_image()`."""
    global _tag
    env = os.environ.get("CSE2E_IMAGE")
    if env:
        return env
    with _tag_lock:
        if _tag is None:
            _tag = ensure_image()
        return _tag


# --- the footprint ---------------------------------------------------------------------------


def _under(path: str, root: str) -> bool:
    p, r = PurePosixPath(path), PurePosixPath(root)
    return p == r or r in p.parents


def footprint(changed, *, work_tree: str = WORK_TREE, project: str = PROJECT) -> list[str]:
    """The paths of `changed` outside the work tree and the project's `.cache/clankerswarm/`,
    sorted: what the scenario wrote where clankerswarm must not."""
    store = f"{project.rstrip('/')}/.cache/clankerswarm"
    return sorted(p for p in changed if p and not (_under(p, work_tree) or _under(p, store)))


def check_footprint(c) -> None:
    """Fail the scenario (AssertionError) when `c.changed_files()` has a path outside the work
    tree and the store."""
    outside = footprint(c.changed_files())
    if outside:
        listed = "\n".join(outside[:40])
        raise AssertionError(
            f"footprint: {len(outside)} file(s) written outside {WORK_TREE} and {STORE}:\n{listed}"
        )


# --- the container ---------------------------------------------------------------------------

SETUP = r"""
set -euo pipefail
ready() {
    for p in /proc/[0-9]*; do
        tr '\0' ' ' < "$p/cmdline" 2>/dev/null | grep -Eq '^sleep [0-9]{3,} $' && return 0
    done
    return 1
}
for _ in $(seq 300); do ready && break; sleep 0.1; done
ready || { echo "setup: the entrypoint did not finish within 30 s" >&2; exit 1; }
tar -C /v2-src --exclude=./.git --exclude=./.cache --exclude=./.venv -cf - . | tar -C /v2 -xf -
(cd /v2 && uv sync --frozen --offline -q)
git config --global user.name 'e2e tester'
git config --global user.email e2e@example.invalid
git config --global init.defaultBranch main
git config --global commit.gpgsign false
mkdir -p /work/project
tar -C /v2/tests/e2e/testbed --exclude=./faults -cf - . | tar -C /work/project -xf -
for fault in $FAULTS; do cp -a "/v2/tests/e2e/testbed/faults/$fault/." /work/project/; done
cd /work/project
git init -q -b main
git add -A
git commit -q -m "testbed${FAULTS:+ with $FAULTS}"
git init -q --bare /srv/origin.git
git remote add origin /srv/origin.git
git push -q -u origin main
mkdir -p /v2/.cache/tmp
touch /v2/.cache/e2e-start
"""

STORE_DUMP = r"""
import json, sqlite3, sys
conn = sqlite3.connect(sys.argv[1]); conn.row_factory = sqlite3.Row
for table in ("calls", "waits", "questions", "effects", "restarts", "alerts"):
    try:
        rows = conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
    except sqlite3.Error:
        continue
    print(f"## {table}")
    for row in rows:
        print(json.dumps(dict(row), default=str))
"""

QUERY = r"""
import json, sqlite3, sys
conn = sqlite3.connect(sys.argv[1]); conn.row_factory = sqlite3.Row
print(json.dumps([dict(r) for r in conn.execute(sys.argv[2], json.loads(sys.argv[3]))]))
"""


class Result(NamedTuple):
    code: int
    out: str
    err: str

    @property
    def ok(self) -> bool:
        return self.code == 0


class ContainerError(RuntimeError):
    """A container that would not start or set up, or an `exec` that failed or timed out."""

    def __init__(self, message, result=None):
        super().__init__(message)
        self.result = result


def tail(text: str, n: int = TAIL) -> str:
    return "\n".join(text.rstrip("\n").splitlines()[-n:])


def show(cmd) -> str:
    text = cmd if isinstance(cmd, str) else shlex.join(cmd)
    return text if len(text) <= 2000 else text[:2000] + " …"


def secrets_of(creds_path) -> list[str]:
    """The access token and the account's identity strings of the mounted login: redacted
    literally, whatever form they turn up in."""
    oauth = auth.read_json(os.path.join(creds_path, auth.CREDENTIALS)).get("claudeAiOauth") or {}
    account = auth.read_json(os.path.join(creds_path, auth.CONFIG)).get("oauthAccount") or {}
    values = [oauth.get("accessToken")] + (
        list(account.values()) if isinstance(account, dict) else []
    )
    return [v for v in values if isinstance(v, str) and len(v) >= 8]


class Container:
    """A scenario's container; `exec`, `put`, `get`, `query` act inside it (default working
    directory: the project). `artifacts` is the host folder of the scenario's artifacts."""

    project = PROJECT

    def __init__(
        self,
        scenario_id: str,
        *,
        live=False,
        faults=(),
        env=None,
        cpus=2,
        memory="4g",
        timeout=TIMEOUT,
    ):
        self.scenario_id = scenario_id
        self.live = live
        self.faults = tuple(faults)
        self.env = dict(env or {})
        self.cpus = cpus
        self.memory = memory
        self.timeout = timeout
        self.run = report.run_id()
        self.name = f"cse2e-{self.run}-" + re.sub(r"[^a-z0-9_.-]", "-", scenario_id.lower())
        self.artifacts = report.scenario_dir(scenario_id, self.run)
        self.timed_out = False
        self._lock = threading.Lock()
        self._collected = False
        self._removed = False
        self._timer = None

    def __enter__(self) -> Container:
        try:
            tag = image_tag()
            creds = (
                auth.prepare(need_minutes=auth.need_minutes(self.timeout)) if self.live else None
            )
            try:
                if creds:
                    report.add_secrets(secrets_of(creds.path))
                self._start(tag, creds)
                self._setup()
            finally:
                if creds:
                    creds.close()
        except BaseException as e:
            self._finish(type(e))
            raise
        return self

    def __exit__(self, exc_type, exc, tb):
        self._finish(exc_type)
        return False

    def _start(self, tag, creds) -> None:
        cmd = [
            "docker",
            "run",
            "-d",
            "--rm",
            "--init",
            "--name",
            self.name,
            "--label",
            f"cse2e={self.run}",
            "--label",
            f"cse2e.scenario={self.scenario_id}",
            "--cpus",
            str(self.cpus),
            "--memory",
            self.memory,
            "-v",
            f"{REPO}:/v2-src:ro",
        ]
        if not self.live:
            cmd += ["--network", "none"]
        if creds:
            cmd += ["-v", f"{creds.path}:/creds:ro"]
        for key, value in self.env.items():
            cmd += ["-e", f"{key}={value}"]
        cmd += [tag, "sleep", str(int(self.timeout) + IDLE_MARGIN)]
        with _live_lock:
            _live.add(self.name)
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if r.returncode:
            raise ContainerError(
                f"docker run of {self.name} ({tag}) exited {r.returncode}:\n{tail(r.stderr)}"
            )
        self._timer = threading.Timer(self.timeout, self._expire)
        self._timer.daemon = True
        self._timer.start()

    def _setup(self) -> None:
        r = self.exec(
            ["bash", "-c", SETUP],
            check=False,
            timeout=300,
            cwd="/work",
            env={"FAULTS": " ".join(self.faults)},
        )
        if not r.ok:
            raise ContainerError(f"setup of {self.name} exited {r.code}:\n{tail(r.err)}", r)

    def _expire(self) -> None:
        with self._lock:
            if self._removed:
                return
            self.timed_out = True
            self._cleanup()

    def _cleanup(self) -> None:
        try:
            self._collect()
        finally:
            self._removed = True
            with _live_lock:
                _live.discard(self.name)
            subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, timeout=120)

    def _finish(self, exc_type) -> None:
        if self._timer:
            self._timer.cancel()
        with self._lock:
            if not self._removed:
                self._cleanup()
            if self.timed_out:
                status = "TIMEOUT"
            elif exc_type is not None:
                status = f"RAISED {exc_type.__name__}"
            else:
                status = "OK"
            try:
                (self.artifacts / "status.txt").write_text(status + "\n", encoding="utf-8")
            except OSError:
                pass

    def _collect(self) -> None:
        if self._collected:
            return
        self._collected = True
        try:
            logs = subprocess.run(
                ["docker", "logs", self.name], capture_output=True, timeout=COLLECT_TIMEOUT
            )
            if logs.returncode == 0:
                self._write("container.log", logs.stdout + logs.stderr)
            dump = self._raw(
                [f"{WORK_TREE}/.venv/bin/python", "-c", STORE_DUMP, f"{STORE}/swarm.sqlite"]
            )
            if dump.returncode == 0:
                self._write("store.txt", dump.stdout)
            self._copy_tree(f"{PROJECT}/.cache", "clankerswarm", "project-cache")
            self._copy_tree(f"{WORK_TREE}/.cache", "chaos", "chaos")
            self._copy_tree("/home/tester/.claude", "projects", "claude-projects")
        except Exception as e:  # noqa: BLE001 - a dead container leaves fewer artifacts
            try:
                self._write("collect-error.txt", f"{type(e).__name__}: {e}\n")
            except OSError:
                pass

    def _copy_tree(self, parent: str, name: str, dest: str) -> None:
        tarred = self._raw(
            [
                "bash",
                "-c",
                'test -d "$1/$2" || exit 0; tar -C "$1" -cf - '
                '--exclude=__pycache__ --exclude=work "$2"',
                "_",
                parent,
                name,
            ]
        )
        if tarred.returncode or not tarred.stdout:
            return
        with tarfile.open(fileobj=io.BytesIO(tarred.stdout)) as tar:
            for member in tar:
                if not member.isfile():
                    continue
                rel = PurePosixPath(member.name)
                if (
                    rel.is_absolute()
                    or ".." in rel.parts
                    or rel.parts[:1] != (name,)
                    or len(rel.parts) < 2
                ):
                    continue
                data = tar.extractfile(member).read()
                if rel.suffix in (".sqlite", ".sqlite-wal", ".sqlite-shm"):
                    path = self.artifacts / dest / PurePosixPath(*rel.parts[1:])
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)  # the store itself: binary, its dump is store.txt
                    continue
                self._write(str(PurePosixPath(dest, *rel.parts[1:])), data)

    def _write(self, rel: str, data) -> None:
        path = self.artifacts / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        text = data.decode("utf-8", "surrogateescape") if isinstance(data, bytes) else data
        path.write_bytes(report.redact(text).encode("utf-8", "surrogateescape"))

    def _raw(self, argv, timeout=COLLECT_TIMEOUT):
        return subprocess.run(
            ["docker", "exec", "-u", "tester", "-w", PROJECT, self.name, *argv],
            capture_output=True,
            timeout=timeout,
        )

    # ---- acting inside ----------------------------------------------------------------------

    def exec(self, cmd, *, check=True, timeout=120, env=None, cwd=None, input=None) -> Result:
        """Run `cmd` (a str for `bash -lc`, or an argv list) as tester in `cwd` (default the
        project); `env` adds variables. Raises ContainerError past `timeout` seconds, and with
        `check` on a non-zero exit; the message never names `env`'s values."""
        argv = ["docker", "exec"]
        if input is not None:
            argv.append("-i")
        argv += ["-u", "tester", "-w", cwd or PROJECT]
        for key, value in (env or {}).items():
            argv += ["-e", f"{key}={value}"]
        inner = ["bash", "-lc", cmd] if isinstance(cmd, str) else [str(a) for a in cmd]
        argv += [self.name, "timeout", "-k", "5", str(timeout), *inner]
        start = time.monotonic()
        try:
            data = input.encode() if isinstance(input, str) else input
            p = subprocess.run(argv, input=data, capture_output=True, timeout=timeout + 30)
        except subprocess.TimeoutExpired as e:
            r = Result(
                124,
                (e.stdout or b"").decode(errors="replace"),
                (e.stderr or b"").decode(errors="replace"),
            )
            raise ContainerError(self._message(cmd, r, f"timed out after {timeout} s"), r) from None
        r = Result(
            p.returncode, p.stdout.decode(errors="replace"), p.stderr.decode(errors="replace")
        )
        if r.code in (124, 137) and time.monotonic() - start >= timeout - 0.5:
            raise ContainerError(self._message(cmd, r, f"timed out after {timeout} s"), r)
        if check and not r.ok:
            raise ContainerError(self._message(cmd, r, f"exited {r.code}"), r)
        return r

    def _message(self, cmd, r, what) -> str:
        why = f" (removed at its {self.timeout} s limit)" if self.timed_out else ""
        return (
            f"{show(cmd)} {what} in {self.name}{why}\n--- stderr (last {TAIL} lines)\n"
            f"{tail(r.err)}\n--- stdout (last {TAIL} lines)\n{tail(r.out)}"
        )

    def put(self, path: str, text: str) -> None:
        self.exec(
            ["bash", "-c", 'mkdir -p -- "$(dirname -- "$1")" && cat > "$1"', "_", path],
            input=text.encode(),
        )

    def get(self, path: str) -> str:
        return self.exec(["cat", "--", path]).out

    def exists(self, path: str) -> bool:
        return self.exec(["test", "-e", path], check=False).ok

    def query(self, sql: str, params=()) -> list[dict]:
        """The rows of `sql` over the project's store, as dicts ([] before the store exists)."""
        if not self.exists(f"{STORE}/swarm.sqlite"):
            return []
        r = self.exec(
            [
                f"{WORK_TREE}/.venv/bin/python",
                "-c",
                QUERY,
                f"{STORE}/swarm.sqlite",
                sql,
                json.dumps(list(params)),
            ]
        )
        return json.loads(r.out)

    def changed_files(self) -> list[str]:
        """Every file of the container's own file system newer than setup's marker."""
        prune = []
        for path in PRUNED:
            prune += ["-path", path, "-o"]
        r = self.exec(
            [
                "find",
                "/",
                "-xdev",
                "(",
                *prune[:-1],
                ")",
                "-prune",
                "-o",
                "(",
                "-type",
                "f",
                "-o",
                "-type",
                "l",
                ")",
                "-newer",
                MARKER,
                "-print",
            ],
            check=False,
            timeout=300,
            cwd="/",
        )
        return [line for line in r.out.splitlines() if line and line != MARKER]


class Scenario(unittest.TestCase):
    """Base of the scenario classes: `TIER` ('container' or 'live'), `SLOW`, and `container()`
    for the scenario the running `test_<ID>_<slug>` method names."""

    TIER = "container"
    SLOW = False

    @property
    def scenario_id(self) -> str:
        return report.scenario_id(self._testMethodName)

    def container(self, **kwargs) -> Container:
        kwargs.setdefault("live", self.TIER == "live")
        kwargs.setdefault("timeout", SLOW_TIMEOUT if self.SLOW else TIMEOUT)
        return Container(self.scenario_id, **kwargs)


def remove_all(run: str | None = None) -> list[str]:
    """`docker rm -f` every container this process started and still holds (or, with `run`,
    every container of that run's label); the names removed."""
    with _live_lock:
        names = set(_live)
    if run and shutil.which("docker"):
        listed = subprocess.run(
            ["docker", "ps", "-a", "--filter", f"label=cse2e={run}", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout.split()
        names.update(listed)
    if names:
        subprocess.run(["docker", "rm", "-f", *sorted(names)], capture_output=True, timeout=120)
    return sorted(names)


atexit.register(remove_all)


def main(argv: list[str]) -> int:
    if argv == ["build"]:
        print(ensure_image(stream=True))
    elif argv == ["tag"]:
        print(compute_tag())
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
