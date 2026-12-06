"""The e2e runner (record §10.6, §10.7), adapted from omc v2's `tests/e2e/run.py`.

    python tests/e2e/run.py [--list] [-n N] [--tag container|live|slow] [--ratchet] [<id>…]
    python tests/e2e/run.py --prune                      # remove every cse2e container

Scenarios are the `test_<ID>_<slug>` methods of the `unittest` classes in `scenarios/test_*.py`;
a class's `TIER` is `container` or `live`, `SLOW = True` tags it `slow` (run only when selected
by id or `--tag slow`: `just e2e-slow`). Ids match case-insensitively; with neither ids nor a tag
every scenario but the slow ones runs.

The container scenarios run N at once (default four), each in its own container; then the live
ones, one at a time, under the run's cap of `LIVE_CAP_USD`: each live scenario's tree budget is
its share of what the cap leaves (`report.live_share`), and once the cap is spent the rest are
SKIP. Each result's verdict follows the FLAKY rule (`report.verdict`, against the scenario's
previous run under `.cache/e2e/`); `<artifacts>/<run-id>/summary.json` holds every result.

Exit: with `--ratchet` (the `verify` gate), 1 when a scenario `tests/e2e/baseline.json` holds
`passed` went back, else 0, and the baseline is written with every `open` scenario that passed;
without it, 0 when every selected scenario's verdict is PASS. 2 for a bad selection.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import time
import traceback
import unittest
from pathlib import Path
from typing import NamedTuple

EH = Path(__file__).resolve().parent
if str(EH) not in sys.path:
    sys.path.insert(0, str(EH))
from harness import report  # noqa: E402

TIERS = ("container", "live")
TAGS = (*TIERS, "slow")
LIVE_CAP_USD = 3.0
LIVE_BUDGET_ENV = "CSE2E_LIVE_BUDGET"


class SelectionError(Exception):
    """An unknown or duplicate id, or a bad tier."""


class Entry(NamedTuple):
    id: str
    tier: str
    slow: bool
    doc: str
    cls: type
    method: str


def discover(directory: Path | None = None) -> list[Entry]:
    """Every scenario of the `test_*.py` modules in `directory`, sorted by id."""
    directory = Path(directory or EH / "scenarios")
    found: dict[str, Entry] = {}
    for path in sorted(directory.glob("test_*.py")):
        module_name = f"cse2e_scenarios_{path.stem}"
        module = sys.modules.get(module_name)
        if module is None:
            spec = importlib.util.spec_from_file_location(module_name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            spec.loader.exec_module(module)
        for cls in vars(module).values():
            if not (
                isinstance(cls, type)
                and issubclass(cls, unittest.TestCase)
                and cls.__module__ == module_name
            ):
                continue
            for method in sorted(m for m in dir(cls) if m.startswith("test_")):
                sid = report.scenario_id(method)
                if sid is None:
                    raise SelectionError(
                        f"{path.name}: {cls.__name__}.{method} is not test_<ID>_<slug>"
                    )
                tier = getattr(cls, "TIER", None)
                if tier not in TIERS:
                    raise SelectionError(f"{sid}: TIER {tier!r} is not one of {TIERS}")
                if sid in found:
                    raise SelectionError(f"{sid} is defined twice")
                doc = (getattr(cls, method).__doc__ or "").strip().splitlines()
                found[sid] = Entry(
                    sid,
                    tier,
                    bool(getattr(cls, "SLOW", False)),
                    doc[0].strip() if doc else "",
                    cls,
                    method,
                )
    return [found[k] for k in sorted(found, key=report.sort_key)]


def select(entries: list[Entry], ids=(), tag: str | None = None) -> list[Entry]:
    by_id = {e.id: e for e in entries}
    wanted = {i.upper() for i in ids}
    unknown = sorted(wanted - set(by_id))
    if unknown:
        raise SelectionError(
            f"unknown scenario id {', '.join(unknown)} (known: {', '.join(by_id) or 'none'})"
        )
    chosen = [e for e in entries if e.id in wanted] if wanted else list(entries)
    if tag == "slow":
        return [e for e in chosen if e.slow]
    if not wanted:
        chosen = [e for e in chosen if not e.slow]
    return [e for e in chosen if tag is None or e.tier == tag]


def run_one(entry: Entry, run: str, root: Path, *, budget: float | None = None) -> dict:
    """One scenario in its own unittest runner; its result dict, written as result.json."""
    folder = report.scenario_dir(entry.id, run, root)
    start = time.monotonic()
    log = io.StringIO()
    if budget is not None:
        os.environ[LIVE_BUDGET_ENV] = f"{budget:.4f}"
    try:
        res = unittest.TextTestRunner(stream=log, verbosity=2).run(entry.cls(entry.method))
        if res.failures:
            result = "FAIL"
        elif res.errors:
            result = "ERROR"
        elif res.skipped:
            result = report.SKIP
        else:
            result = report.PASS
    except Exception:  # the runner itself broke
        traceback.print_exc(file=log)
        result = "ERROR"
    finally:
        os.environ.pop(LIVE_BUDGET_ENV, None)
    report.write_redacted(folder / "unittest.log", log.getvalue())
    status = folder / "status.txt"
    if status.is_file() and status.read_text(encoding="utf-8").startswith("TIMEOUT"):
        result = "TIMEOUT"
    data = {
        "id": entry.id,
        "tier": entry.tier,
        "slow": entry.slow,
        "result": result,
        "seconds": round(time.monotonic() - start, 1),
        "tokens": report.tokens(folder),
        "cost_usd": round(report.read_cost(folder), 4),
        "attempts": 1,
    }
    report.write_redacted(folder / "result.json", json.dumps(data, indent=2) + "\n")
    return data


def skipped(entry: Entry, why: str) -> dict:
    return {
        "id": entry.id,
        "tier": entry.tier,
        "slow": entry.slow,
        "result": report.SKIP,
        "seconds": 0.0,
        "tokens": None,
        "cost_usd": 0.0,
        "attempts": 0,
        "why": why,
    }


def prune() -> int:
    names = subprocess.run(
        ["docker", "ps", "-a", "--filter", "label=cse2e", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout.split()
    if names:
        subprocess.run(["docker", "rm", "-f", *names], capture_output=True, check=True, timeout=300)
    print(f"{len(names)} cse2e container(s) removed")
    return 0


def execute(selected: list[Entry], n: int, *, ratchet: bool) -> int:
    from harness import container

    run = report.new_run_id()
    os.environ["CSE2E_RUN_ID"] = run
    root = report.artifacts_root()
    tag = container.ensure_image()
    os.environ["CSE2E_IMAGE"] = tag
    print(f"run {run}  image {tag}", flush=True)
    started, t0 = time.time(), time.monotonic()
    boxed = [e for e in selected if e.tier == "container"]
    live = [e for e in selected if e.tier == "live"]
    results: dict[str, dict] = {}
    pool = concurrent.futures.ThreadPoolExecutor(n)
    try:
        for r in pool.map(lambda e: run_one(e, run, root), boxed):
            results[r["id"]] = r
            print(f"{r['id']}: {r['result']}", flush=True)
        pool.shutdown()
        spent = 0.0
        for k, entry in enumerate(live):
            share = report.live_share(LIVE_CAP_USD, spent=spent, left=len(live) - k)
            if share <= 0:
                r = skipped(entry, f"the live cap of ${LIVE_CAP_USD:.2f} is spent")
            else:
                r = run_one(entry, run, root, budget=None if entry.slow else share)
                if not entry.slow:
                    spent += r["cost_usd"]
            results[r["id"]] = r
            print(f"{r['id']}: {r['result']} (${r['cost_usd']:.2f})", flush=True)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
        if shutil.which("docker"):
            container.remove_all(run)
    ordered = [results[e.id] for e in selected if e.id in results]
    shown = report.apply_verdicts(ordered, report.previous_results(root, run), root, run)
    path = report.write_summary(
        root, run, shown, image=tag, started=started, seconds=round(time.monotonic() - t0, 1)
    )
    print(report.table(shown))
    print(f"summary {path}")
    if not ratchet:
        return 0 if all(r["result"] == report.PASS for r in shown) else 1
    back, after = report.ratchet(report.load_baseline(report.BASELINE), shown)
    report.save_baseline(report.BASELINE, after)
    for sid in back:
        print(
            f"ratchet: {sid} was passed and is now "
            f"{next(r['result'] for r in shown if r['id'] == sid)}",
            file=sys.stderr,
        )
    return 1 if back else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="run.py", description="Run the e2e scenarios.")
    parser.add_argument("--list", action="store_true", help="print the selection")
    parser.add_argument("-n", type=int, default=4, help="container scenarios run at once")
    parser.add_argument("--tag", choices=TAGS)
    parser.add_argument(
        "--ratchet",
        action="store_true",
        help="gate on tests/e2e/baseline.json and advance it (verify)",
    )
    parser.add_argument("--prune", action="store_true", help="remove every cse2e container")
    parser.add_argument("ids", nargs="*", metavar="id")
    args = parser.parse_args(argv)
    if args.prune:
        return prune()
    if args.n < 1:
        parser.error("-n must be at least 1")
    try:
        selected = select(discover(), args.ids, args.tag)
    except SelectionError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.list:
        for e in selected:
            print(f"{e.id:4} {e.tier:9} {'slow' if e.slow else '-':4} {e.doc}".rstrip())
        return 0
    if not selected:
        print("error: the selection is empty", file=sys.stderr)
        return 2
    try:
        return execute(selected, args.n, ratchet=args.ratchet)
    except KeyboardInterrupt:
        print("interrupted; containers of this run removed", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
