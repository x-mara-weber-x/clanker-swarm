"""The TLC traces bind the model to the code (record §10.4): each `tests/traces/*.ndjson`,
its actions played against the real store, CLI verbs, Stop hook, engine and bounds, matches the
store's projection after every step.

What it does not prove: real processes and herdr (the workers are the scripted agent's verbs
run in-process, the host a fake), and what the model leaves out (the 80 % question, the idle and
open-calls rules, the hand-off note).
"""

import json
from pathlib import Path

import pytest
from chaos.run import TraceReplayer

TRACES = sorted((Path(__file__).parent / "traces").glob("*.ndjson"))


def test_traces_are_there():
    assert len(TRACES) >= 20


@pytest.mark.parametrize("path", TRACES, ids=lambda p: p.name)
def test_every_tlc_trace_matches_the_store(path, tmp_path):
    lines = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    with TraceReplayer(tmp_path) as replayer:
        for line in lines:
            replayer.apply(line["action"], line["args"])
            assert replayer.project() == line["state"], (
                f"{path.name} step {line['step']} ({line['action']} {line['args']})"
            )
