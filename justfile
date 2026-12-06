import 'omc/omc.just'

# The call protocol's TLA+ model (spec/Calls.tla): tla2tools.jar (v1.7.4) fetched once into .cache/tla and checked,
# TLC exhaustive on MCCalls.cfg and the liveness check on MCLive.cfg, then the traces (simulation, fixed seed) into
# tests/traces/*.ndjson with spec/tlc-report.json, every time it is run; `check` runs it only when the model, its
# configurations or the converter changed (needs Java 21 and, once, the network)
tla-check:
    uv run python -m clankerswarm.tla run

# The chaos runs (record §10.3): `just chaos run [--seeds 50] [--first 0]` plays the protocol scenario under seeded
# faults, each trace into .cache/chaos/traces/ (red: an invariant broke); `just chaos replay <trace.json>` runs a
# trace's seed and faults again, exact or red. A fixed red trace is kept in tests/chaos/traces/ (replayed by `check`)
chaos *args:
    uv run python tests/chaos/run.py {{args}}

# Built only when missing, from tests/e2e/Dockerfile and the pins of tests/e2e/versions.env
# The e2e image `clankerswarm-e2e:<hash>` (record §10.7); prints its tag
e2e-image:
    uv run python tests/e2e/harness/container.py build

# `just e2e [C1 L2 …]` runs the scenarios named (all but the slow ones without ids), each in a fresh
# container, the live ones under a $3 cap per run; artifacts and summary.json in .cache/e2e/<run-id>/.
# `verify` runs it with --ratchet (tests/e2e/baseline.json)
# The container and live e2e tiers (record §10.1)
e2e *ids:
    uv run python tests/e2e/run.py {{ids}}

# The live slow tier, by hand: S1, the brainstorm on the testbed with a scripted owner
e2e-slow *ids:
    uv run python tests/e2e/run.py --tag slow {{ids}}
