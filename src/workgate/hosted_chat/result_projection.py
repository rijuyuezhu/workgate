"""UTF-16 model-only result compaction from pinned upstream approval_runtime.py."""


def truncate_approval_result(content: str, max_chars: int) -> str:
    """Port SDK truncateToolResultContent, including UTF-16-safe boundaries."""
    max_chars = max(0, max_chars)
    encoded = content.encode("utf-16-le", errors="surrogatepass")
    if len(encoded) // 2 <= max_chars:
        return content
    units = "".join(
        chr(int.from_bytes(encoded[index : index + 2], "little"))
        for index in range(0, len(encoded), 2)
    )

    def sliced(start: int, end: int | None = None) -> str:
        value = units[start:end]
        if value and 0xDC00 <= ord(value[0]) <= 0xDFFF:
            value = value[1:]
        if value and 0xD800 <= ord(value[-1]) <= 0xDBFF:
            value = value[:-1]
        return b"".join(
            ord(unit).to_bytes(2, "little") for unit in value
        ).decode("utf-16-le", errors="surrogatepass")

    indicator = f"\n\n… [truncated: {len(units)} chars exceeded {max_chars} limit] …\n\n"
    available = max_chars - len(indicator)
    if available <= 0:
        return sliced(0, max_chars)
    if available < 200:
        return sliced(0, available) + indicator.rstrip()
    # Math.ceil(available * .7), expressed with integer arithmetic.
    head_size = (available * 7 + 9) // 10
    tail_size = available - head_size
    head_end = head_size
    head_newline = units.rfind("\n", 0, head_size + 1)
    if head_newline > head_size - 200 and head_newline > 0:
        head_end = head_newline
    tail_start = len(units) - tail_size
    tail_newline = units.find("\n", tail_start)
    if tail_newline > 0 and tail_newline < tail_start + 200:
        tail_start = tail_newline + 1
    return sliced(0, head_end) + indicator + sliced(tail_start)


def _omit_defaults(
    row: dict[str, object], defaults: dict[str, object]
) -> dict[str, object]:
    return {
        key: value
        for key, value in row.items()
        if key not in defaults
        or type(value) is not type(defaults[key])
        or value != defaults[key]
    }


def _without(row: dict[str, object], *keys: str) -> dict[str, object]:
    return {key: value for key, value in row.items() if key not in keys}


def _compact_executor_row(row: object) -> object:
    if not isinstance(row, dict):
        return row
    compacted = _without(row, "capabilities")
    if compacted.get("queued_commands") == 0:
        compacted = _omit_defaults(
            compacted,
            {
                "queued_commands": 0,
                "offered_commands": 0,
                "draining": False,
                "session_admission_reasons": [],
            },
        )
    return compacted


def compact_native_structured_result(
    tool_name: str | None,
    arguments: dict[str, object] | None,
    structured: object,
) -> object:
    """Trim redundant default metadata from known native tool results for model history."""
    if not tool_name or not isinstance(structured, dict):
        return structured
    args = arguments or {}
    if args.get("verbose") is True:
        return structured

    data = dict(structured)
    if tool_name == "executor":
        if isinstance(data.get("executors"), list):
            data["executors"] = [
                _compact_executor_row(row) for row in data["executors"]
            ]
        if isinstance(data.get("executor"), dict):
            data["executor"] = _compact_executor_row(data["executor"])
        return data
    if tool_name in {"list_files", "tree_view"}:
        return _omit_defaults(data, {"truncated": False})
    if tool_name == "search":
        return _omit_defaults(data, {"truncated": False, "stderr": ""})
    if tool_name == "list_persistent_shells" and isinstance(
        data.get("shells"), list
    ):
        data["shells"] = [
            _without(row, "backend") if isinstance(row, dict) else row
            for row in data["shells"]
        ]
        return data
    if tool_name == "read_persistent_shell_output":
        if data.get("shell_id") == args.get("shell_id"):
            return _without(data, "shell_id")
        return data
    if tool_name == "kill_persistent_shell" and data.get("killed") is True:
        return _omit_defaults(data, {"stderr": ""})
    if tool_name in {"browser_snapshot", "browser_act"}:
        return _omit_defaults(
            data,
            {
                "errors": [],
                "network": [],
                "text_truncated": False,
                "screenshot_path": None,
            },
        )
    if tool_name == "search_agent_mcp_tools":
        tools = data.get("tools")
        if isinstance(tools, list) and data.get("count") == len(tools):
            data = _without(data, "count")
        return _omit_defaults(data, {"unrefreshed_servers": []})
    if tool_name == "list_agent_skills":
        return _omit_defaults(data, {"warnings": []})
    return structured
