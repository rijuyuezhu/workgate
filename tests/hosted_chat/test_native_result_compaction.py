"""Tests for compact native tool result projection (#494 / #497)."""

import json

from workgate_chat.hosted_chat.tools.mcp_projection import (
    native_tool_history_message,
)
from workgate_chat.hosted_chat.tools.result_projection import (
    compact_native_structured_result,
)


def test_compact_native_structured_result_all_known_shapes() -> None:
    # Guard paths: missing tool name, non-dict payload, verbose=True, unknown tool.
    assert compact_native_structured_result(None, {}, {"a": 1}) == {"a": 1}
    assert compact_native_structured_result("list_files", {}, ["raw"]) == [
        "raw"
    ]
    raw_list = {"entries": ["a.py"], "truncated": False}
    assert (
        compact_native_structured_result(
            "list_files", {"verbose": True}, raw_list
        )
        == raw_list
    )
    assert compact_native_structured_result("custom_tool", {}, {"x": 1}) == {
        "x": 1
    }

    # executor: trims capabilities and zero-queue defaults, preserves non-zero queue and non-dict rows.
    exec_payload = {
        "action": "list",
        "executors": [
            {
                "executor_id": "exec_1",
                "capabilities": ["shell", "browser"],
                "queued_commands": 0,
                "offered_commands": 0,
                "draining": False,
                "session_admission_reasons": [],
            },
            {
                "executor_id": "exec_2",
                "capabilities": ["shell"],
                "queued_commands": 2,
                "offered_commands": 1,
                "draining": True,
                "session_admission_reasons": ["draining"],
            },
            "non-dict-row",
        ],
        "executor": {
            "executor_id": "exec_1",
            "capabilities": ["shell"],
            "queued_commands": 0,
            "offered_commands": 0,
            "draining": False,
            "session_admission_reasons": [],
        },
    }
    compacted_exec = compact_native_structured_result(
        "executor", {}, exec_payload
    )
    assert compacted_exec == {
        "action": "list",
        "executors": [
            {"executor_id": "exec_1"},
            {
                "executor_id": "exec_2",
                "queued_commands": 2,
                "offered_commands": 1,
                "draining": True,
                "session_admission_reasons": ["draining"],
            },
            "non-dict-row",
        ],
        "executor": {"executor_id": "exec_1"},
    }
    assert compact_native_structured_result(
        "executor", {}, {"action": "bootstrap"}
    ) == {"action": "bootstrap"}

    # list_files / tree_view / search
    assert compact_native_structured_result("list_files", {}, raw_list) == {
        "entries": ["a.py"]
    }
    assert compact_native_structured_result(
        "tree_view", {}, {"entries": ["a"], "truncated": True}
    ) == {"entries": ["a"], "truncated": True}
    assert compact_native_structured_result(
        "search", {}, {"matches": [], "truncated": False, "stderr": ""}
    ) == {"matches": []}

    # shells
    assert compact_native_structured_result(
        "list_persistent_shells",
        {},
        {"shells": [{"shell_id": "s1", "backend": "tmux"}, "raw"]},
    ) == {"shells": [{"shell_id": "s1"}, "raw"]}
    assert compact_native_structured_result(
        "list_persistent_shells", {}, {"shells": None}
    ) == {"shells": None}
    assert compact_native_structured_result(
        "read_persistent_shell_output",
        {"shell_id": "s1"},
        {"shell_id": "s1", "output": "ok"},
    ) == {"output": "ok"}
    assert compact_native_structured_result(
        "read_persistent_shell_output",
        {"shell_id": "s1"},
        {"shell_id": "s2", "output": "ok"},
    ) == {"shell_id": "s2", "output": "ok"}
    assert compact_native_structured_result(
        "kill_persistent_shell", {}, {"killed": True, "stderr": ""}
    ) == {"killed": True}
    assert compact_native_structured_result(
        "kill_persistent_shell", {}, {"killed": False, "stderr": ""}
    ) == {"killed": False, "stderr": ""}

    # browser / mcp / skills
    assert compact_native_structured_result(
        "browser_snapshot",
        {},
        {
            "url": "https://example.test",
            "errors": [],
            "network": [],
            "text_truncated": False,
            "screenshot_path": None,
        },
    ) == {"url": "https://example.test"}
    assert compact_native_structured_result(
        "search_agent_mcp_tools",
        {},
        {"tools": [{"name": "srv:t"}], "count": 1, "unrefreshed_servers": []},
    ) == {"tools": [{"name": "srv:t"}]}
    assert compact_native_structured_result(
        "search_agent_mcp_tools",
        {},
        {
            "tools": [{"name": "srv:t"}],
            "count": 2,
            "unrefreshed_servers": ["x"],
        },
    ) == {
        "tools": [{"name": "srv:t"}],
        "count": 2,
        "unrefreshed_servers": ["x"],
    }
    assert compact_native_structured_result(
        "list_agent_skills", {}, {"skills": [], "warnings": []}
    ) == {"skills": []}


def test_native_tool_history_message_compacts_non_error_and_preserves_errors() -> (
    None
):
    raw = {"entries": ["a.py"], "truncated": False}
    envelope = {
        "content": [{"type": "text", "text": json.dumps(raw)}],
        "structuredContent": raw,
    }
    msg = native_tool_history_message(
        "call_1",
        envelope,
        "openai",
        tool_name="list_files",
        arguments={"path": "."},
    )
    assert msg["content"] == 'Structured content: {"entries":["a.py"]}'

    # Non-JSON text fallback is preserved alongside compacted structured content.
    non_json_env = {
        "content": [{"type": "text", "text": "plain text summary"}],
        "structuredContent": raw,
    }
    msg_text = native_tool_history_message(
        "call_2",
        non_json_env,
        "openai",
        tool_name="list_files",
        arguments={},
    )
    assert "plain text summary" in msg_text["content"]
    assert '"truncated"' not in msg_text["content"]

    # Error envelopes are never compacted.
    err_env = {
        "isError": True,
        "content": [{"type": "text", "text": json.dumps(raw)}],
        "structuredContent": raw,
    }
    err_msg = native_tool_history_message(
        "call_3",
        err_env,
        "openai",
        tool_name="list_files",
        arguments={},
    )
    assert '"truncated":false' in err_msg["content"]
