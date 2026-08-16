#!/usr/bin/env python3
"""Stand-in for the `claude` binary in gateway tests.

Speaks just enough of the `-p --input-format stream-json --output-format
stream-json` protocol: reads one user message from stdin, prints init ->
assistant -> result lines and exits. Behavior is driven by FAKE_MODE
(ok | error_result | crash | no_result | hang | slow_exit). If FAKE_ARGV_FILE is set,
dumps {"argv": [...], "env_keys": [...]} there so tests can assert on
--resume wiring and on the child-env allowlist end to end.
"""

import json
import os
import sys
import time


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def read_user_text() -> str:
    line = sys.stdin.readline()
    try:
        msg = json.loads(line)
        return msg["message"]["content"][0]["text"]
    except Exception:
        return ""


def main() -> int:
    argv = sys.argv[1:]
    if path := os.environ.get("FAKE_ARGV_FILE"):
        with open(path, "w") as f:
            json.dump({"argv": argv, "env_keys": sorted(os.environ)}, f)

    resumed = None
    if "--resume" in argv:
        resumed = argv[argv.index("--resume") + 1]
    sid = f"{resumed}+1" if resumed else "sid-fresh"
    mode = os.environ.get("FAKE_MODE", "ok")

    out({"type": "system", "subtype": "init", "session_id": sid, "tools": []})

    text = read_user_text()

    if mode == "crash":
        return 1  # died before any result event

    if mode == "hang":
        time.sleep(10)  # simulate a stuck turn; gateway must time out + kill

    out(
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": f"echo:{text}"}]},
        }
    )

    if mode == "error_result":
        out({"type": "result", "subtype": "error_max_turns", "session_id": sid})
        return 0
    if mode == "no_result":
        return 0  # exit 0 but never emitted a terminal result

    out(
        {
            "type": "result",
            "subtype": "success",
            "result": "done",
            "session_id": sid,
            "usage": {"input_tokens": 7, "output_tokens": 3},
        }
    )
    if mode == "slow_exit":
        # Close stdout, then linger before exiting: the reader hits EOF
        # while returncode is still unset. A gateway that kills on EOF
        # turns this perfectly clean turn into -9.
        sys.stdout.close()
        time.sleep(1.0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
