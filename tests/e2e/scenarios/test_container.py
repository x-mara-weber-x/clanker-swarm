"""The container tier (record §10.1): the t0 scenarios again, each in a fresh container of the
pinned image with no network, then the footprint check (nothing written outside the work tree
and the project's `.cache/clankerswarm/`)."""

from __future__ import annotations

import re

from harness import report
from harness.container import WORK_TREE, Scenario, check_footprint

PY = f"{WORK_TREE}/.venv/bin/python"
PYTEST_TIMEOUT = 900


class Protocol(Scenario):
    TIER = "container"

    def _run(self, c, argv, *, name):
        r = c.exec(
            argv,
            cwd=WORK_TREE,
            env={"TMPDIR": f"{WORK_TREE}/.cache/tmp"},
            timeout=PYTEST_TIMEOUT,
            check=False,
        )
        report.write_redacted(c.artifacts / f"{name}.log", r.out + "\n--- stderr\n" + r.err)
        self.assertEqual(r.code, 0, f"{name} exited {r.code}:\n{r.out[-4000:]}\n{r.err[-2000:]}")
        return r

    def _pytest(self, c, *files):
        return self._run(
            c,
            [
                PY,
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                "--basetemp",
                f"{WORK_TREE}/.cache/pytest",
                *files,
            ],
            name="pytest",
        )

    def test_C1_protocol_scenarios(self):
        """The call verbs, the engine, the hooks, the bounds and the scripted agent's real
        processes (the t0 protocol scenarios) pass in a fresh container, and write nothing
        outside the work tree and the store.

        What it does not prove: anything of a real Claude session or real herdr (the scripted
        agent and the fake herdr stand in), nor orderings the tests do not play."""
        with self.container() as c:
            self._pytest(
                c,
                "tests/test_calls.py",
                "tests/test_cli_calls.py",
                "tests/test_engine.py",
                "tests/test_callhooks.py",
                "tests/test_bounds.py",
                "tests/test_scripted_agent.py",
            )
            check_footprint(c)

    def test_C2_tlc_traces_replayed(self):
        """Every committed TLC trace (`tests/traces/*.ndjson`) replays against the real store,
        verbs, Stop hook and engine in a fresh container, every state matching.

        What it does not prove: that the model is right (TLC checks it, in `check`), nor the
        behaviours TLC's simulation did not draw."""
        with self.container() as c:
            self._pytest(c, "tests/test_trace_replay.py")
            check_footprint(c)

    def test_C3_one_chaos_seed_per_fault_kind(self):
        """One seeded chaos run per fault kind (seeds 0 to kinds - 1: `plan_for` gives seed s
        the kind s mod kinds) keeps the six invariants in a fresh container, every kind fired.

        What it does not prove: the seeds' other orderings (the TLA+ model covers orderings),
        nor faults of a real Claude session."""
        with self.container() as c:
            kinds = c.exec(
                [PY, "-c", "from clankerswarm import chaos; print('\\n'.join(chaos.FAULTS))"],
                cwd=WORK_TREE,
            ).out.split()
            self.assertTrue(kinds)
            r = self._run(
                c,
                [PY, "tests/chaos/run.py", "run", "--seeds", str(len(kinds)), "--first", "0"],
                name="chaos",
            )
            self.assertIn(f"{len(kinds)} runs, 0 red", r.out)
            fired = set(re.findall(r"([a-z_]+(?:\.[a-z_]+)+)#\d+", r.out))
            self.assertLessEqual(set(kinds), fired, f"kinds never fired: {set(kinds) - fired}")
            check_footprint(c)

    def test_C4_chaos_regressions_and_exact_replay(self):
        """The chaos suite (each fault kind's invariants, an exact replay, the kept regression
        traces of `tests/chaos/traces/`) passes in a fresh container.

        What it does not prove: real processes under the chaos schedule (its workers are the
        scripted agent's steps played in-process), nor seeds outside the suite's."""
        with self.container() as c:
            self._pytest(c, "tests/test_chaos.py")
            check_footprint(c)
