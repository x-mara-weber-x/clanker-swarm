"""The scripted agent: a stand-in for `claude` that follows a script instead of a model.

It records its argv, working directory, environment and first message, then follows the steps
of the script for its skill (the parent directory's name of `--append-system-prompt-file`) by
running the real `clankerswarm` verbs. It writes its transcript in Claude Code's JSONL shape
under `$CLAUDE_CONFIG_DIR/projects/<cwd>/<session>.jsonl`, each step it took recorded on its
assistant entry, so that `--resume` continues from the step after the last one recorded.

A turn ends after `await`, `ask`, `return` and `end` (and once the script is exhausted): it runs
the `Stop` hook command of its `--settings` with Claude's payload; a block's reason is its next
input, an allowed stop ends the process.

Environment:
- `SCRIPTED_AGENT_SCRIPT`: the script, JSON inline or a file's path:
  `{"<skill>": [{"call": skill, "inputs": {...}}, {"await": "all"|"any"},
  {"ask": text, "options": [...], "recommended": n}, {"effect": "start"|"done", "what": w},
  {"return": {...}}, {"crash": true}, {"stall": seconds}, {"end": true}]}`.
- `SCRIPTED_AGENT_LOG`: a JSONL file each launch and each verb run is appended to.
- `SCRIPTED_AGENT_CLANKERSWARM`: the `clankerswarm` command (shell words; default
  `clankerswarm`).
- `CLAUDE_CONFIG_DIR`: required, so that a test never writes into the home directory.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

VALUE_FLAGS = {
    "--session-id", "--resume", "--append-system-prompt-file", "--settings", "--model",
    "--permission-mode", "--output-format",
}
TURN_ENDS = ("await", "ask", "return", "end")
# Ends of a turn in a row with no step left before the agent gives up (a hook that never lets
# it stop).
MAX_IDLE_ENDS = 20
CLOSED = re.compile(r"Call (\d+) closed")
CRASH_EXIT = 17


def parse_argv(argv: list[str]) -> dict:
    """Claude's flags this agent reads, and the prompt (the last word not a flag's value)."""
    out: dict = {"prompt": None}
    i = 0
    while i < len(argv):
        word = argv[i]
        if word in VALUE_FLAGS and i + 1 < len(argv):
            out[word.lstrip("-").replace("-", "_")] = argv[i + 1]
            i += 2
            continue
        if not word.startswith("-"):
            out["prompt"] = word
        i += 1
    out["session"] = out.get("resume") or out.get("session_id")
    out["resume"] = "resume" in out
    return out


def transcript_path(cwd: Path, session: str) -> Path:
    base = Path(os.environ["CLAUDE_CONFIG_DIR"]).expanduser()
    project = re.sub(r"[^A-Za-z0-9]", "-", str(Path(cwd).absolute()))
    return base / "projects" / project / f"{session}.jsonl"


def load_script(skill: str) -> list[dict]:
    raw = os.environ.get("SCRIPTED_AGENT_SCRIPT", "{}")
    text = raw if raw.lstrip().startswith("{") else Path(raw).read_text()
    return list(json.loads(text).get(skill) or [])


class Agent:
    def __init__(self, argv: list[str], cwd: Path) -> None:
        self.argv = argv
        self.cwd = cwd
        self.flags = parse_argv(argv)
        self.session = self.flags["session"] or str(uuid.uuid4())
        prompt_file = self.flags.get("append_system_prompt_file")
        self.skill = Path(prompt_file).parent.name if prompt_file else ""
        self.steps = load_script(self.skill)
        self.transcript = transcript_path(cwd, self.session)
        self.called: list[int] = []
        self.closed: set[int] = set()
        self.next_step = 0
        self.parent_uuid: str | None = None
        self.command = shlex.split(os.environ.get("SCRIPTED_AGENT_CLANKERSWARM", "clankerswarm"))
        self.env = {**os.environ, "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": self.session}

    # --- the records ------------------------------------------------------------------------

    def _log(self, entry: dict) -> None:
        path = os.environ.get("SCRIPTED_AGENT_LOG")
        if path:
            with open(path, "a") as handle:
                handle.write(json.dumps({"session": self.session, **entry}) + "\n")

    def _entry(self, kind: str, content, **extra) -> None:
        entry_uuid = str(uuid.uuid4())
        entry = {
            "type": kind,
            "uuid": entry_uuid,
            "parentUuid": self.parent_uuid,
            "sessionId": self.session,
            "cwd": str(self.cwd),
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "message": {"role": kind, "content": content},
            **extra,
        }
        self.parent_uuid = entry_uuid
        self.transcript.parent.mkdir(parents=True, exist_ok=True)
        with open(self.transcript, "a") as handle:
            handle.write(json.dumps(entry) + "\n")

    def _user(self, text: str) -> None:
        self.closed.update(int(n) for n in CLOSED.findall(text))
        self._entry("user", text)

    def _assistant(self, text: str, step: int | None = None, result=None) -> None:
        extra = {} if step is None else {"scriptedStep": step, "scriptedResult": result}
        self._entry("assistant", [{"type": "text", "text": text}], **extra)

    def _replay(self) -> None:
        """On `--resume`: the steps taken, the calls made and the outcomes seen so far."""
        if not self.transcript.is_file():
            return
        for line in self.transcript.read_text().splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            self.parent_uuid = entry.get("uuid") or self.parent_uuid
            if entry.get("type") == "user" and isinstance(entry["message"]["content"], str):
                self.closed.update(int(n) for n in CLOSED.findall(entry["message"]["content"]))
            step = entry.get("scriptedStep")
            if step is None:
                continue
            self.next_step = max(self.next_step, step + 1)
            result = entry.get("scriptedResult")
            if isinstance(result, dict) and "call" in result:
                self.called.append(int(result["call"]))

    # --- the verbs and the hook -------------------------------------------------------------

    def _verb(self, *args: str) -> dict:
        # A verb and its log line are one: the engine closes a call's tab (SIGTERM) as soon as
        # its `return` commits, so SIGTERM waits until the line is written (the verb itself
        # runs with it unblocked).
        old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        try:
            proc = subprocess.run(
                [*self.command, *args], cwd=self.cwd, env=self.env, capture_output=True,
                text=True,
                preexec_fn=lambda: signal.pthread_sigmask(signal.SIG_SETMASK, old_mask),
            )
            self._log({"verb": list(args), "exit": proc.returncode, "stdout": proc.stdout,
                       "stderr": proc.stderr})
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
        try:
            data = json.loads(proc.stdout) if proc.stdout.strip() else {}
        except ValueError:
            data = {}
        return {"exit": proc.returncode, **(data if isinstance(data, dict) else {})}

    def _stop_command(self) -> str | None:
        settings = self.flags.get("settings")
        if not settings:
            return None
        hooks = json.loads(Path(settings).read_text()).get("hooks", {})
        for group in hooks.get("Stop") or []:
            for hook in group.get("hooks") or []:
                if hook.get("type") == "command":
                    return hook["command"]
        return None

    def _end_turn(self, stop_hook_active: bool) -> str | None:
        """Run the Stop hook: its block reason, or None when the stop is allowed."""
        command = self._stop_command()
        if command is None:
            return None
        payload = {
            "session_id": self.session,
            "transcript_path": str(self.transcript),
            "cwd": str(self.cwd),
            "hook_event_name": "Stop",
            "stop_hook_active": stop_hook_active,
        }
        proc = subprocess.run(
            command, shell=True, cwd=self.cwd, env=self.env, input=json.dumps(payload),
            capture_output=True, text=True,
        )
        self._log({"hook": "Stop", "exit": proc.returncode, "stdout": proc.stdout})
        try:
            out = json.loads(proc.stdout) if proc.stdout.strip() else {}
        except ValueError:
            out = {}
        if isinstance(out, dict) and out.get("decision") == "block":
            return str(out.get("reason") or "")
        return None

    def _step(self, n: int, step: dict) -> dict | None:
        if "call" in step:
            args = ["call", step["call"], "--json"]
            for name, value in (step.get("inputs") or {}).items():
                args += ["--input", f"{name}={value}"]
            for ref in step.get("context") or []:
                args += ["--context", ref]
            result = self._verb(*args)
            if "call" in result:
                self.called.append(int(result["call"]))
            return result
        if "await" in step:
            open_ids = [c for c in self.called if c not in self.closed]
            if not open_ids:
                return {"skipped": True}
            mode = ["--any"] if step["await"] == "any" else []
            return self._verb("await", *map(str, open_ids), *mode, "--json")
        if "ask" in step:
            args = ["ask", step["ask"], "--json"]
            for option in step.get("options") or []:
                args += ["--option", option]
            if step.get("recommended") is not None:
                args += ["--recommended", str(step["recommended"])]
            return self._verb(*args)
        if "effect" in step:
            return self._verb("effect", step["effect"], step["what"], "--json")
        if "return" in step:
            return self._verb("return", json.dumps(step["return"]), "--json")
        if "stall" in step:
            time.sleep(float(step["stall"]))
            return {"stalled": step["stall"]}
        return {}

    def run(self) -> int:
        self._log({"launch": self.argv, "cwd": str(self.cwd), "skill": self.skill,
                   "resume": self.flags["resume"], "prompt": self.flags["prompt"],
                   "env": {k: v for k, v in os.environ.items()
                           if k.startswith(("CLANKERSWARM_", "OTEL_", "CLAUDE_CODE_"))}})
        if self.flags["resume"]:
            self._replay()
        self._user(self.flags["prompt"] or "")
        stop_hook_active = False
        idle_ends = 0
        while True:
            n = self.next_step
            if n < len(self.steps):
                step = self.steps[n]
                kind = next(iter(step), "end")
                self.next_step = n + 1
                if kind == "crash":
                    self._assistant(f"step {n}: crash", n, {"crash": True})
                    sys.stdout.flush()
                    os._exit(CRASH_EXIT)
                result = self._step(n, step)
                self._assistant(f"step {n}: {kind}", n, result)
                if kind not in TURN_ENDS:
                    continue
            else:
                idle_ends += 1
                if idle_ends > MAX_IDLE_ENDS:
                    return 1
                self._assistant("Nothing left to do.")
            reason = self._end_turn(stop_hook_active)
            if reason is None:
                return 0
            self._user(reason)
            stop_hook_active = True


def main(argv: list[str]) -> int:
    if not os.environ.get("CLAUDE_CONFIG_DIR"):
        print("scripted agent: CLAUDE_CONFIG_DIR is not set", file=sys.stderr)
        return 2
    return Agent(argv, Path.cwd()).run()
