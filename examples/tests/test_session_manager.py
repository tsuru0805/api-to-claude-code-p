import asyncio

import pytest

from examples.session_manager import SessionManager


@pytest.fixture
def manager(tmp_path):
    return SessionManager(tmp_path / "sessions.db")


async def test_first_turn_has_no_resume_then_commits(manager):
    async with manager.turn("c1") as turn:
        assert turn.resume_args() == []
        turn.commit("sid-1")
    async with manager.turn("c1") as turn:
        assert turn.resume_args() == ["--resume", "sid-1"]
        turn.commit("sid-2")
    async with manager.turn("c1") as turn:
        assert turn.resume_args() == ["--resume", "sid-2"]
        turn.invalidate()


async def test_invalidate_starts_fresh_chain(manager):
    async with manager.turn("c1") as turn:
        turn.commit("sid-1")
    async with manager.turn("c1") as turn:
        turn.invalidate()
    async with manager.turn("c1") as turn:
        assert turn.resume_args() == []
        turn.invalidate()


async def test_unsettled_turn_is_treated_as_failed(manager):
    async with manager.turn("c1") as turn:
        turn.commit("sid-1")
    # Caller forgets to settle: chain must be dropped, not resumed blind.
    async with manager.turn("c1"):
        pass
    async with manager.turn("c1") as turn:
        assert turn.resume_args() == []
        turn.invalidate()


async def test_exception_inside_turn_invalidates(manager):
    async with manager.turn("c1") as turn:
        turn.commit("sid-1")
    with pytest.raises(RuntimeError):
        async with manager.turn("c1"):
            raise RuntimeError("boom")
    async with manager.turn("c1") as turn:
        assert turn.resume_args() == []
        turn.invalidate()


async def test_same_conversation_turns_serialize(manager):
    order: list[str] = []

    async def one_turn(tag: str):
        async with manager.turn("same") as turn:
            order.append(f"{tag}-in")
            await asyncio.sleep(0.02)
            order.append(f"{tag}-out")
            turn.commit(f"sid-{tag}")

    await asyncio.gather(one_turn("a"), one_turn("b"))
    # No interleaving: whoever entered first fully exits before the other enters.
    assert order in (["a-in", "a-out", "b-in", "b-out"], ["b-in", "b-out", "a-in", "a-out"])


async def test_different_conversations_run_concurrently(manager):
    gate: asyncio.Event = asyncio.Event()

    async def holder():
        async with manager.turn("conv-a") as turn:
            gate.set()
            await asyncio.sleep(0.05)
            turn.commit("sid-a")

    async def other():
        await gate.wait()
        # Must not block on conv-a's lock.
        async with asyncio.timeout(0.04):
            async with manager.turn("conv-b") as turn:
                turn.commit("sid-b")

    await asyncio.gather(holder(), other())


async def test_double_settle_is_rejected(manager):
    async with manager.turn("c9") as turn:
        turn.commit("sid-1")
        with pytest.raises(RuntimeError):
            turn.invalidate()
        with pytest.raises(RuntimeError):
            turn.commit("sid-2")


async def test_sync_marker_round_trips_with_the_sid(manager):
    async with manager.turn("c1") as turn:
        assert (turn.synced_count, turn.synced_fp) == (None, None)
        turn.commit("sid-1", 2, "fp")
    async with manager.turn("c1") as turn:
        assert (turn.resume_session_id, turn.synced_count, turn.synced_fp) == (
            "sid-1",
            2,
            "fp",
        )
        with pytest.raises(ValueError):
            turn.commit("sid-2", 4, None)  # half a marker is no marker
        turn.commit("sid-2")  # no marker: alignment becomes unknown
    async with manager.turn("c1") as turn:
        assert (turn.synced_count, turn.synced_fp) == (None, None)
        turn.invalidate()


async def test_db_from_previous_version_is_migrated(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE sessions (conversation_id TEXT PRIMARY KEY, session_id TEXT NOT NULL)"
        )
        db.execute("INSERT INTO sessions VALUES ('c1', 'sid-old')")
    manager = SessionManager(path)
    async with manager.turn("c1") as turn:
        assert turn.resume_session_id == "sid-old"
        assert (turn.synced_count, turn.synced_fp) == (None, None)  # -> rebuilt
        turn.commit("sid-new", 2, "fp")


async def test_in_flight_marker_survives_a_hard_kill(tmp_path):
    from examples.context_sync import IN_FLIGHT, plan_turn
    from examples.session_manager import SessionStore

    manager = SessionManager(tmp_path / "s.db")
    async with manager.turn("c1") as turn:
        turn.commit("sid-1", 0, "fp-of-nothing")
    async with manager.turn("c1") as turn:
        turn.mark_in_flight(IN_FLIGHT)
        # The process "dies" here: read the db as a restarted gateway would.
        row = SessionStore(tmp_path / "s.db").get("c1")
        assert row.synced_fp == IN_FLIGHT and row.session_id == "sid-1"
        assert plan_turn([], row.session_id, row.synced_count, row.synced_fp).reason == "rebuilt"
        turn.commit("sid-2", 2, "fp")  # a clean finish overwrites the sentinel
    async with manager.turn("c1") as turn:
        assert turn.synced_fp == "fp"
        turn.invalidate()


async def test_conversation_lock_is_the_turn_lock(manager):
    lock = manager.conversation_lock("c1")
    async with lock:  # e.g. an API-line turn in progress
        entered = asyncio.Event()

        async def cc_turn():
            async with manager.turn("c1") as turn:
                entered.set()
                turn.invalidate()

        task = asyncio.create_task(cc_turn())
        await asyncio.sleep(0.05)
        assert not entered.is_set()  # waits for the API turn to finish
    await task
    assert entered.is_set()
