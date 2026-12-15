"""Minimal chat gateway on the short-lived `claude -p --resume` form.

Teaching implementation tying the other three files together (tutorial §2 +
§6.3 + §7): POST /chat spawns one short-lived CLI process for the turn,
feeds the user message over stdin as stream-json (NOT as an argv prompt —
argv leaks message text to the process list, hits ARG_MAX on long turns,
and can't wait for MCP servers to connect, see §7 pitfall 1), parses the
stream-json output, streams text back as SSE, and settles the session chain
(commit on clean result, invalidate on anything else).

Conversation history lives in the gateway's own store (context_sync.py,
§6.4), not in the CLI session: each turn first checks what the stored
session has seen against that store and resumes, catches up or rebuilds
accordingly. Finished turns are written back to the store, which is what
lets an API line serve the same conversation.

Run (with the aggregate proxy from aggregate_proxy.py already serving):
    export PROXY_TOKEN=dev-secret
    export GATEWAY_MCP_CONFIG='{"mcpServers":{"backend":{"type":"http",
      "url":"http://127.0.0.1:8930/mcp",
      "headers":{"Authorization":"Bearer dev-secret"}}}}'
    export GATEWAY_ALLOWED_TOOLS='mcp__backend__*'
    uvicorn examples.gateway:app --port 8931

    curl -N -X POST http://127.0.0.1:8931/chat \
      -H 'content-type: application/json' \
      -d '{"conversation_id": "demo", "text": "hi"}'

Needs Python >= 3.11 (asyncio.timeout). Deliberately out of scope here (see
tutorial): images, queueing/backpressure, the API-line runner itself (it
only has to read/write the same HistoryStore), and the wait-for-MCP-ready
handshake — this example writes the message immediately
after spawn, which is fine without MCP; with MCP attached, delay the write
until the init event reports your servers connected (§7 pitfall 1).
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import tempfile
from typing import Any, AsyncIterator

from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from .context_sync import IN_FLIGHT, HistoryStore, plan_turn, sync_marker
from .session_manager import SessionManager
from .stream_parser import MAX_LINE_BYTES, StreamParser

DB_PATH = os.environ.get("GATEWAY_DB", "./sessions.db")

# Env hygiene (tutorial §6.3): the subscription-line subprocess must not be
# able to fall through to metered billing because a key leaked into its env.
# Allowlist-rebuild beats blocklist-delete. This is ONE layer, not the whole
# story: the CLI also reads user/project config (apiKeyHelper, settings,
# CLAUDE.md, hooks) — hence the dedicated CLAUDE_CONFIG_DIR and the neutral
# spawn cwd below. §6.3 has the full checklist; test yours by forcing a
# limit-hit and watching that it STOPS instead of switching billing lanes.
# USER is load-bearing on macOS: without it, recent CLI versions can't read the
# subscription login from the Keychain and fail with a misleading
# "401 OAuth access token is invalid" (seen on 2.1.346; 2.1.201 didn't need it).
_CHILD_ENV_ALLOWLIST = (
    "HOME", "USER", "PATH", "SHELL", "TERM", "LANG", "LC_ALL", "TMPDIR",
)


def claude_cmd() -> list[str]:
    """CLI to spawn. CLAUDE_BIN may carry arguments (tests use a fake)."""
    return shlex.split(os.environ.get("CLAUDE_BIN", "claude"))


def turn_timeout_s() -> float:
    return float(os.environ.get("TURN_TIMEOUT_S", "300"))


def spawn_cwd() -> str:
    """Neutral working directory for the child.

    Never spawn in your gateway's repo/checkout: the CLI picks up project
    settings, CLAUDE.md and hooks from cwd, which silently changes behavior.
    """
    return os.environ.get("GATEWAY_SPAWN_CWD", tempfile.gettempdir())


def child_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in _CHILD_ENV_ALLOWLIST}
    # Give the CLI its own config home so login state (and ONLY the login
    # state you intend) is what the child sees:
    if cfg := os.environ.get("CLAUDE_CONFIG_DIR"):
        env["CLAUDE_CONFIG_DIR"] = cfg
    # Explicit, named extensions only — never "everything else too". Do NOT
    # use this to pass billing credentials back in; that defeats the fence.
    # The one credential that belongs here is the subscription token from
    # `claude setup-token` (CLAUDE_CODE_OAUTH_TOKEN, tutorial §7 item 16).
    for key in filter(None, os.environ.get("GATEWAY_CHILD_ENV_EXTRA", "").split(",")):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def mcp_args() -> list[str]:
    """Optional wiring to your aggregate proxy (§3), off unless configured."""
    args: list[str] = []
    if cfg := os.environ.get("GATEWAY_MCP_CONFIG"):
        args += ["--mcp-config", cfg, "--strict-mcp-config"]
    if allowed := os.environ.get("GATEWAY_ALLOWED_TOOLS"):
        args += ["--allowedTools", allowed]
    return args


app = FastAPI()
sessions = SessionManager(DB_PATH)
history = HistoryStore(DB_PATH)


class ChatIn(BaseModel):
    conversation_id: str
    text: str


def _sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _user_message(text: str) -> bytes:
    msg = {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    }
    return (json.dumps(msg, ensure_ascii=False) + "\n").encode()


async def _run_turn(body: ChatIn) -> AsyncIterator[str]:
    async with sessions.turn(body.conversation_id) as turn:
        prior = history.list(body.conversation_id)
        plan = plan_turn(
            prior, turn.resume_session_id, turn.synced_count, turn.synced_fp
        )
        argv = [
            *claude_cmd(),
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            *mcp_args(),
            *(turn.resume_args() if plan.resume else []),
        ]
        composed = plan.compose(body.text)
        if plan.resume:
            turn.mark_in_flight(IN_FLIGHT)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=child_env(),
            cwd=spawn_cwd(),
            # Reader limit gets headroom ABOVE the parser's ceiling so an
            # oversize line reaches the parser as data (-> clean protocol
            # error) instead of blowing up the reader itself.
            limit=MAX_LINE_BYTES * 2,
        )
        parser = StreamParser()
        failed = False
        usage: dict[str, Any] = {}
        reply: list[str] = []
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(_user_message(composed.text))
            await proc.stdin.drain()
            proc.stdin.close()

            async with asyncio.timeout(turn_timeout_s()):
                async for raw in proc.stdout:
                    for ev in parser.feed(raw):
                        if ev.kind == "text" and not failed:
                            reply.append(ev.data["text"])
                            yield _sse({"type": "text", "text": ev.data["text"]})
                        elif ev.kind == "error":
                            if not failed:  # first error wins; then drain
                                failed = True
                                yield _sse({"type": "error", "detail": ev.data})
                        elif ev.kind == "result":
                            usage = ev.data.get("usage", {})
                            # NOT emitted to the client yet: "done" is only
                            # true once the process also exits cleanly.
        except TimeoutError:
            failed = True
            if proc.returncode is None:
                proc.kill()
            yield _sse({"type": "error", "detail": {"error": "timeout"}})
        except (ValueError, ConnectionResetError, BrokenPipeError) as exc:
            # Reader/pipe failures (incl. LimitOverrunError subclassing
            # ValueError) are protocol-level turn failures, not crashes.
            failed = True
            if proc.returncode is None:
                proc.kill()
            yield _sse({"type": "error", "detail": {"error": "stream", "detail": str(exc)}})
        except BaseException:
            # Client disconnect / cancellation / generator close: never
            # leave the child running — the conversation lock releases on
            # exit and a live orphan could race the next turn's --resume.
            if proc.returncode is None:
                proc.kill()
            raise
        finally:
            if proc.returncode is None:
                if failed:
                    proc.kill()
                else:
                    # Clean EOF: stdout closing does NOT mean the process
                    # object has its returncode yet — killing here turns a
                    # perfectly good turn into -9. Give it a grace window.
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=10)
                    except TimeoutError:
                        proc.kill()
            await proc.wait()

        rc = proc.returncode

        # Settle the chain (§7: unknown errors are treated as failed turns,
        # never retried blindly on the same sid) and only now report "done".
        if not failed and rc == 0 and parser.finished_clean() and parser.session_id:
            # Store first, then commit the marker of exactly what this
            # session has now seen: the prior history + this exchange. (If
            # another writer slipped a message in between, its id sits in
            # the middle, the fingerprint won't match next turn, and the
            # session gets rebuilt rather than trusted.)
            user_msg, reply_msg = history.append_exchange(
                body.conversation_id, body.text, "".join(reply), source="claude_code"
            )
            turn.commit(parser.session_id, *sync_marker([*prior, user_msg, reply_msg]))
            yield _sse(
                {
                    "type": "done",
                    "usage": usage,
                    "context": plan.reason,
                    # Replay dropped for budget: committed as "brought up to
                    # date" anyway — lossy by design; summarize it in production.
                    "replay_omitted": composed.omitted,
                    "replay_truncated": composed.truncated,
                }
            )
        else:
            turn.invalidate()
            if not failed:
                yield _sse({"type": "error", "detail": {"error": "turn failed", "rc": rc}})


@app.post("/chat")
async def chat(body: ChatIn) -> StreamingResponse:
    return StreamingResponse(_run_turn(body), media_type="text/event-stream")
