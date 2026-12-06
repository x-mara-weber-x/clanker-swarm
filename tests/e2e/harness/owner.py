"""The scripted lead and the scripted owner (record §10.2), adapted from omc v2's
`tests/e2e/harness/owner.py`.

**The scripted lead** (the live tier) stands in for the owner's session as the lead of a call
tree: a script of `(pattern, reply)` pairs. It makes the root calls with the real verbs
(`clankerswarm call … --lead lead-e2e`), then drives `clankerswarm await --timeout` and answers
each question its tree puts with the reply of the first pattern its text matches; a question no
pattern matches raises `Unanswered`. Every exchange goes to `<artifacts>/conversation.md`.

    lead = ScriptedLead([(r"colou?r", "blue")])
    root = lead.call(c, "relay", {"word": "kestrel"}, budget=0.5)
    done = lead.drive(c, [root], timeout=600)   # {call id: outcome}

**The scripted owner** (the live slow tier) drives a multi-turn conversation with the lead's
skill (`/clankerswarm:brainstorm`): each final of the lead answered from a script of
`(regex, reply)` pairs, else from a persona (one `claude -p` call: Sonnet, no tools, no session
saved, outside the project), and the session resumed with it, until a final matches `done_re`. A
final neither answers raises `Unanswered`.

Verdicts rest on the store, files, exit codes and parsed transcripts, never on a reply's wording
and never on a judge model: the persona only keeps the conversation going.
"""

from __future__ import annotations

import json
import re
import shlex
import time
from typing import NamedTuple

from harness import report
from harness.container import LEAD, PROJECT, ContainerError
from harness.transcript import Transcript

TURN_TIMEOUT = 1800
TURN_LIMIT = 150
PERSONA_MODEL = "sonnet"
PERSONA_CWD = "/tmp"
PERSONA_TIMEOUT = 300
ISOLATION = ("--setting-sources", "project", "--disable-slash-commands")
ASK = "Reply as the owner, one short message: the reply only, no preamble."
PLUGIN_DIR = "/v2/plugin"
AWAIT_SLICE = 30
_SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class Unanswered(AssertionError):
    """A question or a final the script does not answer (nor the persona)."""


def _refuse_haiku(model: str) -> None:
    if "haiku" in model.lower():
        raise ValueError(f"model {model!r}: the e2e suite never uses a Haiku-class model")


def _json_object(out: str) -> dict:
    """The JSON object the CLI printed (its last line that is one), else {}."""
    for line in reversed(out.strip().splitlines()):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return {}


def _log(c, heading: str, body: str) -> None:
    with open(c.artifacts / "conversation.md", "a", encoding="utf-8") as f:
        f.write(report.redact(f"## {heading}\n\n{body}\n\n"))


def clankerswarm(c, *args: str, timeout: int = 120, check: bool = True) -> dict:
    """A `clankerswarm <args> --json` run in the project; its JSON object."""
    r = c.exec(["clankerswarm", *args, "--json"], check=check, timeout=timeout)
    return _json_object(r.out)


# --- the scripted lead -----------------------------------------------------------------------


class ScriptedLead:
    def __init__(self, replies, *, lead: str = LEAD):
        self.replies = [(re.compile(p, re.IGNORECASE | re.DOTALL), text) for p, text in replies]
        self.lead = lead
        self.questions: list[dict] = []

    def pick(self, question: dict) -> str:
        for pattern, text in self.replies:
            if pattern.search(question.get("text") or ""):
                return text
        raise Unanswered(
            f"the scripted lead has no reply to question {question.get('id')}: "
            f"{(question.get('text') or '')[:400]}"
        )

    def call(self, c, skill: str, inputs: dict, *, budget: float | None = None) -> int:
        args = ["call", skill, "--lead", self.lead]
        for key, value in inputs.items():
            args += ["--input", f"{key}={value}"]
        if budget is not None:
            args += ["--budget", f"{budget:.4f}"]
        out = clankerswarm(c, *args)
        _log(c, f"lead calls {skill}", json.dumps({"inputs": inputs, "budget": budget, **out}))
        return int(out["call"])

    def drive(self, c, roots: list[int], *, timeout: float = 600) -> dict[int, dict]:
        """Await `roots`, answering every question of the lead's trees, until each root is
        closed; {root: outcome}. AssertionError past `timeout` seconds."""
        deadline = time.monotonic() + timeout
        answered: set[int] = set()
        while True:
            rows = c.query(
                f"SELECT id, outcome FROM calls WHERE status = 'closed' AND id IN "
                f"({','.join('?' * len(roots))})",
                roots,
            )
            if len(rows) == len(roots):
                return {r["id"]: json.loads(r["outcome"]) for r in rows}
            if time.monotonic() >= deadline:
                raise AssertionError(f"roots {roots}: {len(rows)} closed after {timeout} s")
            got = clankerswarm(
                c,
                "await",
                *map(str, roots),
                "--lead",
                self.lead,
                "--timeout",
                str(AWAIT_SLICE),
                timeout=AWAIT_SLICE + 60,
            )
            for question in got.get("questions") or ():
                if question["id"] in answered or "answer" in question:
                    continue
                reply = self.pick(question)
                clankerswarm(c, "answer", str(question["id"]), reply, "--lead", self.lead)
                answered.add(question["id"])
                self.questions.append({**question, "reply": reply})
                _log(
                    c,
                    f"question {question['id']} ({question.get('kind')})",
                    f"{question['text']}\n\noptions: {question.get('options')}\n\nlead: {reply}",
                )


# --- the scripted owner ----------------------------------------------------------------------


class Turn(NamedTuple):
    code: int
    final: str
    session_id: str
    transcript: Transcript
    data: dict


def turn_command(prompt: str, *, model: str, max_turns: int, resume: str | None) -> str:
    _refuse_haiku(model)
    argv = [
        "claude",
        "-p",
        "--model",
        model,
        "--output-format",
        "json",
        "--max-turns",
        str(max_turns),
        "--permission-mode",
        "auto",
        "--plugin-dir",
        PLUGIN_DIR,
    ]
    if resume:
        argv += ["--resume", resume]
    argv += ["--", prompt]
    return f"exec {shlex.join(argv)} < /dev/null"


def claude_turn(
    c,
    prompt: str,
    *,
    model: str = "sonnet",
    max_turns: int = TURN_LIMIT,
    resume: str | None = None,
    timeout: int = TURN_TIMEOUT,
) -> Turn:
    """One headless turn of the lead in the project; its Turn, the session's transcript copied
    to `<artifacts>/turns/<n>/`. Raises report.UsageLimit when the account's limit refused it."""
    n = getattr(c, "_cse2e_turns", 0) + 1
    c._cse2e_turns = n
    folder = c.artifacts / "turns" / str(n)
    folder.mkdir(parents=True, exist_ok=True)
    report.write_redacted(folder / "prompt.txt", prompt + "\n")
    try:
        r = c.exec(
            turn_command(prompt, model=model, max_turns=max_turns, resume=resume),
            check=False,
            timeout=timeout,
        )
    except ContainerError as e:
        raise ContainerError(
            f"claude turn {n} ({prompt[:80]!r}) in {c.name}: over {timeout} s", e.result
        ) from None
    report.write_redacted(folder / "claude.json", r.out)
    report.write_redacted(folder / "claude.err", r.err)
    data = _json_object(r.out)
    if data.get("api_error") == "usage_limit_reached" or data.get("api_error_status") == 429:
        raise report.UsageLimit(f"claude turn {n}: the usage limit was reached")
    sid = data.get("session_id") if isinstance(data.get("session_id"), str) else ""
    if not _SESSION_ID.fullmatch(sid or ""):
        raise AssertionError(
            f"claude turn {n} exited {r.code} without a session id:\n{report.redact(r.err[-2000:])}"
        )
    found = c.exec(
        ["find", "/home/tester/.claude/projects", "-name", f"{sid}.jsonl"], check=False
    ).out.split()
    for path in found:
        report.write_redacted(folder / f"{sid}.jsonl", c.get(path))
    transcript = Transcript.load([folder])
    final = data.get("result") if isinstance(data.get("result"), str) else transcript.final
    if isinstance(data.get("total_cost_usd"), (int, float)):
        report.record_cost(c.artifacts, data["total_cost_usd"])
    return Turn(r.code, final or "", sid, transcript, data)


class Conversation(NamedTuple):
    turns: list
    replies: list
    done: bool
    stopped: str

    @property
    def final(self) -> str:
        return self.turns[-1].final if self.turns else ""

    @property
    def transcript(self) -> Transcript:
        """Every turn's transcript files, the latest copy of each session (a resumed session
        appends to one file, so its latest turn holds all of it)."""
        latest = {}
        for turn in self.turns:
            latest[turn.session_id] = turn.transcript.files
        return Transcript.load([f for files in latest.values() for f in files])


class Owner:
    def __init__(self, script, persona: str | None = None, *, done_re: str):
        self.script = [(re.compile(p, re.IGNORECASE | re.DOTALL), reply) for p, reply in script]
        self.persona = persona
        self.done = re.compile(done_re, re.IGNORECASE | re.DOTALL)

    def pick(self, final: str):
        return next((("script", reply) for p, reply in self.script if p.search(final or "")), None)

    def run(
        self, c, first_prompt: str, *, model: str = "sonnet", max_turns: int = 40, **kwargs
    ) -> Conversation:
        turns, replies, prompt, resume = [], [], first_prompt, None
        while True:
            turn = claude_turn(c, prompt, model=model, resume=resume, **kwargs)
            turns.append(turn)
            _log(c, f"turn {len(turns)}", f"### owner\n\n{prompt}\n\n### lead\n\n{turn.final}")
            if turn.code != 0 or turn.data.get("is_error"):
                return Conversation(turns, replies, False, f"turn {len(turns)} exited {turn.code}")
            if self.done.search(turn.final):
                return Conversation(turns, replies, True, "done")
            if len(turns) >= max_turns:
                return Conversation(turns, replies, False, f"max_turns {max_turns}")
            picked = self.pick(turn.final)
            if picked is None and self.persona:
                text = persona_reply(c, self.persona, turn.final)
                picked = ("persona", text) if text.strip() else None
            if picked is None:
                raise Unanswered(
                    f"the owner has no answer to turn {len(turns)}; its end:\n{turn.final[-400:]}"
                )
            replies.append(picked)
            prompt, resume = picked[1], turn.session_id


def persona_command(persona: str, message: str, *, model: str = PERSONA_MODEL) -> str:
    """The persona's call: `claude -p` with no tools, no saved session and `ISOLATION`."""
    _refuse_haiku(model)
    prompt = (
        f"{persona}\n\nThe agent working for you wrote this message to you:\n\n"
        f"<message>\n{message}\n</message>\n\n{ASK}"
    )
    argv = [
        "claude",
        "-p",
        "--model",
        model,
        "--output-format",
        "json",
        "--tools",
        "",
        "--no-session-persistence",
        "--max-turns",
        "2",
        *ISOLATION,
        "--",
        prompt,
    ]
    return f"exec {shlex.join(argv)} < /dev/null"


def persona_reply(c, persona: str, message: str) -> str:
    k = getattr(c, "_cse2e_persona", 0) + 1
    c._cse2e_persona = k
    folder = c.artifacts / "owner" / str(k)
    folder.mkdir(parents=True, exist_ok=True)
    report.write_redacted(folder / "message.txt", message + "\n")
    r = c.exec(
        persona_command(persona, message), check=False, timeout=PERSONA_TIMEOUT, cwd=PERSONA_CWD
    )
    report.write_redacted(folder / "claude.json", r.out)
    data = _json_object(r.out)
    if isinstance(data.get("total_cost_usd"), (int, float)):
        report.record_cost(c.artifacts, data["total_cost_usd"])
    reply = (
        data.get("result")
        if isinstance(data.get("result"), str) and not data.get("is_error")
        else ""
    )
    report.write_redacted(folder / "reply.txt", reply + "\n")
    return reply.strip()


__all__ = [
    "PROJECT",
    "Conversation",
    "Owner",
    "ScriptedLead",
    "Turn",
    "Unanswered",
    "claude_turn",
    "clankerswarm",
    "persona_command",
    "persona_reply",
]
