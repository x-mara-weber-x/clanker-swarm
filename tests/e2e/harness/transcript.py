"""A Claude Code session transcript, parsed (omc v2's `tests/e2e/harness/transcript.py`): the tool
calls (main session and sub-agents), the main session's final text and the token count.

    t = Transcript.load([session_jsonl, session_dir])   # files, or folders searched for *.jsonl
    [c.tool for c in t.calls if not c.sidechain]; t.final; t.tokens

The format is Claude Code's: one JSON object per line; `assistant` lines carry `message.content`
blocks (`text`, `thinking`, `tool_use` {id, name, input}) and `message.usage`, one line per
content block, each with the whole message's usage; `user` lines carry the prompt (a str) or
`tool_result` blocks {tool_use_id, content: str | [blocks], is_error}. `isSidechain` is true in a
sub-agent's file (`<session-id>/subagents/agent-<id>.jsonl`). Every other line kind is ignored.
"""

import heapq
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from harness import report

_EARLIEST = datetime.min.replace(tzinfo=UTC)


class Call(NamedTuple):
    index: int  # position in `Transcript.calls`
    tool: str
    input: dict
    result: str  # the tool_result's text ('' when the session ended before the result)
    is_error: bool
    sidechain: bool  # made by a sub-agent
    timestamp: str  # the tool_use line's ISO timestamp
    message_id: str = ""  # the assistant message's id: calls made in parallel share it
    result_timestamp: str = ""  # the tool_result line's ISO timestamp ('' when there is no result)


class Text(NamedTuple):
    after: int  # the index in `Transcript.calls` of the last call before this text (-1: none)
    text: str  # one text block of a main-session assistant message


class Transcript:
    """`calls` ordered by file order within a file and by timestamp across files; `final` the
    last assistant text of the main session; `tokens` input + output tokens of every assistant
    message, each message once; `session_id` the main session's id (None without one);
    `skipped` the lines that are not a JSON object or whose message is not one; `files` the
    files read; `texts` every text block of the main session's assistant messages (`Text`)."""

    def __init__(self, calls, final, tokens, session_id, skipped, files, texts=()):
        self.calls = calls
        self.texts = list(texts)
        self.final = final
        self.tokens = tokens
        self.session_id = session_id
        self.skipped = skipped
        self.files = files

    @classmethod
    def load(cls, paths):
        """Parse the `*.jsonl` files named by `paths` (one path, or several; a folder stands
        for every `*.jsonl` under it, sorted)."""
        if isinstance(paths, (str, Path)):
            paths = [paths]
        files = []
        for p in map(Path, paths):
            found = sorted(p.rglob("*.jsonl")) if p.is_dir() else [p]
            files += [f for f in found if f not in files]
        skipped = 0
        usage = {}
        results = {}
        per_file = []
        file_texts = []  # (file number, the number of that file's calls before it, text)
        last_text = (
            None,
            "",
            "",
        )  # (time key, message id, text) of the main session's last assistant text
        session_id = None
        for number, path in enumerate(files):
            uses = []
            key = _EARLIEST  # a line without a parseable timestamp keeps the previous line's place
            for n, entry in enumerate(_lines(path)):
                if entry is None or not isinstance(entry, dict):
                    skipped += 1
                    continue
                kind = entry.get("type")
                if kind not in ("user", "assistant"):
                    continue
                message = entry.get("message")
                if not isinstance(message, dict):
                    skipped += 1
                    continue
                sidechain = bool(entry.get("isSidechain"))
                if not sidechain and session_id is None and entry.get("sessionId"):
                    session_id = entry["sessionId"]
                content = message.get("content")
                blocks = content if isinstance(content, list) else []
                stamp = str(entry.get("timestamp") or "")
                key = parse_time(stamp) or key
                if kind == "assistant":
                    u = message.get("usage")
                    if isinstance(u, dict):
                        usage[message.get("id") or f"{path}:{n}"] = _int(
                            u.get("input_tokens")
                        ) + _int(u.get("output_tokens"))
                    for b in blocks:
                        if not isinstance(b, dict):
                            continue
                        if b.get("type") == "tool_use":
                            uses.append(
                                (
                                    key,
                                    stamp,
                                    b.get("id"),
                                    str(b.get("name") or ""),
                                    b.get("input") if isinstance(b.get("input"), dict) else {},
                                    sidechain,
                                    str(message.get("id") or ""),
                                    number,
                                )
                            )
                        elif b.get("type") == "text" and not sidechain and b.get("text"):
                            file_texts.append((number, len(uses), b["text"]))
                            mid = message.get("id") or f"{path}:{n}"
                            if last_text[1] == mid:  # a further text block of the same message
                                last_text = (last_text[0], mid, last_text[2] + "\n" + b["text"])
                            elif last_text[0] is None or key >= last_text[0]:
                                last_text = (key, mid, b["text"])
                else:
                    for b in blocks:
                        if (
                            isinstance(b, dict)
                            and b.get("type") == "tool_result"
                            and b.get("tool_use_id")
                        ):
                            results[b["tool_use_id"]] = (
                                _text(b.get("content")),
                                bool(b.get("is_error")),
                                stamp,
                            )
            per_file.append(uses)
        merged = heapq.merge(*per_file, key=lambda u: u[0])  # each file keeps its own order
        calls = []
        placed = {}  # file number -> the global index of each of its calls, in its order
        for _, stamp, uid, tool, data, sidechain, mid, number in merged:
            result, is_error, result_stamp = results.get(uid, ("", False, ""))
            placed.setdefault(number, []).append(len(calls))
            calls.append(
                Call(len(calls), tool, data, result, is_error, sidechain, stamp, mid, result_stamp)
            )
        texts = [
            Text(placed[number][before - 1] if before else -1, text)
            for number, before, text in file_texts
        ]
        return cls(calls, last_text[2], sum(usage.values()), session_id, skipped, files, texts)

    def seconds(self, call):
        """The wall time of `call` in seconds, from its tool_use line to its tool_result line;
        None when either timestamp is missing or does not parse."""
        start, end = parse_time(call.timestamp), parse_time(call.result_timestamp)
        return (end - start).total_seconds() if start and end else None

    def redacted(self, text):
        """`text` with tokens, keys and the account's identity replaced (report.redact)."""
        return report.redact(text)


def parse_time(stamp):
    """An ISO timestamp (`Z` or an offset) as an aware datetime (naive ones taken as UTC)."""
    try:
        t = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _int(value):
    """A token count as an int; 0 for a missing or non-numeric value."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _lines(path):
    """Each line's JSON value, None for a line that does not parse; blank lines are left out."""
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                yield json.loads(line)
            except ValueError:
                yield None


def _text(content):
    """A tool_result's content as text: a str as is, a block list as its text blocks (a
    tool_reference as its tool name) joined by newlines."""
    if isinstance(content, str):
        return content
    parts = []
    for b in content if isinstance(content, list) else ():
        if isinstance(b, dict):
            if b.get("type") == "text":
                parts.append(str(b.get("text") or ""))
            elif b.get("type") == "tool_reference":
                parts.append(str(b.get("tool_name") or ""))
    return "\n".join(parts)
