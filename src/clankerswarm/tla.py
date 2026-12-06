"""The call protocol's TLA+ model (spec/Calls.tla): TLC's checks, and the traces that bind the
model to the code.

`python -m clankerswarm.tla run` (`just tla-check`): tla2tools.jar (TLA+ v1.7.4) fetched once into
.cache/tla and checked against spec/tla2tools.jar.sha256; TLC exhaustive on spec/MCCalls.cfg (the
safety invariants, symmetry on the workers) on half the cores this process may use; TLC on
spec/MCLive.cfg (the liveness properties under fairness, checked once at the end); then TLC's
simulation on spec/Traces.cfg (fixed seed, one worker), each behaviour converted to
tests/traces/NNN.ndjson (the directory emptied first), failing unless every action appears; then
spec/tlc-report.json. Any violation, deadlock or error stops it and nothing is written.

`python -m clankerswarm.tla check` (in omc/bin/check): the same, skipped when the content hash of
the model, its configurations, the jar's pin and this converter equals the `inputs_sha256` of the
committed spec/tlc-report.json and tests/traces/ holds exactly the traces it lists, byte for byte:
a fresh checkout skips it too.

How the traces leave TLC: TLC's own state dumps (`-simulate file=...`), parsed here by a small
recursive-descent parser (adapted from apuntalo.co's src/tools/tla-traces/tla_traces.py, which
settled it on 1.7.4: TLCExt's `Trace` and the CommunityModules `Json` route do not run on it). A
dump's header line names its own path and is skipped; the dumps of two runs are otherwise
byte-identical.

One line per step: `step`, `action` (the model's `last.op`), `args` (its `last.args`) and `state`,
the store's projection the code matches: `calls`, `waits`, `questions` (named `<call>/<kind>`),
`effects`, `alive`, `spent`. Model values are their names, sets sorted lists. Stdlib only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from pathlib import Path

JAR_URL = "https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar"
SPEC_FILES = (
    "Calls.tla",
    "MCCalls.tla",
    "MCCalls.cfg",
    "MCLive.cfg",
    "Traces.cfg",
    "tla2tools.jar.sha256",
)
SEED, COUNT, DEPTH = 1, 60, 40  # simulation seed, behaviours, states per behaviour

# Every action the traces must take at least once; Call both new and re-attached, Crash of a worker
# and of the engine
ACTIONS = (
    "Call",
    "Await",
    "Wake",
    "Return",
    "Ask",
    "Answer",
    "EffectStart",
    "EffectDone",
    "Crash",
    "Restart",
    "Start",
    "Resume",
    "HoldResume",
    "Fail",
    "StopTree",
)


class TlaError(Exception):
    """TLC failed or found a violation, or its output or traces break the model's promise."""


class ModelValue(str):
    """A TLC model value (w1, lead, ...), as opposed to a string."""


class TlaSet(tuple):
    """A TLA+ set, its elements in TLC's printed order."""


class TlaFunction(dict):
    """A TLA+ function printed `(k :> v @@ ...)`; its keys are the parsed values made hashable."""


def repo_root() -> Path:
    from clankerswarm.paths import checkout_root

    return checkout_root(Path.cwd()) or Path(__file__).resolve().parents[2]


# ---- parsing TLC's state dumps

_TOKEN = re.compile(
    r'\s*(?:(?P<str>"(?:[^"\\]|\\.)*")|(?P<int>-?\d+)|(?P<op>/\\|\|->|:>|@@|<<|>>|==|[\[\]{}(),=])'
    r"|(?P<id>[A-Za-z_][A-Za-z0-9_]*))"
)


def _tokens(text: str) -> list[tuple[str, str]]:
    out, i, text = [], 0, text.rstrip()
    while i < len(text):
        m = _TOKEN.match(text, i)
        if not m or m.end() == i:
            raise TlaError(f"unexpected text at {i}: {text[i : i + 20]!r}")
        i = m.end()
        kind = m.lastgroup
        out.append((kind, m.group(kind)))
    return out


def _hashable(v):
    if isinstance(v, list):
        return tuple(_hashable(x) for x in v)
    if isinstance(v, dict):
        return tuple(sorted((k, _hashable(x)) for k, x in v.items()))
    return v


class _Parser:
    def __init__(self, text: str):
        self.toks, self.i = _tokens(text), 0

    def peek(self):
        return self.toks[self.i] if self.i < len(self.toks) else (None, None)

    def take(self, op: str | None = None):
        if self.i >= len(self.toks):
            raise TlaError("unexpected end of text")
        tok = self.toks[self.i]
        if op is not None and tok != ("op", op):
            raise TlaError(f"expected {op!r}, found {tok[1]!r}")
        self.i += 1
        return tok

    def items(self, close: str, item):
        out = []
        if self.peek() == ("op", close):
            self.take(close)
            return out
        while True:
            out.append(item())
            if self.take()[1] == close:
                return out
            if self.toks[self.i - 1] != ("op", ","):
                raise TlaError(f"expected , or {close!r}")

    def value(self):
        kind, tok = self.take()
        if kind == "str":
            return json.loads(tok)
        if kind == "int":
            return int(tok)
        if kind == "id":
            return {"TRUE": True, "FALSE": False}.get(tok, ModelValue(tok))
        if tok == "<<":
            return self.items(">>", self.value)
        if tok == "{":
            return TlaSet(self.items("}", self.value))
        if tok == "[":

            def field():
                name = self.take()[1]
                self.take("|->")
                return name, self.value()

            return dict(self.items("]", field))
        if tok == "(":
            out = TlaFunction()
            while True:
                key = self.value()
                self.take(":>")
                out[_hashable(key)] = self.value()
                if self.take()[1] == ")":
                    return out
                if self.toks[self.i - 1] != ("op", "@@"):
                    raise TlaError("expected @@ or )")
        raise TlaError(f"unexpected {tok!r}")

    def state(self) -> dict:
        out = {}
        while self.i < len(self.toks):
            self.take("/\\")
            name = self.take()[1]
            self.take("=")
            out[name] = self.value()
        return out


def parse_value(text: str):
    p = _Parser(text)
    v = p.value()
    if p.i != len(p.toks):
        raise TlaError("text after the value")
    return v


def parse_dump(text: str) -> list[dict]:
    """The states of one behaviour TLC dumped with -simulate file=..., in order."""
    chunks = re.split(r"^STATE_\d+ ==[ \t]*$", text, flags=re.M)[1:]
    if not chunks:
        raise TlaError("no states in the dump")
    chunks[-1] = re.sub(r"^=+\s*\Z", "", chunks[-1].rstrip() + "\n", flags=re.M)
    return [_Parser(c).state() for c in chunks]


# ---- converting


def _name(v) -> str:
    """An id: a model value's name, a question's `<call>/<kind>`."""
    if isinstance(v, tuple | list):
        return "/".join(_name(x) for x in v)
    return str(v)


def plain(v):
    if isinstance(v, ModelValue):
        return str(v)
    if isinstance(v, TlaSet):
        return sorted((plain(x) for x in v), key=lambda x: json.dumps(x, sort_keys=True))
    if isinstance(v, list):
        # the model's only sequences are a question's id, <<call, kind>>
        return _name(v)
    if isinstance(v, TlaFunction):
        return {_name(k): plain(x) for k, x in v.items()}
    if isinstance(v, dict):
        return {k: plain(x) for k, x in v.items()}
    return v


def _function(v) -> dict:
    """A function of the state; TLC prints the empty one `<< >>`."""
    return {} if v == [] else plain(v)


def project(s: dict) -> dict:
    """The store's projection of one model state."""
    calls = _function(s["calls"])
    alive = _function(s["alive"])
    effects = _function(s["effects"])
    spent = _function(s["spent"])
    return {
        "calls": calls,
        "waits": _function(s["waits"]),
        "questions": _function(s["questions"]),
        "effects": {c: effects[c] for c in calls},
        "alive": {p: alive[p] for p in ("lead", "engine", *calls)},
        "spent": {c: spent[c] for c, call in calls.items() if call["root"] == c},
    }


def convert(states: list[dict]) -> list[dict]:
    """One behaviour's states as its trace lines."""
    out = []
    for step, s in enumerate(states):
        last = s["last"]
        args = plain(last["args"])
        out.append(
            {
                "step": step,
                "action": last["op"],
                "args": {} if last["op"] == "Init" else args,
                "state": project(s),
            }
        )
    if not out or out[0]["action"] != "Init":
        raise TlaError("a behaviour must start with Init")
    return out


def ndjson(lines: list[dict]) -> str:
    return "".join(json.dumps(line, separators=(",", ":")) + "\n" for line in lines)


def check_coverage(traces: list[list[dict]]) -> None:
    seen = set()
    for trace in traces:
        for line in trace[1:]:
            a, args = line["action"], line["args"]
            seen.add(a)
            if a == "Call":
                seen.add("Call/reattached" if args["reattached"] else "Call/new")
            if a == "Crash":
                seen.add("Crash/engine" if args["process"] == "engine" else "Crash/worker")
    wanted = {*ACTIONS, "Call/new", "Call/reattached", "Crash/engine", "Crash/worker"}
    missing = sorted(wanted - seen)
    if missing:
        raise TlaError(f"trace coverage: missing {', '.join(missing)}")


# ---- the jar


def sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _download(url: str, dest: Path) -> None:
    with urllib.request.urlopen(url, timeout=120) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f)


def fetch_jar(root: Path, download: Callable[[str, Path], None] = _download) -> Path:
    """`.cache/tla/tla2tools.jar`, downloaded once; refused unless its sha256 is the pinned one."""
    pinned = (Path(root) / "spec" / "tla2tools.jar.sha256").read_text().split()[0]
    jar = Path(root) / ".cache" / "tla" / "tla2tools.jar"
    if jar.exists():
        got = sha256(jar)
        if got != pinned:
            raise TlaError(f"{jar}: sha256 {got}, pinned {pinned}; remove it to fetch it again")
        return jar
    jar.parent.mkdir(parents=True, exist_ok=True)
    part = jar.with_suffix(".part")
    try:
        download(JAR_URL, part)
        got = sha256(part)
        if got != pinned:
            raise TlaError(f"{JAR_URL}: sha256 {got}, pinned {pinned}")
        part.replace(jar)
    finally:
        part.unlink(missing_ok=True)
    return jar


# ---- TLC


def cores() -> int:
    """The cores this process may run on (its affinity: `just omc gate run` leaves core 0 out)."""
    if hasattr(os, "sched_getaffinity"):
        return len(os.sched_getaffinity(0))
    return os.cpu_count() or 1


def _tlc(root: Path, args: list[str], workers: int) -> str:
    """TLC over args (paths relative to root, its working directory); its output, or TlaError."""
    meta = Path(root) / ".cache" / "tla" / "meta"
    shutil.rmtree(meta, ignore_errors=True)
    cmd = [
        "java",
        "-XX:+UseParallelGC",
        "-cp",
        ".cache/tla/tla2tools.jar",
        "tlc2.TLC",
        "-workers",
        str(workers),
        "-metadir",
        ".cache/tla/meta",
        *args,
    ]
    print("tla:", " ".join(cmd), file=sys.stderr, flush=True)
    try:
        p = subprocess.Popen(
            cmd, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
    except FileNotFoundError as e:
        raise TlaError("java not found: TLC needs Java 21 on PATH") from e
    out = []
    for line in p.stdout:  # TLC's progress lines keep the gate's silence watch fed
        out.append(line)
        if line.startswith(("Progress", "Finished", "Error", "Model checking")):
            print("tla:", line.rstrip(), file=sys.stderr, flush=True)
    code = p.wait()
    text = "".join(out)
    if code != 0 or re.search(r"^Error:", text, re.M):
        raise TlaError(f"TLC failed (exit {code}):\n" + text[-6000:])
    return text


def parse_tlc(out: str) -> dict:
    if "Model checking completed. No error has been found." not in out:
        raise TlaError("the check did not complete with no error")
    version = re.search(r"TLC2 Version (.+)", out)
    counts = re.search(r"([\d,]+) states generated, ([\d,]+) distinct states found", out)
    depth = re.search(r"The depth of the complete state graph search is (\d+)", out)
    if not (version and counts and depth):
        raise TlaError("TLC output without its version, state counts or depth")
    return {
        "tlc_version": version.group(1).strip(),
        "states_distinct": int(counts.group(2).replace(",", "")),
        "depth": int(depth.group(1)),
    }


def _check(root: Path, cfg: str) -> dict:
    # the liveness check's temporal properties once, at the end: TLC's periodic checks of a large
    # state space cost more than that one
    final = ["-lncheck", "final"] if cfg == "MCLive.cfg" else []
    out = _tlc(root, [*final, "-config", f"spec/{cfg}", "spec/MCCalls.tla"], max(1, cores() // 2))
    got = parse_tlc(out)
    print(
        f"tla: {cfg}: no error, {got['states_distinct']} distinct states, depth {got['depth']}",
        file=sys.stderr,
    )
    return got


def traces(seed: int, count: int, root: Path | None = None) -> list[Path]:
    """TLC's simulation of Traces.cfg (seed, count behaviours, one worker), converted into
    tests/traces/NNN.ndjson."""
    root = Path(root or repo_root())
    sim = root / ".cache" / "tla" / "sim"
    shutil.rmtree(sim, ignore_errors=True)
    sim.mkdir(parents=True)
    _tlc(
        root,
        [
            "-simulate",
            f"file=.cache/tla/sim/t,num={count}",
            "-depth",
            str(DEPTH),
            "-seed",
            str(seed),
            "-config",
            "spec/Traces.cfg",
            "spec/MCCalls.tla",
        ],
        1,
    )
    dumps = sorted(sim.glob("t_*"), key=lambda p: [int(x) for x in p.name.split("_")[1:]])
    if len(dumps) != count:
        raise TlaError(f"{len(dumps)} behaviours dumped, expected {count}")
    converted = [convert(parse_dump(p.read_text())) for p in dumps]
    check_coverage(converted)
    out_dir = root / "tests" / "traces"
    out_dir.mkdir(parents=True, exist_ok=True)
    for p in out_dir.glob("*.ndjson"):
        p.unlink()
    written = []
    for i, t in enumerate(converted):
        path = out_dir / f"{i:03d}.ndjson"
        path.write_text(ndjson(t))
        written.append(path)
    return written


def report(root: Path, safety: dict, liveness: dict, written: list[Path]) -> dict:
    return {
        "tlc_version": safety["tlc_version"],
        "result": "no error",
        "checks": {
            "MCCalls.cfg": {k: safety[k] for k in ("states_distinct", "depth")},
            "MCLive.cfg": {k: liveness[k] for k in ("states_distinct", "depth")},
        },
        "simulation": {"config": "Traces.cfg", "seed": SEED, "behaviours": COUNT, "depth": DEPTH},
        "inputs_sha256": inputs_hash(root),
        "spec_sha256": {n: sha256(Path(root) / "spec" / n) for n in SPEC_FILES},
        "traces": [{"file": p.name, "sha256": sha256(p)} for p in written],
    }


def run(root: Path) -> None:
    """Every check, the traces and the report; TlaError on the first failure."""
    root = Path(root)
    fetch_jar(root)
    safety = _check(root, "MCCalls.cfg")
    liveness = _check(root, "MCLive.cfg")
    written = traces(SEED, COUNT, root)
    r = report(root, safety, liveness, written)
    (root / "spec" / "tlc-report.json").write_text(json.dumps(r, indent=2, sort_keys=True) + "\n")
    print(f"tla: {len(written)} traces, coverage complete, report written", file=sys.stderr)


# ---- the gate's step


def inputs_hash(root: Path) -> str:
    """The content hash of the model, its configurations, the jar's pin and this converter."""
    h = hashlib.sha256()
    for path in [*(Path(root) / "spec" / n for n in SPEC_FILES), Path(__file__)]:
        h.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def _committed(root: Path, digest: str) -> bool:
    """Whether spec/tlc-report.json is a passing run's over these inputs, its traces in place."""
    path = Path(root) / "spec" / "tlc-report.json"
    try:
        r = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    if not isinstance(r, dict) or r.get("inputs_sha256") != digest:
        return False
    out_dir = Path(root) / "tests" / "traces"
    listed = {t["file"]: t["sha256"] for t in r.get("traces", [])}
    present = {p.name: p for p in out_dir.glob("*.ndjson")}
    return set(listed) == set(present) and all(sha256(present[n]) == h for n, h in listed.items())


def check(
    root: Path | None = None, *, run: Callable[[Path], None] = run, force: bool = False
) -> int:
    """`run`, skipped (unless force) when the committed report is a run's over the same inputs and
    its traces are in place; the exit code."""
    root = Path(root or repo_root())
    if not force and _committed(root, inputs_hash(root)):
        print(
            "tla: the model, its configurations and the converter are unchanged; TLC skipped",
            file=sys.stderr,
        )
        return 0
    try:
        run(root)
    except TlaError as e:
        print(f"tla: {e}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["check"]:
        return check()
    if argv == ["run"]:
        return check(force=True)
    print("usage: python -m clankerswarm.tla check|run", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
