"""Parse `claude -p --output-format stream-json` output into normalized events.

Minimal teaching implementation of tutorial §2 / §7. One JSON object per line;
the shapes handled here are the ones a chat gateway actually consumes:

    {"type": "system", "subtype": "init", "session_id": "...", "tools": [...]}
    {"type": "assistant", "message": {"content": [{"type": "text", ...}, ...]}}
    {"type": "result", "subtype": "success", "result": "...", "session_id": "...",
     "usage": {...}}
    {"type": "result", "subtype": "error_max_turns" | ..., ...}

Design rules (tutorial §6.2, §7):
- Unknown event types are surfaced, never dropped silently and never fatal.
- Malformed input of ANY kind — bad JSON, oversize lines, well-formed JSON
  whose nested structure is not what this CLI version emits — is a protocol
  error -> fail closed: the caller must treat the turn as failed and
  invalidate the session id. parse_line() never raises.
- These shapes are a contract with a PINNED CLI version (the repo's examples
  were verified against the version recorded in examples/README.md), not a
  stable public API. Re-run the tests and the smoke after any CLI upgrade.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

# asyncio's default StreamReader line limit is 64 KiB. A tool result that
# round-trips an image as base64 blows through it (we hit this in
# production), so the subprocess reader must be created with a bigger limit.
# NOTE for callers: give the StreamReader MORE than this (see gateway.py) —
# if the reader's own limit is the smaller bound, oversize lines surface as
# a reader exception, not as a line this parser gets to reject.
MAX_LINE_BYTES = 8 * 1024 * 1024


@dataclass
class Event:
    """One normalized event. `kind` is the gateway-facing vocabulary."""

    kind: str  # init | text | tool_use | result | error | unknown
    data: dict[str, Any] = field(default_factory=dict)


def _protocol_error(reason: str) -> list[Event]:
    return [Event("error", {"error": "protocol", "reason": reason})]


def _str_or_none(value: Any) -> str | None:
    """Normalize identifier-ish fields: non-strings become None, never leak.

    A sid that isn't a string must not reach persistence (it would blow up
    the sqlite layer long after parsing); the gateway treats a missing sid
    as a failed turn, which is the correct fail-closed outcome.
    """
    return value if isinstance(value, str) and value else None


def _assistant_events(msg: Any) -> list[Event]:
    if not isinstance(msg, dict):
        return _protocol_error("assistant.message is not an object")
    content = msg.get("content")
    if content is None:
        return []
    if not isinstance(content, list):
        return _protocol_error("assistant.message.content is not a list")
    events: list[Event] = []
    for block in content:
        if not isinstance(block, dict):
            return _protocol_error("content block is not an object")
        btype = block.get("type")
        if btype == "text":
            text = block.get("text")
            if not isinstance(text, str):
                return _protocol_error("text block payload is not a string")
            if text == "":
                continue
            events.append(Event("text", {"text": text}))
        elif btype == "tool_use":
            events.append(
                Event(
                    "tool_use",
                    {"name": _str_or_none(block.get("name")), "id": _str_or_none(block.get("id"))},
                )
            )
    return events


def parse_line(raw: str | bytes) -> list[Event]:
    """Parse one stream-json line into zero or more events.

    Never raises on malformed input: every protocol problem comes back as
    Event("error", {"error": "protocol", ...}) so the caller can fail the
    turn instead of crashing the gateway.
    """
    if len(raw) > MAX_LINE_BYTES:  # applies to str and bytes alike
        return _protocol_error("line too long")
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    line = raw.strip()
    if not line:
        return []

    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return _protocol_error("bad json")
    if not isinstance(obj, dict):
        return _protocol_error("not an object")

    etype = obj.get("type")

    if etype == "system" and obj.get("subtype") == "init":
        tools = obj.get("tools")
        servers = obj.get("mcp_servers")
        return [
            Event(
                "init",
                {
                    "session_id": _str_or_none(obj.get("session_id")),
                    "tools": tools if isinstance(tools, list) else [],
                    "mcp_servers": servers if isinstance(servers, list) else [],
                },
            )
        ]

    if etype == "assistant":
        return _assistant_events(obj.get("message"))

    if etype == "result":
        subtype = _str_or_none(obj.get("subtype"))
        usage = obj.get("usage")
        common = {
            "session_id": _str_or_none(obj.get("session_id")),
            "usage": usage if isinstance(usage, dict) else {},
            "subtype": subtype,
        }
        if subtype == "success":
            text = obj.get("result")
            return [Event("result", {**common, "text": text if isinstance(text, str) else ""})]
        # Any non-success result is an error result: limit hit, refusal after
        # max turns, etc. The gateway maps ALL of them to "failed turn".
        detail = obj.get("result")
        return [
            Event(
                "error",
                {**common, "error": "result", "detail": detail if isinstance(detail, str) else None},
            )
        ]

    # Forward-compat: new CLI versions add event types. Surface, don't crash.
    return [Event("unknown", {"type": etype})]


class StreamParser:
    """Stateful convenience wrapper: feed lines, remember the session id."""

    def __init__(self) -> None:
        self.session_id: str | None = None
        self.saw_result = False

    def feed(self, raw: str | bytes) -> list[Event]:
        events = parse_line(raw)
        for ev in events:
            sid = ev.data.get("session_id")
            if sid:
                self.session_id = sid
            if ev.kind in ("result", "error") and ev.data.get("subtype") is not None:
                self.saw_result = True
        return events

    def finished_clean(self) -> bool:
        """True only if the stream produced a terminal result event.

        A process that exits without one (crash, kill, truncation) must be
        treated as a failed turn even when the exit code is 0.
        """
        return self.saw_result
