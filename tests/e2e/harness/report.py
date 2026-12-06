"""Run ids, artifact folders, redaction, run summaries, the FLAKY rule and the ratchet (record
§10.6, §10.7), adapted from omc v2's `tests/e2e/harness/report.py`.

Artifacts of a run live in `<root>/<run-id>/<scenario-id>/`, the root being `.cache/e2e/` of this
checkout (or $CSE2E_ARTIFACTS); each run writes `<root>/<run-id>/summary.json`. Everything copied
out of a container passes `redact()` first. Run folders are never pruned by the harness: a FLAKY
result names the earlier run's folder beside its own, and both stay.

**Verdicts.** A scenario's raw result is PASS, FAIL, ERROR, TIMEOUT or SKIP. A container (or t0)
scenario's verdict is its raw result: it never flakes, a flaky one is a bug. A live scenario is
green (PASS) only after two consecutive passes: a pass after a pass is PASS, a pass after a
non-pass is FLAKY, a pass with no earlier run is UNCONFIRMED; a non-pass is itself.

**The ratchet.** `tests/e2e/baseline.json` holds each scenario id's last result, `passed` or
`open`. A `passed` id whose verdict is FAIL, ERROR or TIMEOUT went back: the gate fails. An `open`
id (or one the baseline does not name yet) whose verdict is PASS is written `passed`. FLAKY,
UNCONFIRMED and SKIP change nothing.
"""

from __future__ import annotations

import json
import os
import re
import secrets as _secrets
import threading
import time
from pathlib import Path

EH = Path(__file__).resolve().parents[1]
REPO = EH.parents[1]
BASELINE = EH / "baseline.json"
PASS = "PASS"
FLAKY = "FLAKY"
UNCONFIRMED = "UNCONFIRMED"
SKIP = "SKIP"
RESULTS = (PASS, "FAIL", "ERROR", "TIMEOUT", SKIP)
RED = ("FAIL", "ERROR", "TIMEOUT")
STATES = ("passed", "open")
MASK = "[REDACTED]"
LIVE_TIERS = ("live",)


class UsageLimit(Exception):
    """A `claude` turn refused for the account's usage limit: the scenario did not run, so the
    result is ERROR, never a FAIL of the product."""


_SCENARIO_METHOD = re.compile(r"^test_([A-Za-z]\d+[A-Za-z]?)_")
_run_lock = threading.Lock()
_run_id = None
_secrets_lock = threading.Lock()
_known_secrets: set[str] = set()

# Secret-shaped strings, and the values of keys that hold a token or the account's identity. A
# key's value is replaced in JSON (`"key": "v"`), in JSON escaped inside a JSON string
# (`\"key\": \"v\"`) and in `key: v` / `key=v`.
_SK = re.compile(r"(?<![A-Za-z0-9_-])sk-(?:ant-)?[A-Za-z0-9_-]{8,}")
_BEARER = re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/=-]{8,}")
_KEYS = (
    "accessToken",
    "refreshToken",
    "emailAddress",
    "displayName",
    "organizationName",
    "accountUuid",
    "organizationUuid",
    "userID",
)
_KEY = r"(?<![A-Za-z0-9_])(?:" + "|".join(_KEYS) + ")"
_KEY_QUOTED = re.compile("(" + _KEY + r"""\\?["']\s*:\s*\\?")([^"\\]*)""")
_KEY_BARE = re.compile("(" + _KEY + r"""\s*[:=]\s*)([^"'\\\s,}]+)""")


def scenario_id(method_name: str) -> str | None:
    """The scenario id of a `test_<ID>_<slug>` method name, upper-cased, else None."""
    m = _SCENARIO_METHOD.match(method_name)
    return m.group(1).upper() if m else None


def new_run_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + _secrets.token_hex(3)


def run_id() -> str:
    """This process's run id: $CSE2E_RUN_ID (set by run.py), else one made on the first call."""
    global _run_id
    env = os.environ.get("CSE2E_RUN_ID")
    if env:
        return env
    with _run_lock:
        if _run_id is None:
            _run_id = new_run_id()
        return _run_id


def artifacts_root() -> Path:
    return Path(os.environ.get("CSE2E_ARTIFACTS") or REPO / ".cache" / "e2e")


def scenario_dir(sid: str, run: str | None = None, root: Path | str | None = None) -> Path:
    """`<root>/<run>/<sid>/`, created."""
    path = Path(root or artifacts_root()) / (run or run_id()) / sid
    path.mkdir(parents=True, exist_ok=True)
    return path


def add_secrets(values) -> None:
    """Redact these literals (4 characters or more) in everything this process writes from now."""
    with _secrets_lock:
        _known_secrets.update(v for v in values if isinstance(v, str) and len(v) >= 4)


def redact(text: str, secrets=()) -> str:
    """`text` with `sk-…` strings, `Bearer …` tokens, the values of the token and account keys
    (`_KEYS`) and every literal in `secrets` or given to `add_secrets` replaced by [REDACTED]; the
    line structure and the JSON around a replaced value stay intact."""
    with _secrets_lock:
        literals = set(_known_secrets)
    literals.update(s for s in secrets if s and len(s) >= 4)
    for literal in sorted(literals, key=len, reverse=True):
        text = text.replace(literal, MASK)
    text = _SK.sub(MASK, text)
    text = _BEARER.sub(lambda m: m.group(1) + MASK, text)
    text = _KEY_QUOTED.sub(lambda m: m.group(1) + MASK, text)
    return _KEY_BARE.sub(lambda m: m.group(1) + MASK, text)


def write_redacted(path: Path | str, text: str) -> None:
    """Write `redact(text)` to `path`: how the harness writes every file of the artifacts."""
    with open(path, "w", encoding="utf-8", errors="surrogateescape") as f:
        f.write(redact(text))


def tokens(folder: Path | str) -> int | None:
    """Input + output tokens of every `*.jsonl` transcript under `folder`, or None without any."""
    from harness.transcript import Transcript

    folder = Path(folder)
    if not folder.is_dir() or not any(folder.rglob("*.jsonl")):
        return None
    return Transcript.load([folder]).tokens


def record_cost(folder: Path | str, usd: float) -> None:
    """Add `usd` to the scenario's `cost.json` (what its trees and turns spent)."""
    path = Path(folder) / "cost.json"
    total = read_cost(folder) + float(usd)
    path.write_text(json.dumps({"cost_usd": round(total, 4)}) + "\n")


def read_cost(folder: Path | str) -> float:
    try:
        return float(json.loads((Path(folder) / "cost.json").read_text())["cost_usd"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0


def live_share(cap: float, *, spent: float, left: int) -> float:
    """The budget of the next live scenario: what the run's cap leaves, shared by the `left`
    live scenarios still to run; 0 once the cap is spent."""
    remaining = cap - spent
    if remaining <= 0 or left <= 0:
        return 0.0
    return remaining / left


# --- verdicts, the FLAKY rule ----------------------------------------------------------------


def verdict(tier: str, now: str, previous: str | None) -> str:
    """A scenario's verdict from its raw result `now` and its previous run's raw result."""
    if now != PASS or tier not in LIVE_TIERS:
        return now
    if previous is None:
        return UNCONFIRMED
    if previous in (PASS, UNCONFIRMED):
        return PASS
    if previous in RED:
        return FLAKY
    return UNCONFIRMED  # a SKIP before: no pass to confirm this one


def previous_results(root: Path | str, current_run: str) -> dict[str, tuple[str, str]]:
    """id -> (raw result, run id) of each scenario's latest run before `current_run`, from the
    summaries under `root`."""
    root = Path(root)
    summaries = []
    for path in root.glob("*/summary.json") if root.is_dir() else ():
        if path.parent.name == current_run:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            summaries.append(data)
    found: dict[str, tuple[str, str]] = {}
    for data in sorted(summaries, key=lambda d: d.get("started") or 0):
        for r in data.get("results") or ():
            raw = r.get("raw") or r.get("result")
            if raw and raw != SKIP:
                found[r["id"]] = (raw, data.get("run_id") or "")
    return found


def apply_verdicts(results: list[dict], previous: dict, root: Path | str, run: str) -> list[dict]:
    """Each result's raw result kept as `raw`, its `result` the verdict; a FLAKY one names
    `kept`: the earlier run's scenario folder and this run's, both left in place."""
    out = []
    for r in results:
        raw = r.get("raw") or r["result"]
        before = previous.get(r["id"])
        shown = verdict(r.get("tier", ""), raw, before[0] if before else None)
        item = {**r, "raw": raw, "result": shown}
        if shown == FLAKY:
            item["kept"] = [
                str(Path(root) / before[1] / r["id"]),
                str(Path(root) / run / r["id"]),
            ]
        out.append(item)
    return out


def write_summary(root, run, results, *, image, started, seconds) -> Path:
    """Write `<root>/<run>/summary.json` (each result: id, tier, raw, result, seconds, tokens,
    cost_usd, attempts); its path."""
    path = Path(root) / run / "summary.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "run_id": run,
        "image": image,
        "started": started,
        "seconds": seconds,
        "results": list(results),
    }
    tmp = path.with_suffix(".json.tmp")
    write_redacted(tmp, json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)
    return path


def table(results: list[dict]) -> str:
    rows = [("id", "result", "seconds", "tokens", "cost")]
    for r in results:
        rows.append(
            (
                r["id"],
                r["result"]
                + (f" (raw {r['raw']})" if r.get("raw") not in (None, r["result"]) else ""),
                f"{r.get('seconds', 0):.1f}",
                "-" if r.get("tokens") is None else str(r["tokens"]),
                "-" if not r.get("cost_usd") else f"${r['cost_usd']:.2f}",
            )
        )
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return "\n".join(
        "  ".join(cell.ljust(w) for cell, w in zip(row, widths, strict=True)).rstrip()
        for row in rows
    )


# --- the ratchet -----------------------------------------------------------------------------


def load_baseline(path: Path | str = BASELINE) -> dict[str, str]:
    path = Path(path)
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or any(v not in STATES for v in data.values()):
        raise ValueError(f"{path}: not an object of `passed` / `open`")
    return dict(data)


def save_baseline(path: Path | str, baseline: dict[str, str]) -> None:
    bad = {k: v for k, v in baseline.items() if v not in STATES}
    if bad:
        raise ValueError(f"baseline states must be passed or open: {bad}")
    ordered = dict(sorted(baseline.items(), key=lambda kv: sort_key(kv[0])))
    Path(path).write_text(json.dumps(ordered, indent=2) + "\n", encoding="utf-8")


def sort_key(sid: str):
    """Letter, number, then a method letter (`C2` < `C10`)."""
    number = sid[1:].rstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    return sid[0], int(number or 0), sid[1 + len(number) :]


def ratchet(baseline: dict[str, str], results: list[dict]) -> tuple[list[str], dict[str, str]]:
    """(the ids that went back, the baseline after this run)."""
    after = dict(baseline)
    back = []
    for r in results:
        sid, shown = r["id"], r["result"]
        state = baseline.get(sid, "open")
        if state == "passed" and shown in RED:
            back.append(sid)
        elif shown == PASS:
            after[sid] = "passed"
        else:
            after.setdefault(sid, "open")
    return back, after
