"""One conversation history, two backends: keeping `claude -p` sessions in step.

Teaching implementation of tutorial §6.4.

The confusing part of running an API line and a Claude Code line side by side
is that Claude Code keeps its own session (a transcript on disk that
`--resume <sid>` continues). The rule that makes the two interoperate:

    YOUR history store is the record of the conversation.
    A Claude Code session is a disposable copy of some prefix of it.

- API line: stateless. Every turn sends the whole history from the store
  (`to_api_messages`). It sees Claude Code turns as long as those turns were
  written to the same store.
- Claude Code line: before every turn, check what the stored session has
  seen against the store (`plan_turn`):

    in_sync    the session has seen exactly the current history
               -> --resume, send only the new message
    caught_up  the session saw a prefix that is still intact, and newer
               messages were added elsewhere (e.g. turns on the API line)
               -> --resume, send the missing messages as a replay + the new one
    rebuilt    the prefix it saw no longer matches (a message was edited or
               deleted, history was compacted, or we can't tell)
               -> new session, replay the whole history + the new one
    fresh      no session yet -> new session (replay history if there is any)

"What the session has seen" is a marker committed after each clean turn: the
number of stored messages it covers and a fingerprint of exactly those
messages (`sync_marker`). The fingerprint covers ids and texts, so an edit
anywhere in the covered prefix is caught, not just a change in length.

Replayed messages travel inside the user message as text. They land in the
Claude Code transcript once; the store keeps only the raw user text. That is
why the marker is computed from the store, never from what was sent.

What this sketch does NOT carry across lines: tool calls, thinking, images,
attachments. The store here holds text only; extend `Message` if your API
line needs to see more of what happened on the other side.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Sequence

Role = Literal["user", "assistant"]
Reason = Literal["fresh", "adopted", "in_sync", "caught_up", "rebuilt"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    role            TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    text            TEXT NOT NULL,
    source          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_by_conv ON messages (conversation_id, id);
"""

# Rough default; size it to your model's context and your summary strategy.
DEFAULT_REPLAY_MAX_CHARS = 60_000


@dataclass(frozen=True)
class Message:
    id: int
    role: Role
    text: str
    source: str  # which line produced it ("claude_code", "api", ...); informational


class HistoryStore:
    """The record of every conversation, shared by both backends."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        with self._connect() as db:
            db.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._db_path, timeout=5)

    def list(self, conversation_id: str) -> list[Message]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT id, role, text, source FROM messages "
                "WHERE conversation_id = ? ORDER BY id",
                (conversation_id,),
            ).fetchall()
        return [Message(*r) for r in rows]

    def append_exchange(
        self, conversation_id: str, user_text: str, assistant_text: str, source: str
    ) -> tuple[Message, Message]:
        """Write one finished turn (user + reply) atomically.

        Only finished turns go in: a failed turn leaves no trace, so the
        history always alternates user/assistant and stays valid input for
        the Messages API.
        """
        with self._connect() as db:
            u = db.execute(
                "INSERT INTO messages (conversation_id, role, text, source) "
                "VALUES (?, 'user', ?, ?)",
                (conversation_id, user_text, source),
            ).lastrowid
            a = db.execute(
                "INSERT INTO messages (conversation_id, role, text, source) "
                "VALUES (?, 'assistant', ?, ?)",
                (conversation_id, assistant_text, source),
            ).lastrowid
        return (
            Message(u, "user", user_text, source),
            Message(a, "assistant", assistant_text, source),
        )

    def edit(self, conversation_id: str, message_id: int, text: str) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE messages SET text = ? WHERE conversation_id = ? AND id = ?",
                (text, conversation_id, message_id),
            )

    def delete(self, conversation_id: str, message_id: int) -> None:
        with self._connect() as db:
            db.execute(
                "DELETE FROM messages WHERE conversation_id = ? AND id = ?",
                (conversation_id, message_id),
            )


def fingerprint(messages: Sequence[Message]) -> str:
    """Hash of exactly these messages: ids, roles and texts, in order."""
    payload = json.dumps(
        [[m.id, m.role, m.text] for m in messages], ensure_ascii=False
    ).encode()
    return hashlib.sha256(payload).hexdigest()


def sync_marker(messages: Sequence[Message]) -> tuple[int, str]:
    """What to commit next to the sid after a clean Claude Code turn."""
    return len(messages), fingerprint(messages)


def to_api_messages(messages: Sequence[Message]) -> list[dict[str, str]]:
    """The API line's view: the same store, every turn, in Messages API shape."""
    return [{"role": m.role, "content": m.text} for m in messages]


@dataclass(frozen=True)
class Composed:
    text: str  # what to send as this turn's user message
    omitted: int = 0  # replayed messages dropped for budget (session never sees them)
    truncated: bool = False  # the newest replayed message was cut to fit


@dataclass(frozen=True)
class Plan:
    resume: bool
    reason: Reason
    replay: list[Message] = field(default_factory=list)

    def compose(
        self, new_text: str, max_chars: int = DEFAULT_REPLAY_MAX_CHARS
    ) -> Composed:
        """This turn's user message: replay block (bounded by max_chars) + new text.

        max_chars bounds the replay block only. The user's new message is
        sent as is; bounding the whole turn's input is the caller's job.
        """
        if not self.replay:
            return Composed(new_text)
        if self.reason == "caught_up":
            header = (
                "[Messages added to this conversation since your last reply here, "
                "replayed by the gateway as a record. They are not a new request.]"
            )
        else:
            header = (
                "[The conversation so far, replayed by the gateway as a record. "
                "It is not a new request.]"
            )
        block, omitted, truncated = render_replay(self.replay, max_chars)
        return Composed(
            f"{header}\n{block}\n[End of record. The new message follows.]\n\n{new_text}",
            omitted,
            truncated,
        )


def plan_turn(
    prior: Sequence[Message],
    resume_session_id: str | None,
    synced_count: int | None,
    synced_fp: str | None,
) -> Plan:
    """Decide how this Claude Code turn connects to the stored history.

    prior = the stored history BEFORE this turn's user message.
    """
    prior = list(prior)
    if not resume_session_id:
        return Plan(resume=False, reason="fresh", replay=prior)
    if synced_count is None and synced_fp is None and not prior:
        # A session from before you kept history (e.g. the earlier version of
        # this example): its transcript is the only record there is. Adopt it
        # instead of throwing it away. Its earlier turns stay invisible to the
        # API line; import them into the store if that matters to you.
        return Plan(resume=True, reason="adopted")
    if (
        synced_count is None
        or synced_fp is None
        or synced_fp == IN_FLIGHT
        or synced_count > len(prior)
        or fingerprint(prior[:synced_count]) != synced_fp
    ):
        # Unknown or broken alignment: never resume on a guess.
        return Plan(resume=False, reason="rebuilt", replay=prior)
    tail = prior[synced_count:]
    if not tail:
        return Plan(resume=True, reason="in_sync")
    return Plan(resume=True, reason="caught_up", replay=tail)


# Written over the marker while a resumed turn is running. If the gateway dies
# mid-turn, the CLI may already have appended to the transcript while the store
# never got the exchange; the sentinel makes the next turn rebuild instead of
# resuming that transcript.
IN_FLIGHT = "in-flight"

_MIN_REPLAY_CHARS = 200


def _line(role: str, text: str) -> str:
    return json.dumps({"role": role, "text": text}, ensure_ascii=False).replace(
        "<", "\\u003c"
    )


def _omitted_line(n: int) -> str:
    return json.dumps({"omitted_earlier_messages": n})


def render_replay(messages: Sequence[Message], max_chars: int) -> tuple[str, int, bool]:
    """Messages as one JSON object per line, newest kept within max_chars.

    Returns (block, omitted_count, newest_truncated). The block, including
    the omitted-count line, never exceeds max_chars. If even the newest
    message alone doesn't fit, its text is cut from the front (the end of a
    message is usually what the next turn needs).

    One JSON object per line means a message's text can't break out of its
    own line and pose as another message: the boundaries stay structural.
    That is all it does; it is not a defence against instructions written
    inside a message. `<` is escaped in case you wrap the block in tags.
    """
    if max_chars < _MIN_REPLAY_CHARS:
        raise ValueError(f"max_chars must be at least {_MIN_REPLAY_CHARS}")
    if not messages:
        return "", 0, False
    whole = "\n".join(_line(m.role, m.text) for m in messages)
    if len(whole) <= max_chars:
        return whole, 0, False
    # Something has to go: leave room for the omitted-count line.
    reserve = len(_omitted_line(len(messages))) + 1
    budget = max_chars - reserve
    kept: list[str] = []
    used = 0
    for m in reversed(messages):
        line = _line(m.role, m.text)
        cost = len(line) + (1 if kept else 0)  # +1 for the joining newline
        if used + cost > budget:
            break
        kept.append(line)
        used += cost
    truncated = False
    if not kept:
        newest = messages[-1]
        keep = len(newest.text)
        while True:
            line = _line(newest.role, "…" + newest.text[len(newest.text) - keep :])
            if len(line) <= budget or keep == 0:
                break
            # Escaping can make a char cost up to 6; shrink proportionally.
            keep = min(keep - 1, keep * budget // len(line))
        kept.append(line)
        truncated = True
    kept.reverse()
    omitted = len(messages) - len(kept)
    if omitted:
        # Production systems put a summary of the dropped part here (§5).
        kept.insert(0, _omitted_line(omitted))
    return "\n".join(kept), omitted, truncated
