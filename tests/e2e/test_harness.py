"""The e2e harness (record §10.6, §10.7), without Docker or a model: the image tag, the login
copy, the redaction, the ratchet, the FLAKY rule and the footprint check.

What it does not prove: that the image builds, that a container starts or that Claude runs on
the copied login (the container and live tiers do, in `verify`).
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest
from harness import auth, container, owner, report

FAR = int((time.time() + 6 * 3600) * 1000)


# --- the image tag ---------------------------------------------------------------------------


def _inputs(tmp_path: Path) -> list[Path]:
    files = []
    for name, text in (
        ("versions.env", "CLAUDE_VERSION=2.1.332\n"),
        ("Dockerfile", "FROM scratch\n"),
        ("entrypoint.sh", 'exec "$@"\n'),
    ):
        path = tmp_path / name
        path.write_text(text)
        files.append(path)
    return files


def test_image_tag_hashes_versions_and_dockerfile(tmp_path):
    files = _inputs(tmp_path)
    tag = container.compute_tag(files, root=tmp_path)
    assert tag.startswith("clankerswarm-e2e:")
    assert len(tag.split(":", 1)[1]) == 12
    assert container.compute_tag(files, root=tmp_path) == tag

    (tmp_path / "versions.env").write_text("CLAUDE_VERSION=2.1.333\n")
    bumped = container.compute_tag(files, root=tmp_path)
    assert bumped != tag

    (tmp_path / "Dockerfile").write_text("FROM scratch\nRUN true\n")
    assert container.compute_tag(files, root=tmp_path) not in (tag, bumped)


def test_image_inputs_are_the_pins_and_the_dockerfile():
    names = {path.name for path in container.hashed_files()}
    assert {"versions.env", "Dockerfile", "entrypoint.sh", "pyproject.toml", "uv.lock"} <= names
    pins = container.versions()
    assert {
        "CLAUDE_VERSION",
        "UV_VERSION",
        "PYTHON_VERSION",
        "HERDR_VERSION",
        "GIT_VERSION",
    } <= set(pins)


# --- the login copy --------------------------------------------------------------------------


def _home(tmp_path: Path, expires: int = FAR) -> Path:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / ".credentials.json").write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "sk-ant-oat01-ACCESS-abcdefgh",
                    "refreshToken": "sk-ant-ort01-REFRESH-abcdefgh",
                    "expiresAt": expires,
                    "scopes": ["user:inference"],
                },
                "mcpOAuth": {"other": {"accessToken": "mcp-token-abcdefgh"}},
            }
        )
    )
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "hasCompletedOnboarding": False,
                "oauthAccount": {
                    "accountUuid": "acct-1234",
                    "emailAddress": "owner@example.invalid",
                },
                "projects": {"/home/owner/secret": {"history": ["x"]}},
                "mcpServers": {"s": {"command": "x"}},
            }
        )
    )
    return home


def test_auth_copy_holds_the_access_token_onboarding_and_account_only(tmp_path):
    with auth.prepare(home=str(_home(tmp_path))) as creds:
        folder = Path(creds.path)
        credentials = json.loads((folder / auth.CREDENTIALS).read_text())
        config = json.loads((folder / auth.CONFIG).read_text())
        assert set(credentials) == {"claudeAiOauth"}
        assert credentials["claudeAiOauth"]["accessToken"] == "sk-ant-oat01-ACCESS-abcdefgh"
        assert "refreshToken" not in credentials["claudeAiOauth"]
        assert set(config) == {"hasCompletedOnboarding", "oauthAccount"}
        assert config["hasCompletedOnboarding"] is True
        for path in folder.rglob("*"):
            if path.is_file():
                text = path.read_text()
                assert "REFRESH" not in text
                assert "mcp-token" not in text and "secret" not in text
    assert not Path(creds.root).exists()


def test_auth_without_a_login_refused(tmp_path):
    home = tmp_path / "empty"
    home.mkdir()
    with pytest.raises(auth.AuthMissing):
        auth.prepare(home=str(home))


def test_auth_too_short_refused_without_touching_the_host(tmp_path, monkeypatch):
    """Record §10.7: nothing of the harness writes the host's ~/.claude, so a short token is
    never refreshed here (no host `claude` run); the owner is told to refresh it and rerun."""
    ran = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: ran.append(a))
    home = _home(tmp_path, expires=int((time.time() + 120) * 1000))
    before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    with pytest.raises(auth.AuthExpiring) as caught:
        auth.prepare(home=str(home))
    assert ran == []
    assert not hasattr(auth, "refresh")
    assert {p: p.read_bytes() for p in home.rglob("*") if p.is_file()} == before
    message = str(caught.value)
    assert "sk-ant" not in message
    assert "refresh it yourself" in message and "rerun" in message


# --- the redaction ---------------------------------------------------------------------------


def test_redaction_of_tokens_and_account_ids():
    text = "\n".join(
        [
            "Authorization: Bearer abcdefghijklmnop",
            "key sk-ant-oat01-SECRETSECRET here",
            json.dumps(
                {
                    "accessToken": "tok-123456789",
                    "accountUuid": "acct-uuid-1",
                    "organizationUuid": "org-uuid-1",
                    "emailAddress": "a@b.c",
                    "keep": "kept",
                }
            ),
            "accountUuid=acct-uuid-2",
            "literal LITERAL-SECRET-1 here",
        ]
    )
    out = report.redact(text, secrets=["LITERAL-SECRET-1"])
    for secret in (
        "abcdefghijklmnop",
        "SECRETSECRET",
        "tok-123456789",
        "acct-uuid-1",
        "org-uuid-1",
        "a@b.c",
        "acct-uuid-2",
        "LITERAL-SECRET-1",
    ):
        assert secret not in out
    assert '"keep": "kept"' in out
    assert len(out.splitlines()) == len(text.splitlines())


# --- the ratchet -----------------------------------------------------------------------------


def test_ratchet_passed_that_goes_back_fails_and_open_that_passes_is_written_passed():
    baseline = {"C1": "passed", "C2": "open", "C3": "open", "L1": "passed"}
    results = [
        {"id": "C1", "result": "FAIL"},
        {"id": "C2", "result": "PASS"},
        {"id": "C3", "result": "FAIL"},
        {"id": "L1", "result": "PASS"},
        {"id": "C9", "result": "PASS"},
    ]
    back, after = report.ratchet(baseline, results)
    assert back == ["C1"]
    assert after == {"C1": "passed", "C2": "passed", "C3": "open", "L1": "passed", "C9": "passed"}


def test_ratchet_unconfirmed_and_flaky_neither_promote_nor_go_back():
    baseline = {"L1": "open", "L2": "passed"}
    results = [{"id": "L1", "result": report.UNCONFIRMED}, {"id": "L2", "result": report.FLAKY}]
    back, after = report.ratchet(baseline, results)
    assert back == []
    assert after == baseline


def test_baseline_file_round_trip(tmp_path):
    path = tmp_path / "baseline.json"
    report.save_baseline(path, {"L1": "open", "C1": "passed"})
    assert report.load_baseline(path) == {"C1": "passed", "L1": "open"}
    assert path.read_text().endswith("\n")
    with pytest.raises(ValueError):
        report.save_baseline(path, {"C1": "green"})


def test_committed_baseline_names_every_scenario():
    import run

    ids = {entry.id for entry in run.discover()}
    baseline = report.load_baseline(report.BASELINE)
    assert ids == set(baseline)


# --- the FLAKY rule --------------------------------------------------------------------------


def test_live_green_only_after_two_consecutive_passes():
    assert report.verdict("live", report.PASS, report.PASS) == report.PASS
    assert report.verdict("live", report.PASS, None) == report.UNCONFIRMED
    assert report.verdict("live", report.PASS, report.UNCONFIRMED) == report.PASS
    assert report.verdict("live", "FAIL", report.PASS) == "FAIL"


def test_live_fail_then_pass_is_flaky():
    assert report.verdict("live", report.PASS, "FAIL") == report.FLAKY
    assert report.verdict("live", report.PASS, "TIMEOUT") == report.FLAKY


def test_container_tier_never_flakes():
    assert report.verdict("container", report.PASS, "FAIL") == report.PASS
    assert report.verdict("container", report.PASS, None) == report.PASS


def test_flaky_keeps_both_runs_transcripts(tmp_path):
    first = report.scenario_dir("L2", "run-1", tmp_path)
    (first / "claude-projects").mkdir()
    (first / "claude-projects" / "s.jsonl").write_text("{}\n")
    report.write_summary(
        tmp_path,
        "run-1",
        [{"id": "L2", "tier": "live", "raw": "FAIL", "result": "FAIL"}],
        image="i",
        started=1.0,
        seconds=1.0,
    )
    second = report.scenario_dir("L2", "run-2", tmp_path)
    (second / "claude-projects").mkdir()

    previous = report.previous_results(tmp_path, "run-2")
    assert previous == {"L2": ("FAIL", "run-1")}
    results = report.apply_verdicts(
        [{"id": "L2", "tier": "live", "result": report.PASS}], previous, tmp_path, "run-2"
    )
    assert results[0]["result"] == report.FLAKY
    assert results[0]["raw"] == report.PASS
    assert results[0]["kept"] == [str(first), str(second)]
    assert (first / "claude-projects" / "s.jsonl").is_file()


def test_previous_results_take_the_raw_result_of_the_latest_run(tmp_path):
    for run, started, raw in (("a", 1.0, "PASS"), ("b", 2.0, "FAIL")):
        report.write_summary(
            tmp_path,
            run,
            [{"id": "L1", "raw": raw, "result": raw}],
            image="i",
            started=started,
            seconds=1.0,
        )
    assert report.previous_results(tmp_path, "c") == {"L1": ("FAIL", "b")}


# --- the footprint check ---------------------------------------------------------------------


def test_footprint_outside_the_store_and_the_work_tree_is_a_violation():
    changed = [
        "/v2/.cache/pytest/x/swarm.sqlite",
        "/v2/src/clankerswarm/__pycache__/cli.cpython-312.pyc",
        "/work/project/.cache/clankerswarm/swarm.sqlite",
        "/work/project/.cache/other/file",
        "/work/project/README",
        "/home/tester/.bashrc",
        "/tmp/stray",
    ]
    assert container.footprint(changed, work_tree="/v2", project="/work/project") == [
        "/home/tester/.bashrc",
        "/tmp/stray",
        "/work/project/.cache/other/file",
        "/work/project/README",
    ]


def test_footprint_check_fails_the_scenario():
    class Stub:
        def __init__(self, listed):
            self.listed = listed

        def changed_files(self):
            return self.listed

    container.check_footprint(Stub(["/v2/a", "/work/project/.cache/clankerswarm/b"]))
    with pytest.raises(AssertionError, match="/home/tester/x"):
        container.check_footprint(Stub(["/v2/a", "/home/tester/x"]))


def test_footprint_prefix_is_a_path_not_a_string():
    assert container.footprint(["/v2-other/x"], work_tree="/v2", project="/work/project") == [
        "/v2-other/x"
    ]


# --- the runner and the owner ----------------------------------------------------------------


def test_runner_discovers_every_scenario_with_its_tier():
    import run

    found = {entry.id: entry for entry in run.discover()}
    assert {f"C{n}" for n in range(1, 5)} <= set(found)
    assert {f"L{n}" for n in range(1, 6)} <= set(found)
    assert "S1" in found
    assert {found[f"C{n}"].tier for n in range(1, 5)} == {"container"}
    assert {found[f"L{n}"].tier for n in range(1, 6)} == {"live"}
    assert found["S1"].tier == "live" and found["S1"].slow
    for entry in found.values():
        assert "not prove" in entry.cls.__dict__[entry.method].__doc__


def test_runner_selects_by_id_and_tag():
    import run

    entries = run.discover()
    assert [e.id for e in run.select(entries, ["c1", "L2"])] == ["C1", "L2"]
    assert all(not e.slow for e in run.select(entries, tag="live"))
    assert [e.id for e in run.select(entries, tag="slow")] == ["S1"]
    with pytest.raises(run.SelectionError):
        run.select(entries, ["Z9"])


def test_live_budget_shares_the_cap():
    assert report.live_share(3.0, spent=0.0, left=3) == pytest.approx(1.0)
    assert report.live_share(3.0, spent=2.5, left=1) == pytest.approx(0.5)
    assert report.live_share(3.0, spent=3.2, left=2) == 0.0


def test_owner_persona_never_haiku():
    with pytest.raises(ValueError):
        owner.persona_command("policy", "message", model="claude-haiku-4")


def test_scripted_lead_picks_the_first_matching_reply():
    lead = owner.ScriptedLead([(r"colou?r", "blue"), (r".", "go on")])
    assert lead.pick({"text": "Which colour?", "options": []}) == "blue"
    assert lead.pick({"text": "anything", "options": []}) == "go on"
    with pytest.raises(owner.Unanswered):
        owner.ScriptedLead([(r"x", "y")]).pick({"text": "zzz", "options": []})
