"""The provider registry and environment detection."""

from __future__ import annotations

from collections.abc import Mapping

from clankerswarm.providers.base import Detected, Provider, ProviderError
from clankerswarm.providers.claude import ClaudeProvider

__all__ = ["Detected", "Provider", "ProviderError", "detect_any", "get_provider"]

_PROVIDERS: dict[str, Provider] = {"claude": ClaudeProvider()}


def get_provider(name: str) -> Provider:
    try:
        return _PROVIDERS[name]
    except KeyError:
        raise ProviderError(f"provider {name} not supported yet") from None


def _detect_codex(env: Mapping[str, str]) -> Detected | None:
    """Codex, best effort from its environment; it is recognized, never launched."""
    if not any(key.startswith("CODEX_") for key in env):
        return None
    return Detected("codex", env.get("CODEX_SESSION_ID") or None, env.get("CODEX_VERSION") or None)


def detect_any(env: Mapping[str, str]) -> Detected:
    for provider in _PROVIDERS.values():
        found = provider.detect(env)
        if found is not None:
            return found
    return _detect_codex(env) or Detected("unknown", None, None)
