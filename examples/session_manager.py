"""Session-chain bookkeeping for short-lived `claude -p --resume` turns.

Minimal teaching implementation of tutorial §2's two session rules:

1. **Resume with `--resume <sid>`, never re-use `--session-id`.** This module
   only ever emits `--resume` args; the new sid comes back from the CLI's own
   init/result events and is committed after a clean turn.
2. **One sid, one turn at a time.** `--resume` has no concurrency protection;
   two processes resuming the same session interleave writes into one
   transcript. Each conversation gets an asyncio lock, held for the whole
   turn.

Plus the error rule from §7: a failed turn invalidates the sid. Next turn
starts a fresh session instead of resuming a chain in an unknown state.

Persistence is stdlib sqlite3 so the example runs with zero dependencies.
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    conversation_id TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL
);
"""


class SessionStore:
    """conversation_id -> last known good Claude Code session id."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        with self._connect() as db:
            db.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        # Single-process design (see SessionManager). timeout guards against
        # a second accidental writer holding the file lock forever.
        return sqlite3.connect(self._db_path, timeout=5)

    def get(self, conversation_id: str) -> str | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT session_id FROM sessions WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
        return row[0] if row else None

    def put(self, conversation_id: str, session_id: str) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT INTO sessions (conversation_id, session_id) VALUES (?, ?) "
                "ON CONFLICT(conversation_id) DO UPDATE SET session_id = excluded.session_id",
                (conversation_id, session_id),
            )

    def drop(self, conversation_id: str) -> None:
        with self._connect() as db:
            db.execute(
                "DELETE FROM sessions WHERE conversation_id = ?", (conversation_id,)
            )


class Turn:
    """One leased turn for one conversation. Commit or invalidate, never both."""

    def __init__(self, store: SessionStore, conversation_id: str) -> None:
        self._store = store
        self.conversation_id = conversation_id
        self.resume_session_id = store.get(conversation_id)
        self._settled = False

    def resume_args(self) -> list[str]:
        if self.resume_session_id:
            return ["--resume", self.resume_session_id]
        return []

    def commit(self, new_session_id: str) -> None:
        """Clean turn: persist the sid the CLI reported for next resume."""
        if self._settled:
            raise RuntimeError("turn already settled; commit/invalidate exactly once")
        if not new_session_id:
            raise ValueError("commit() needs the session id from the result event")
        self._store.put(self.conversation_id, new_session_id)
        self._settled = True

    def invalidate(self) -> None:
        """Failed turn: drop the chain; next turn starts a fresh session."""
        if self._settled:
            raise RuntimeError("turn already settled; commit/invalidate exactly once")
        self._store.drop(self.conversation_id)
        self._settled = True

    @property
    def settled(self) -> bool:
        return self._settled


class SessionManager:
    """Per-conversation serialization + session chain persistence."""

    def __init__(self, db_path: str | Path) -> None:
        self._store = SessionStore(db_path)
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, conversation_id: str) -> asyncio.Lock:
        # Locks are per-process; run one gateway process per store, or add a
        # cross-process lease if you shard. (Our production line is a single
        # process per persona, which is also what keeps this example honest.)
        return self._locks.setdefault(conversation_id, asyncio.Lock())

    @asynccontextmanager
    async def turn(self, conversation_id: str):
        async with self._lock(conversation_id):
            turn = Turn(self._store, conversation_id)
            try:
                yield turn
            except Exception:
                # Unhandled failure inside the turn: fail closed.
                if not turn.settled:
                    turn.invalidate()
                raise
            finally:
                # A turn that finished without an explicit verdict is a bug
                # in the caller; treat it as failed rather than resuming a
                # chain whose real state is unknown.
                if not turn.settled:
                    turn.invalidate()
