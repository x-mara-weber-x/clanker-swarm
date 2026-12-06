#!/bin/sh
# The e2e image's entrypoint. When /creds is mounted (read-only, by the harness for live scenarios), install the
# owner's Claude login for user tester: only the claudeAiOauth block of the credential file, without its refresh
# token (so no container can rotate the host's, and no other service's token gets in), and a minimal
# ~/.claude.json (onboarding done, the account block). Without /creds it changes nothing; a malformed file fails it.
set -eu
if [ -d /creds ]; then
    mkdir -p "$HOME/.claude"
    python3 -I -c '
import json, os, sys
def write(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.chmod(path, 0o600)
def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        sys.exit(f"entrypoint: {path} is not a readable JSON object")
    return data
home = os.environ["HOME"]
src = "/creds/claude.credentials.json"
if os.path.exists(src):
    oauth = load(src).get("claudeAiOauth")
    if not isinstance(oauth, dict):
        sys.exit(f"entrypoint: {src} has no claudeAiOauth object")
    # Only the Claude OAuth block, without its refresh token: other sections (MCP tokens, device tokens) stay out
    write(os.path.join(home, ".claude", ".credentials.json"),
          {"claudeAiOauth": {k: v for k, v in oauth.items() if k != "refreshToken"}})
config = {"hasCompletedOnboarding": True}
if os.path.exists("/creds/claude.json"):
    account = load("/creds/claude.json").get("oauthAccount")
    if account is not None:
        config["oauthAccount"] = account
write(os.path.join(home, ".claude.json"), config)
'
fi
exec "$@"
