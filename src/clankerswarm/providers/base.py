"""The provider interface: one module per agent CLI behind it."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


class ProviderError(Exception):
    """A provider that is unknown or not supported yet."""


@dataclass(frozen=True)
class Detected:
    """What the environment says about the provider a command runs under."""

    provider: str
    session_id: str | None
    version: str | None


class Provider(Protocol):
    name: str
    herdr_kind: str

    def detect(self, env: Mapping[str, str]) -> Detected | None: ...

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
    ) -> list[str]: ...

    def hook_settings(self, command: str) -> dict: ...

    def call_hook_settings(self, command: str) -> dict: ...

    def session_exists(self, cwd: Path, session_id: str) -> bool: ...

    def one_shot(self, model: str, prompt: str, timeout: float) -> str: ...
