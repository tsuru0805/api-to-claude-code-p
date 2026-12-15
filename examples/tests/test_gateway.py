import importlib
import json
import sys
from pathlib import Path

import httpx
import pytest

FAKE = Path(__file__).parent / "fake_claude.py"


@pytest.fixture
def gw(tmp_path, monkeypatch):
    """Fresh gateway module wired to the fake CLI and a temp session db."""
    monkeypatch.setenv("CLAUDE_BIN", f"{sys.executable} {FAKE}")
    monkeypatch.setenv("GATEWAY_DB", str(tmp_path / "sessions.db"))
    monkeypatch.setenv("FAKE_ARGV_FILE", str(tmp_path / "argv.json"))
    monkeypatch.setenv("FAKE_MODE", "ok")
    # child_env() is allowlist-based; the fake's knobs must be named in.
    monkeypatch.setenv("GATEWAY_CHILD_ENV_EXTRA", "FAKE_MODE,FAKE_ARGV_FILE")
    monkeypatch.delenv("GATEWAY_MCP_CONFIG", raising=False)
    monkeypatch.delenv("GATEWAY_ALLOWED_TOOLS", raising=False)

    import examples.gateway as gateway

    gateway = importlib.reload(gateway)  # re-read env, fresh SessionManager
    gateway._spawn_file = tmp_path / "argv.json"
    return gateway


async def _post_chat(gateway, text="hi", conv="c1"):
    transport = httpx.ASGITransport(app=gateway.app)
    events = []
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        async with client.stream(
            "POST", "/chat", json={"conversation_id": conv, "text": text}
        ) as resp:
            assert resp.status_code == 200
            async for line in resp.aiter_lines():
                if line.startswith("data: "):
                    events.append(json.loads(line[len("data: ") :]))
    return events


def _spawn_record(gateway):
    return json.loads(gateway._spawn_file.read_text())


async def test_first_turn_no_resume_and_text_streams(gw):
    events = await _post_chat(gw, text="hello")
    kinds = [e["type"] for e in events]
    assert kinds == ["text", "done"]  # done strictly after clean exit
    assert events[0]["text"] == "echo:hello"  # message went over stdin
    argv = _spawn_record(gw)["argv"]
    assert "--resume" not in argv
    assert "--input-format" in argv  # stdin form, not argv prompt
    assert "hello" not in " ".join(argv)  # user text never hits argv


async def test_second_turn_resumes_committed_sid(gw):
    await _post_chat(gw, conv="c1")
    await _post_chat(gw, conv="c1")
    argv = _spawn_record(gw)["argv"]
    assert "--resume" in argv
    assert argv[argv.index("--resume") + 1] == "sid-fresh"


async def test_error_result_invalidates_chain(gw, monkeypatch):
    await _post_chat(gw, conv="c1")  # commits sid-fresh
    monkeypatch.setenv("FAKE_MODE", "error_result")
    events = await _post_chat(gw, conv="c1")
    assert any(e["type"] == "error" for e in events)
    assert not any(e["type"] == "done" for e in events)  # failed turn: no done
    monkeypatch.setenv("FAKE_MODE", "ok")
    await _post_chat(gw, conv="c1")
    assert "--resume" not in _spawn_record(gw)["argv"]  # fresh chain after failure


async def test_crash_without_result_invalidates(gw, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "crash")
    events = await _post_chat(gw, conv="c2")
    assert any(e["type"] == "error" for e in events)
    monkeypatch.setenv("FAKE_MODE", "ok")
    await _post_chat(gw, conv="c2")
    assert "--resume" not in _spawn_record(gw)["argv"]


async def test_exit0_without_result_event_is_a_failed_turn(gw, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "no_result")
    events = await _post_chat(gw, conv="c3")
    assert any(e["type"] == "error" for e in events)
    assert not any(e["type"] == "done" for e in events)


async def test_hung_child_times_out_and_chain_resets(gw, monkeypatch):
    await _post_chat(gw, conv="c4")  # commit a sid first
    monkeypatch.setenv("FAKE_MODE", "hang")
    monkeypatch.setenv("TURN_TIMEOUT_S", "0.5")
    events = await _post_chat(gw, conv="c4")
    assert any(
        e["type"] == "error" and e["detail"].get("error") == "timeout" for e in events
    )
    monkeypatch.setenv("FAKE_MODE", "ok")
    monkeypatch.setenv("TURN_TIMEOUT_S", "300")
    await _post_chat(gw, conv="c4")
    assert "--resume" not in _spawn_record(gw)["argv"]  # timeout invalidated it


async def test_child_env_allowlist_end_to_end(gw, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-never-leak")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "also-never")
    monkeypatch.setenv("USER", "someone")
    await _post_chat(gw, conv="c5")
    child_env_keys = _spawn_record(gw)["env_keys"]  # what the child REALLY saw
    assert "ANTHROPIC_API_KEY" not in child_env_keys
    assert "ANTHROPIC_AUTH_TOKEN" not in child_env_keys
    assert "PATH" in child_env_keys
    assert "USER" in child_env_keys  # Keychain login needs it on macOS


async def test_mcp_flags_passed_when_configured(gw, monkeypatch):
    monkeypatch.setenv("GATEWAY_MCP_CONFIG", '{"mcpServers":{}}')
    monkeypatch.setenv("GATEWAY_ALLOWED_TOOLS", "mcp__backend__*")
    await _post_chat(gw, conv="c6")
    argv = _spawn_record(gw)["argv"]
    assert "--mcp-config" in argv and "--strict-mcp-config" in argv
    assert argv[argv.index("--allowedTools") + 1] == "mcp__backend__*"


async def test_slow_exit_after_result_still_gets_done(gw, monkeypatch):
    # EOF-vs-returncode race: child closes stdout, lingers, then exits 0.
    monkeypatch.setenv("FAKE_MODE", "slow_exit")
    events = await _post_chat(gw, conv="c7")
    assert any(e["type"] == "done" for e in events)
    assert not any(e["type"] == "error" for e in events)
    await _post_chat(gw, conv="c7")
    assert "--resume" in _spawn_record(gw)["argv"]  # chain committed, not killed


# --- §6.4: one history, two lines -------------------------------------------


def _done(events):
    return next(e for e in events if e["type"] == "done")


async def test_turns_land_in_history_for_the_api_line(gw):
    await _post_chat(gw, text="hello", conv="h1")
    msgs = gw.history.list("h1")
    assert [(m.role, m.text, m.source) for m in msgs] == [
        ("user", "hello", "claude_code"),
        ("assistant", "echo:hello", "claude_code"),
    ]
    from examples.context_sync import to_api_messages

    assert to_api_messages(msgs)[1] == {"role": "assistant", "content": "echo:hello"}


async def test_api_turns_in_between_are_caught_up_on_the_same_session(gw):
    assert _done(await _post_chat(gw, text="one", conv="h2"))["context"] == "fresh"
    # Meanwhile the API line served a turn of the same conversation:
    gw.history.append_exchange("h2", "from api", "api reply", "api")

    events = await _post_chat(gw, text="two", conv="h2")
    assert _done(events)["context"] == "caught_up"
    argv = _spawn_record(gw)["argv"]
    assert argv[argv.index("--resume") + 1] == "sid-fresh"  # same session kept
    sent = events[0]["text"]  # the fake echoes what it received
    assert "from api" in sent and "api reply" in sent and sent.endswith("two")
    assert '"one"' not in sent  # already in the session, not replayed again
    # The store keeps the raw text, not the replay wrapper:
    assert gw.history.list("h2")[-2].text == "two"

    events = await _post_chat(gw, text="three", conv="h2")
    assert _done(events)["context"] == "in_sync"
    assert events[0]["text"] == "echo:three"


async def test_edited_history_rebuilds_a_new_session(gw):
    await _post_chat(gw, text="one", conv="h3")
    await _post_chat(gw, text="two", conv="h3")
    first = gw.history.list("h3")[0]
    gw.history.edit("h3", first.id, "one, reworded")

    events = await _post_chat(gw, text="three", conv="h3")
    assert _done(events)["context"] == "rebuilt"
    assert "--resume" not in _spawn_record(gw)["argv"]
    sent = events[0]["text"]
    assert "one, reworded" in sent and "echo:two" in sent and sent.endswith("three")

    events = await _post_chat(gw, text="four", conv="h3")
    assert _done(events)["context"] == "in_sync"


async def test_failed_turn_leaves_no_trace_in_history(gw, monkeypatch):
    await _post_chat(gw, text="ok", conv="h4")
    monkeypatch.setenv("FAKE_MODE", "error_result")
    await _post_chat(gw, text="lost", conv="h4")
    assert [m.text for m in gw.history.list("h4")] == ["ok", "echo:ok"]
    monkeypatch.setenv("FAKE_MODE", "ok")
    events = await _post_chat(gw, text="again", conv="h4")
    # Chain was invalidated by the failure; the stored history comes back as replay.
    assert _done(events)["context"] == "fresh"
    assert "echo:ok" in events[0]["text"]


async def test_session_from_previous_version_is_adopted(gw, tmp_path):
    import sqlite3

    # Seed the old two-column shape the earlier example wrote... but the gw
    # fixture already created the db; emulate an old row with no marker.
    with sqlite3.connect(tmp_path / "sessions.db") as db:
        db.execute("INSERT INTO sessions (conversation_id, session_id) VALUES ('old', 'sid-old')")
    events = await _post_chat(gw, text="still there?", conv="old")
    assert _done(events)["context"] == "adopted"
    argv = _spawn_record(gw)["argv"]
    assert argv[argv.index("--resume") + 1] == "sid-old"
    events = await _post_chat(gw, text="next", conv="old")
    assert _done(events)["context"] == "in_sync"


async def test_budget_drop_is_reported_and_then_in_sync(gw):
    for i in range(400):
        gw.history.append_exchange("big", f"q{i} " + "x" * 200, f"a{i}", "api")
    events = await _post_chat(gw, text="hello", conv="big")
    done = _done(events)
    assert done["context"] == "fresh" and done["replay_omitted"] > 0
    # Lossy by design: the dropped part is not re-sent next turn.
    assert _done(await _post_chat(gw, text="again", conv="big"))["context"] == "in_sync"
