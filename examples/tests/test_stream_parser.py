import json

from examples.stream_parser import MAX_LINE_BYTES, StreamParser, parse_line


def test_init_extracts_session_id_and_tools():
    line = json.dumps(
        {"type": "system", "subtype": "init", "session_id": "s1", "tools": ["Bash"]}
    )
    (ev,) = parse_line(line)
    assert ev.kind == "init"
    assert ev.data["session_id"] == "s1"
    assert ev.data["tools"] == ["Bash"]


def test_assistant_text_and_tool_use_blocks():
    line = json.dumps(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "hello"},
                    {"type": "tool_use", "name": "mcp__backend__add_note", "id": "t1"},
                    {"type": "text", "text": ""},  # empty text dropped
                ]
            },
        }
    )
    events = parse_line(line)
    assert [e.kind for e in events] == ["text", "tool_use"]
    assert events[0].data["text"] == "hello"
    assert events[1].data["name"] == "mcp__backend__add_note"


def test_success_result_carries_usage_and_sid():
    line = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "result": "done",
            "session_id": "s2",
            "usage": {"output_tokens": 3},
        }
    )
    (ev,) = parse_line(line)
    assert ev.kind == "result"
    assert ev.data["session_id"] == "s2"
    assert ev.data["usage"] == {"output_tokens": 3}


def test_any_non_success_result_is_an_error():
    line = json.dumps({"type": "result", "subtype": "error_max_turns", "session_id": "s3"})
    (ev,) = parse_line(line)
    assert ev.kind == "error"
    assert ev.data["subtype"] == "error_max_turns"


def test_malformed_json_fails_closed_not_raises():
    (ev,) = parse_line("{not json")
    assert ev.kind == "error"
    assert ev.data["error"] == "protocol"


def test_oversize_line_fails_closed():
    (ev,) = parse_line(b"x" * (MAX_LINE_BYTES + 1))
    assert ev.kind == "error"
    assert ev.data["reason"] == "line too long"


def test_unknown_event_type_surfaces_without_crash():
    (ev,) = parse_line(json.dumps({"type": "totally_new_thing"}))
    assert ev.kind == "unknown"


def test_blank_lines_ignored():
    assert parse_line("   \n") == []


def test_stateful_parser_tracks_sid_and_clean_finish():
    p = StreamParser()
    p.feed(json.dumps({"type": "system", "subtype": "init", "session_id": "a"}))
    assert p.session_id == "a"
    assert not p.finished_clean()  # crash before result must read as unclean
    p.feed(
        json.dumps(
            {"type": "result", "subtype": "success", "result": "", "session_id": "b"}
        )
    )
    assert p.session_id == "b"  # result sid wins
    assert p.finished_clean()


def test_wellformed_json_with_wrong_nesting_fails_closed():
    # Legal JSON, illegal structure: must be protocol errors, never raises.
    cases = [
        {"type": "assistant", "message": "x"},
        {"type": "assistant", "message": {"content": "x"}},
        {"type": "assistant", "message": {"content": ["x"]}},
    ]
    for case in cases:
        (ev,) = parse_line(json.dumps(case))
        assert ev.kind == "error" and ev.data["error"] == "protocol", case


def test_oversize_str_line_also_fails_closed():
    (ev,) = parse_line("x" * (MAX_LINE_BYTES + 1))
    assert ev.data["reason"] == "line too long"


def test_result_with_non_dict_usage_normalizes():
    line = json.dumps(
        {"type": "result", "subtype": "success", "result": "", "session_id": "s", "usage": "??"}
    )
    (ev,) = parse_line(line)
    assert ev.kind == "result" and ev.data["usage"] == {}


def test_non_string_identity_fields_normalize_to_none():
    line = json.dumps(
        {"type": "result", "subtype": "success", "result": {"nested": 1},
         "session_id": {"evil": True}, "usage": {}}
    )
    (ev,) = parse_line(line)
    assert ev.kind == "result"
    assert ev.data["session_id"] is None  # never reaches persistence
    assert ev.data["text"] == ""
    line2 = json.dumps(
        {"type": "assistant", "message": {"content": [{"type": "text", "text": 42}]}}
    )
    (ev2,) = parse_line(line2)
    assert ev2.kind == "error" and ev2.data["error"] == "protocol"
    line3 = json.dumps(
        {"type": "assistant",
         "message": {"content": [{"type": "tool_use", "name": ["x"], "id": 7}]}}
    )
    (ev3,) = parse_line(line3)
    assert ev3.kind == "tool_use"
    assert ev3.data["name"] is None and ev3.data["id"] is None


def test_null_text_block_is_a_protocol_error_not_silence():
    line = json.dumps(
        {"type": "assistant", "message": {"content": [{"type": "text", "text": None}]}}
    )
    (ev,) = parse_line(line)
    assert ev.kind == "error" and ev.data["error"] == "protocol"


def test_error_result_with_non_string_detail_normalizes():
    line = json.dumps(
        {"type": "result", "subtype": "error_max_turns", "result": {"weird": 1}}
    )
    (ev,) = parse_line(line)
    assert ev.kind == "error" and ev.data["detail"] is None
