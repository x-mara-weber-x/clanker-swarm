"""Claude Code."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path

from clankerswarm.providers.base import Detected

TITLE_OFF = {"CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1"}


class ClaudeProvider:
    name = "claude"
    herdr_kind = "claude"

    def detect(self, env: Mapping[str, str]) -> Detected | None:
        version = env.get("AI_AGENT") or None
        if env.get("CLAUDECODE") != "1" and not (version or "").startswith("claude-code"):
            return None
        return Detected(self.name, env.get("CLAUDE_CODE_SESSION_ID") or None, version)

    def launch_args(
        self,
        *,
        role_file: Path,
        settings_file: Path,
        session_id: str,
        resume: bool,
        model: str | None,
        permission_mode: str | None,
        first_prompt: str | None,
        effort: str | None = None,
    ) -> list[str]:
        """Claude's argv after the executable (herdr's `agent start --kind claude -- <these>`)."""
        args = ["--resume", session_id] if resume else ["--session-id", session_id]
        args += ["--append-system-prompt-file", str(role_file), "--settings", str(settings_file)]
        if model:
            args += ["--model", model]
        if effort:
            args += ["--effort", effort]
        if permission_mode:
            args += ["--permission-mode", permission_mode]
        if first_prompt:
            args.append(first_prompt)
        return args

    def hook_settings(self, command: str) -> dict:
        """The `--settings` file's content: the Stop hook and the `AskUserQuestion` denial."""
        return {
            "hooks": {
                "Stop": [
                    {
                        "hooks": [
                            {"type": "command", "command": f"{command} hook stop", "timeout": 3600}
                        ]
                    }
                ],
                "PreToolUse": [
                    {
                        "matcher": "AskUserQuestion",
                        "hooks": [{"type": "command", "command": f"{command} hook ask"}],
                    }
                ],
            }
        }

    def call_hook_settings(self, command: str) -> dict:
        """A call worker's `--settings`: the Stop hook holds its wait, SessionStart tells it where
        its call stands, PreCompact keeps its hand-off note, and `AskUserQuestion` is denied."""

        def hook(verb: str, **extra) -> list[dict]:
            return [{"hooks": [{"type": "command", "command": f"{command} hook {verb}", **extra}]}]

        return {
            "hooks": {
                "Stop": hook("call-stop", timeout=3600),
                "SessionStart": hook("call-start"),
                "PreCompact": hook("call-compact"),
                "PreToolUse": [{"matcher": "AskUserQuestion", **hook("ask")[0]}],
            }
        }

    def session_exists(self, cwd: Path, session_id: str) -> bool:
        """The session's transcript exists: `<config dir>/projects/<cwd, each non-alphanumeric
        character a `-`>/<session id>.jsonl`, the config dir `$CLAUDE_CONFIG_DIR` when set,
        else `~/.claude`. A session never started (or quit before its first message) has
        none, and `--resume` of it fails."""
        project = re.sub(r"[^A-Za-z0-9]", "-", str(Path(cwd).absolute()))
        config = os.environ.get("CLAUDE_CONFIG_DIR")
        base = Path(config).expanduser() if config else Path.home() / ".claude"
        return (base / "projects" / project / f"{session_id}.jsonl").is_file()

    def one_shot(self, model: str, prompt: str, timeout: float) -> str:
        """One `claude -p` answer, its terminal title off (the caller's tab keeps its own)."""
        result = subprocess.run(
            ["claude", "-p", "--model", model, "--no-session-persistence", prompt],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env={**os.environ, **TITLE_OFF},
            timeout=timeout,
            check=True,
        )
        return result.stdout
