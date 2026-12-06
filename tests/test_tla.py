import hashlib
import json
import shutil
from pathlib import Path

import pytest

from clankerswarm import tla

REPO = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).parent / "fixtures" / "tlc_trace.txt"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def project(tmp_path: Path) -> Path:
    """A root holding a copy of the model's inputs."""
    root = tmp_path / "root"
    shutil.copytree(REPO / "spec", root / "spec", ignore=shutil.ignore_patterns("tlc-report.json"))
    return root


def test_jar_checksum_refuses_mismatch(tmp_path):
    root = tmp_path / "root"
    (root / "spec").mkdir(parents=True)
    (root / "spec" / "tla2tools.jar.sha256").write_text(sha(b"the pinned jar") + "\n")

    # a download whose bytes are not the pinned ones is refused, and no jar is left behind
    with pytest.raises(tla.TlaError, match="sha256"):
        tla.fetch_jar(root, download=lambda url, dest: dest.write_bytes(b"another jar"))
    assert not (root / ".cache" / "tla" / "tla2tools.jar").exists()

    # a jar already in the cache whose bytes are not the pinned ones is refused too
    jar = root / ".cache" / "tla" / "tla2tools.jar"
    jar.parent.mkdir(parents=True, exist_ok=True)
    jar.write_bytes(b"a tampered jar")
    with pytest.raises(tla.TlaError, match="sha256"):
        tla.fetch_jar(root, download=lambda url, dest: pytest.fail("no download expected"))

    # the pinned bytes pass
    jar.unlink()
    got = tla.fetch_jar(root, download=lambda url, dest: dest.write_bytes(b"the pinned jar"))
    assert got == jar and jar.read_bytes() == b"the pinned jar"


def test_conversion_of_a_tlc_trace():
    lines = tla.convert(tla.parse_dump(FIXTURE.read_text()))

    assert [line["step"] for line in lines] == list(range(len(lines)))
    assert lines[0]["action"] == "Init"
    assert lines[0]["state"]["calls"] == {}
    assert lines[1] == {
        "step": 1,
        "action": "Call",
        "args": {"caller": "lead", "key": "k1", "call": "w1", "reattached": False},
        "state": {
            "calls": {
                "w1": {
                    "status": "queued",
                    "parent": "lead",
                    "root": "w1",
                    "key": "k1",
                    "outcome": "none",
                    "restarts": 0,
                }
            },
            "waits": {},
            "questions": {},
            "effects": {"w1": {"state": "none"}},
            "alive": {"lead": True, "engine": True, "w1": False},
            "spent": {"w1": 0},
        },
    }
    # every line has the projection the store matches; a question is named by its call and its kind
    for line in lines:
        assert set(line) == {"step", "action", "args", "state"}
        assert set(line["state"]) == {"calls", "waits", "questions", "effects", "alive", "spent"}
    asked = [line for line in lines if line["action"] == "Ask"]
    assert asked, "the fixture holds an Ask"
    q = asked[0]["args"]["question"]
    assert q == asked[0]["args"]["call"] + "/ask"
    assert asked[0]["state"]["questions"][q]["answered"] is False
    assert asked[0]["state"]["waits"][asked[0]["args"]["call"]]["on"] == [q]
    # the lines are JSON as written
    assert json.loads(tla.ndjson(lines).splitlines()[1]) == lines[1]


def committed(root: Path, digest: str) -> None:
    """A committed report of a passing run over inputs hashing to digest, with its traces."""
    traces = root / "tests" / "traces"
    traces.mkdir(parents=True, exist_ok=True)
    (traces / "000.ndjson").write_text('{"step":0}\n')
    r = {
        "inputs_sha256": digest,
        "traces": [{"file": "000.ndjson", "sha256": tla.sha256(traces / "000.ndjson")}],
    }
    (root / "spec" / "tlc-report.json").write_text(json.dumps(r))


def test_skips_when_inputs_unchanged(tmp_path):
    root = project(tmp_path)
    runs = []

    def run(root):
        runs.append(root)
        committed(root, tla.inputs_hash(root))

    # no committed report: TLC runs
    assert tla.check(root, run=run) == 0
    assert runs == [root]

    # unchanged: TLC is not invoked, the committed report decides (a fresh checkout has no .cache)
    shutil.rmtree(root / ".cache", ignore_errors=True)
    assert tla.check(root, run=run) == 0
    assert runs == [root]

    # the model changed: it runs again
    model = root / "spec" / "Calls.tla"
    model.write_text(model.read_text() + "\n")
    assert tla.check(root, run=run) == 0
    assert runs == [root, root]


def test_runs_when_the_committed_traces_are_not_the_reported_ones(tmp_path):
    root = project(tmp_path)
    runs = []
    committed(root, tla.inputs_hash(root))
    (root / "tests" / "traces" / "000.ndjson").write_text("edited\n")
    assert tla.check(root, run=runs.append) == 0
    assert runs == [root]

    committed(root, tla.inputs_hash(root))
    (root / "tests" / "traces" / "001.ndjson").write_text("extra\n")
    assert tla.check(root, run=runs.append) == 0
    assert runs == [root, root]


def test_the_report_records_the_inputs_hash(tmp_path):
    root = project(tmp_path)
    got = {"tlc_version": "2.19", "states_distinct": 5, "depth": 3}
    r = tla.report(root, got, got, [])
    assert r["inputs_sha256"] == tla.inputs_hash(root)


def test_a_failed_run_is_not_skipped_next_time(tmp_path):
    root = project(tmp_path)
    runs = []

    def fails(root):
        runs.append(root)
        raise tla.TlaError("TLC found a violation")

    assert tla.check(root, run=fails) == 1
    assert tla.check(root, run=fails) == 1
    assert runs == [root, root]


def test_run_forces_tlc(tmp_path):
    root = project(tmp_path)
    runs = []
    committed(root, tla.inputs_hash(root))
    assert tla.check(root, run=runs.append, force=True) == 0
    assert runs == [root]


def test_liveness_is_checked_once_at_the_end(tmp_path, monkeypatch):
    # TLC's periodic temporal checks of a large state space cost more than the one at its end
    ran = {}
    out = (
        "TLC2 Version 2.19 of 08 August 2024 (rev: 5a47802)\n"
        "Model checking completed. No error has been found.\n"
        "10 states generated, 5 distinct states found, 0 states left on queue.\n"
        "The depth of the complete state graph search is 3.\n"
    )

    def tlc(root, args, workers):
        ran[args[args.index("-config") + 1]] = args
        return out

    monkeypatch.setattr(tla, "_tlc", tlc)
    tla._check(tmp_path, "MCCalls.cfg")
    tla._check(tmp_path, "MCLive.cfg")
    live = ran["spec/MCLive.cfg"]
    assert live[live.index("-lncheck") + 1] == "final"
    assert "-lncheck" not in ran["spec/MCCalls.cfg"]
