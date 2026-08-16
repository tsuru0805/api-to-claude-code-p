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
