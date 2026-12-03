from clankerswarm.bench import live

ID = "mwaskom__seaborn.7001ebe7.test_algorithms.1f0181c2.lv1"


def _event(kind: str, **fields) -> dict:
    base = {
        "event": kind, "item": None, "member": None, "status": None, "tokens": 0,
        "cost_usd": 0.0, "elapsed_s": 0, "reason": None,
    }
    return base | fields


def test_short_id() -> None:
    assert live.short_id(ID) == "test_algorithms"
    assert live.short_id("odd-id") == "odd-id"


def test_live_format_lines() -> None:
    short = live.short_id(ID)
    lines = [
        live.format(1, 3, short, {"event": "prepared", "elapsed_s": 41}),
        live.format(1, 3, short, _event(
            "item_claimed", item=2, member="coder-1", tokens=210_000, cost_usd=0.62,
            elapsed_s=200,
        )),
        live.format(1, 3, short, _event(
            "item_done", item=2, member="coder-1", tokens=1_200_000, cost_usd=3.1,
            elapsed_s=740,
        )),
        live.format(1, 3, short, _event(
            "end", reason="done", tokens=1_900_000, cost_usd=4.8, elapsed_s=1150,
        )),
        live.format(1, 3, short, {
            "event": "scored", "resolved": True, "f2p_pass_rate": 1.0, "p2p_pass": True,
            "capped": None,
        }),
    ]
    assert lines == [
        "[1/3] test_algorithms · prepared /testbed (41s)",
        "[1/3] test_algorithms · item 2 claimed by coder-1 · 210k tok · $0.62 · 3m",
        "[1/3] test_algorithms · item 2 done by coder-1 · 1.2M tok · $3.10 · 12m",
        "[1/3] test_algorithms · task done · 1.9M tok · $4.80 · 19m · scoring…",
        "[1/3] test_algorithms · RESOLVED (F2P 100%)",
    ]


def test_live_format_caps_and_failures() -> None:
    assert live.format(2, 3, "x", _event("end", reason="cost", tokens=900, cost_usd=15.2,
                                         elapsed_s=60)) == (
        "[2/3] x · cost cap reached · 900 tok · $15.20 · 1m · scoring…"
    )
    assert live.format(2, 3, "x", {
        "event": "scored", "resolved": False, "f2p_pass_rate": 0.4, "p2p_pass": False,
        "capped": "time",
    }) == "[2/3] x · not resolved (F2P 40%) · P2P failing · capped: time"
    assert live.format(2, 3, "x", {"event": "failed", "reason": "preparation failed"}) == (
        "[2/3] x · FAILED: preparation failed"
    )
    assert live.format(1, 1, "x", _event("heartbeat", tokens=12_345, cost_usd=0.1,
                                         elapsed_s=30)) == (
        "[1/1] x · working · 12k tok · $0.10 · 0m"
    )
