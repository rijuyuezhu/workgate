import json
from pathlib import Path
from urllib.parse import urlencode

import httpx
from playwright.sync_api import expect
from tests.e2e.browser.harness import PROJECT_ROOT, BrowserHarness

_LIVE_WORKSPACE_HTML = (
    PROJECT_ROOT
    / "packages"
    / "workgate-control"
    / "src"
    / "workgate_control"
    / "control"
    / "mcp"
    / "live_workspace.html"
)


def _snapshot(*, status: str = "active") -> dict:
    actions = {
        "active": ["block", "cancel", "next_instruction"],
        "blocked": ["resume", "cancel", "next_instruction"],
        "completed": ["resume"],
        "cancelled": [],
    }.get(status, [])
    session = {
        "session_id": "sess_browser_live",
        "label": "Browser execution",
        "executor_id": "exec_browser",
        "executor_name": "browser-loopback",
        "workdir": "/workspace/demo",
        "status": "active",
        "availability": "available",
        "created_at": 1.0,
        "updated_at": 2.0,
        "last_active_at": 2.0,
    }
    return {
        "version": 2,
        "task": {
            "version": 2,
            "task_id": "task_browser_live",
            "session_ids": ["sess_browser_live"],
            "created_at": 1.0,
            "updated_at": 2.0,
            "label": "Browser handoff",
            "objective": "Review the Live Workspace safely",
            "status": status,
            "progress": {
                "summary": "Browser E2E is exercising the real App asset.",
                "findings": ["The standard App bridge is connected."],
                "blockers": ["A synthetic browser blocker."],
                "next_action": "Verify controls.",
            },
            "plan": {
                "steps": [
                    {
                        "id": "browser",
                        "content": "Exercise the MCP App",
                        "status": "in_progress",
                        "priority": "high",
                    }
                ]
            },
        },
        "sessions": [session],
        "session": session,
        "task_control_actions": actions,
        "task_controls_message": None,
        "continuation": {
            "eligible": False,
            "pending": False,
            "pending_expires_at": None,
            "attempt_count": 0,
            "max_attempts": 10,
            "due_at": 4_102_444_800.0,
            "exhausted": False,
        },
        "jobs": [
            {
                "job_id": "job_browser",
                "kind": "shell",
                "name": "pytest",
                "status": "running",
                "cwd": "/workspace/demo",
                "created_at": 1.0,
                "updated_at": 2.0,
                "completed_at": None,
                "attempts": 1,
            }
        ],
        "jobs_message": None,
        "shells": [
            {
                "shell_id": "shell_browser",
                "name": "dev",
                "cwd": "/workspace/demo",
                "backend": "tmux",
            }
        ],
        "shells_message": None,
        "activity": [
            {
                "id": "audit_browser",
                "ts": 2.0,
                "event": "tool_call",
                "tool": "bash",
                "operation": "execute",
                "session": "sess_browser_live",
                "ok": True,
                "duration_ms": 9.0,
                # Deliberately hostile extra fields: the App must never render them.
                "args": {"command": "printf browser-super-secret"},
                "result": {"stdout": "browser-super-secret"},
            }
        ],
        "links": {
            "tasks": "https://workgate.example/ui?task_id=task_browser_live&session_id=sess_browser_live&executor_id=exec_browser#tasks",
            "files": "https://workgate.example/ui?task_id=task_browser_live&session_id=sess_browser_live&executor_id=exec_browser&workdir=%2Fworkspace%2Fdemo#files",
            "terminals": "https://workgate.example/ui?task_id=task_browser_live&session_id=sess_browser_live&executor_id=exec_browser&shell_id=shell_browser#terminals",
            "audit": "https://workgate.example/ui?task_id=task_browser_live&session_id=sess_browser_live&executor_id=exec_browser#audit",
        },
    }


def _mock_host_html(path: Path) -> str:
    html = path.read_text(encoding="utf-8")
    initial = _snapshot()
    blocked = _snapshot(status="blocked")
    refreshed = _snapshot(status="blocked")
    due = _snapshot()
    due["continuation"]["eligible"] = True
    due["continuation"]["due_at"] = 1.0
    mock = f"""
<script>
window.__liveCalls = [];
const __initial = {json.dumps(initial)};
const __blocked = {json.dumps(blocked)};
const __refreshed = {json.dumps(refreshed)};
const __due = {json.dumps(due)};
window.__dueSnapshot = __due;
function __hostPost(message) {{
  window.postMessage(message, "*");
}}
window.addEventListener("message", (event) => {{
  const message = event.data;
  if (!message || message.jsonrpc !== "2.0" || !message.method) return;
  window.__liveCalls.push({{ name: message.method, args: message.params || {{}} }});
  if (message.method === "ui/initialize") {{
    __hostPost({{
      jsonrpc: "2.0",
      id: message.id,
      result: {{
        protocolVersion: "2026-01-26",
        hostInfo: {{ name: "browser-e2e", version: "1" }},
        hostCapabilities: {{}},
        hostContext: {{}},
      }},
    }});
    return;
  }}
  if (message.method === "ui/notifications/initialized") {{
    __hostPost({{
      jsonrpc: "2.0",
      method: "ui/notifications/tool-result",
      params: {{ content: [], structuredContent: __initial }},
    }});
    return;
  }}
  if (message.method === "tools/call") {{
    const name = message.params.name;
    const args = message.params.arguments || {{}};
    let result;
    if (name === "workspace_task_control") result = {{ content: [], structuredContent: __blocked }};
    else if (name === "workspace_snapshot") result = {{ content: [], structuredContent: __refreshed }};
    else if (name === "workspace_continuation") {{
      const continuation = {{ ...__due.continuation }};
      let structuredContent;
      if (args.action === "claim") {{
        continuation.eligible = false;
        continuation.pending = true;
        structuredContent = {{
          action: "claim", task: __due.task, continuation,
          claim_id: "c_browser_live", claimed: true,
        }};
      }} else if (args.action === "validate") {{
        continuation.eligible = false;
        continuation.pending = true;
        continuation.attempt_count = 1;
        structuredContent = {{
          action: "validate", task: __due.task, continuation,
          claim_id: args.claim_id, valid: true,
        }};
      }} else {{
        continuation.eligible = false;
        continuation.pending = false;
        continuation.attempt_count = 1;
        continuation.due_at = 4102444800;
        structuredContent = {{
          action: "report", task: __due.task, continuation,
          reported: true, accepted: args.accepted === true,
        }};
      }}
      result = {{ content: [], structuredContent }};
    }}
    else if (name === "workspace_end") result = {{ content: [], structuredContent: {{ session_id: args.session_id, ended: true }} }};
    else result = {{ content: [{{ type: "text", text: "unexpected tool " + name }}], isError: true }};
    __hostPost({{ jsonrpc: "2.0", id: message.id, result }});
    return;
  }}
  if (message.method === "ui/open-link") {{
    __hostPost({{ jsonrpc: "2.0", id: message.id, result: {{}} }});
    return;
  }}
  if (message.method === "ui/message") {{
    __hostPost({{ jsonrpc: "2.0", id: message.id, result: {{}} }});
  }}
}});
</script>
"""
    marker = "<script>\n(() => {"
    assert marker in html
    return html.replace(marker, mock + marker, 1)


def _mock_openai_host_html(
    *,
    widget_state: dict | None = None,
    tool_output: dict | None = None,
    session_ended: bool = False,
) -> str:
    html = _LIVE_WORKSPACE_HTML.read_text(encoding="utf-8")
    mock = f"""
<script>
window.__liveCalls = [];
window.openai = {{
  widgetState: {json.dumps(widget_state)},
  toolOutput: {json.dumps(tool_output)},
  setWidgetState(state) {{ this.widgetState = state; }},
  async callTool(name, args) {{
    window.__liveCalls.push({{ name, args }});
    if ({json.dumps(session_ended)}) return {{
      isError: true,
      content: [{{ type: "text", text: "Saved Workgate session has ended" }}],
    }};
    if (name !== "workspace_snapshot" || args.task_id !== "task_browser_live" ||
        args.session_id !== "sess_browser_live") throw Error("Unexpected session binding");
    return {{ structuredContent: {json.dumps(_snapshot())} }};
  }},
}};
</script>
"""
    return html.replace("<script>\n(() => {", mock + "<script>\n(() => {", 1)


def run_live_workspace_remount(harness: BrowserHarness) -> None:
    context = harness.browser.new_context()
    page = context.new_page()
    try:
        # The first mount saves only an explicitly selected Workgate session.
        page.set_content(_mock_openai_host_html(tool_output=_snapshot()))
        expect(page.locator("#title")).to_have_text("Browser handoff")
        saved = page.evaluate("window.openai.widgetState")
        assert saved["workgateLiveWorkspace"] == {
            "task_id": "task_browser_live",
            "session_id": "sess_browser_live",
        }

        # Remount with the tool result gone: exact identity, canonical snapshot.
        page.goto("about:blank")
        page.set_content(_mock_openai_host_html(widget_state=saved))
        expect(page.locator("#title")).to_have_text("Browser handoff")
        assert page.evaluate("window.__liveCalls") == [
            {
                "name": "workspace_snapshot",
                "args": saved["workgateLiveWorkspace"],
            }
        ]

        # An ended session never falls back to another attached session.
        page.goto("about:blank")
        page.set_content(
            _mock_openai_host_html(widget_state=saved, session_ended=True)
        )
        expect(page.locator("#status")).to_contain_text(
            "Saved Workgate session has ended"
        )
        expect(page.locator("#title")).to_have_text("Live Workspace")

        # No explicit host identity means no tool call or implicit session.
        page.goto("about:blank")
        page.set_content(_mock_openai_host_html())
        expect(page.locator("#status")).to_contain_text(
            "No original snapshot or host-persisted Workgate session identity"
        )
        assert page.evaluate("window.__liveCalls") == []
        # Task-only output must clear an older selected-session identity.
        task_only = _snapshot()
        task_only["session"] = None
        page.goto("about:blank")
        page.set_content(
            _mock_openai_host_html(widget_state=saved, tool_output=task_only)
        )
        expect(page.locator("#title")).to_have_text("Browser handoff")
        assert (
            page.evaluate("window.openai.widgetState.workgateLiveWorkspace")
            is None
        )
    finally:
        context.close()


def run_live_workspace(harness: BrowserHarness) -> None:
    # The App is an authenticated MCP surface; it must not accidentally become
    # a public route just because the resource itself is HTML.
    response = httpx.post(
        f"{harness.base_url}/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "browser-e2e", "version": "1"},
            },
        },
        timeout=5,
    )
    assert response.status_code == 401
    assert "bearer" in response.headers.get("www-authenticate", "").lower()

    context = harness.browser.new_context(
        viewport={"width": 390, "height": 844}
    )
    page = context.new_page()
    console_errors: list[str] = []
    page_errors: list[str] = []
    page.on(
        "console",
        lambda message: (
            console_errors.append(message.text)
            if message.type == "error"
            else None
        ),
    )
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    try:
        page.set_content(
            _mock_host_html(_LIVE_WORKSPACE_HTML), wait_until="load"
        )

        expect(page.locator("#title")).to_have_text("Browser handoff")
        expect(page.locator("#availability")).to_have_text("available")
        expect(page.locator("#objective")).to_contain_text(
            "Review the Live Workspace"
        )
        expect(page.locator("#progress")).to_contain_text("Browser E2E")
        expect(page.locator("#next-action")).to_contain_text("Verify controls")
        expect(page.locator("#findings")).to_contain_text("standard App bridge")
        expect(page.locator("#blockers")).to_contain_text(
            "synthetic browser blocker"
        )
        expect(page.locator("#jobs")).to_contain_text("pytest")
        expect(page.locator("#shells")).to_contain_text("dev")
        expect(page.locator("#activity")).to_contain_text("tool_call")
        expect(page.get_by_role("link", name="Tasks")).to_have_attribute(
            "href",
            "https://workgate.example/ui?task_id=task_browser_live&session_id=sess_browser_live&executor_id=exec_browser#tasks",
        )
        expect(page.get_by_role("link", name="Files")).to_have_attribute(
            "href",
            "https://workgate.example/ui?task_id=task_browser_live&session_id=sess_browser_live&executor_id=exec_browser&workdir=%2Fworkspace%2Fdemo#files",
        )
        expect(page.get_by_role("link", name="Terminals")).to_have_attribute(
            "href",
            "https://workgate.example/ui?task_id=task_browser_live&session_id=sess_browser_live&executor_id=exec_browser&shell_id=shell_browser#terminals",
        )
        expect(page.get_by_role("link", name="Audit")).to_have_attribute(
            "href",
            "https://workgate.example/ui?task_id=task_browser_live&session_id=sess_browser_live&executor_id=exec_browser#audit",
        )
        assert "browser-super-secret" not in page.locator("body").inner_text()

        page.evaluate(
            """window.postMessage({
                jsonrpc: "2.0",
                method: "ui/notifications/tool-result",
                params: {
                    structuredContent: {
                        task: {
                            task_id: "task_other",
                            label: "wrong task"
                        }
                    }
                }
            }, "*")"""
        )
        expect(page.locator("#session-id")).to_have_text(
            "Selected session: sess_browser_live"
        )
        expect(page.locator("#title")).to_have_text("Browser handoff")
        expect(page.locator("#status")).to_have_text(
            "Ignored snapshot for a different task."
        )

        calls = page.evaluate("window.__liveCalls")
        assert calls[0]["name"] == "ui/initialize"
        assert calls[0]["args"]["protocolVersion"] == "2026-01-26"
        assert any(
            call.get("name") == "ui/notifications/initialized" for call in calls
        )

        # An idle active task uses the real MCP Apps host-message path. The
        # continuation is task-scoped; concrete execution identity must not
        # leak into the synthetic user turn.
        page.evaluate(
            """window.postMessage({
                jsonrpc: "2.0",
                method: "ui/notifications/tool-result",
                params: { content: [], structuredContent: window.__dueSnapshot }
            }, "*")"""
        )
        page.wait_for_function(
            """() => window.__liveCalls.some((call) => call.name === "ui/message")"""
        )
        calls = page.evaluate("window.__liveCalls")
        continuation_calls = [
            call["args"]["arguments"]
            for call in calls
            if call.get("name") == "tools/call"
            and call.get("args", {}).get("name") == "workspace_continuation"
        ]
        assert [call["action"] for call in continuation_calls] == [
            "claim",
            "validate",
            "report",
        ]
        assert "claim_id" not in continuation_calls[0]
        assert all(
            call["task_id"] == "task_browser_live"
            for call in continuation_calls
        )
        host_messages = [
            call for call in calls if call.get("name") == "ui/message"
        ]
        assert len(host_messages) == 1
        prompt = host_messages[0]["args"]["content"][0]["text"]
        assert "task_browser_live" in prompt
        assert "sess_browser_live" not in prompt
        assert "exec_browser" not in prompt
        assert "/workspace/demo" not in prompt
        assert "explicit session_id" in prompt
        expect(page.locator("#status")).to_have_text(
            "Automatic task continuation sent to the host."
        )

        # A freshly opened Workspace must respect another page's durable
        # pending claim until its server-side TTL expires; it must not need
        # browser storage to suppress a duplicate host message.
        continuation_calls_before = len(
            [
                call
                for call in page.evaluate("window.__liveCalls")
                if call.get("name") == "tools/call"
                and call.get("args", {}).get("name") == "workspace_continuation"
            ]
        )
        page.evaluate(
            """(() => {
                const pending = structuredClone(window.__dueSnapshot);
                pending.continuation.eligible = false;
                pending.continuation.pending = true;
                pending.continuation.pending_expires_at = Date.now() / 1000 + 300;
                window.postMessage({
                    jsonrpc: "2.0",
                    method: "ui/notifications/tool-result",
                    params: {content: [], structuredContent: pending}
                }, "*");
            })()"""
        )
        page.wait_for_timeout(100)
        calls = page.evaluate("window.__liveCalls")
        assert (
            len([call for call in calls if call.get("name") == "ui/message"])
            == 1
        )
        assert (
            len(
                [
                    call
                    for call in calls
                    if call.get("name") == "tools/call"
                    and call.get("args", {}).get("name")
                    == "workspace_continuation"
                ]
            )
            == continuation_calls_before
        )

        # The compact App should actually collapse to one column on a phone.
        cards = page.locator(".grid > .card")
        first = cards.nth(0).bounding_box()
        second = cards.nth(1).bounding_box()
        assert first is not None and second is not None
        assert abs(first["x"] - second["x"]) < 2
        assert second["y"] > first["y"]

        page.get_by_role("button", name="Block / pause").click()
        expect(page.locator("#task-status")).to_have_text("task: blocked")
        calls = page.evaluate("window.__liveCalls")
        task_calls = [
            call
            for call in calls
            if call.get("name") == "tools/call"
            and call.get("args", {}).get("name") == "workspace_task_control"
        ]
        assert task_calls == [
            {
                "name": "tools/call",
                "args": {
                    "name": "workspace_task_control",
                    "arguments": {
                        "task_id": "task_browser_live",
                        "session_id": "sess_browser_live",
                        "action": "block",
                    },
                },
            }
        ]

        page.get_by_role("button", name="Refresh").click()
        expect(page.locator("#status")).to_have_text("Updated from Workgate.")
        calls = page.evaluate("window.__liveCalls")
        snapshot_calls = [
            call
            for call in calls
            if call.get("name") == "tools/call"
            and call.get("args", {}).get("name") == "workspace_snapshot"
        ]
        assert len(snapshot_calls) == 1
        assert snapshot_calls[0]["args"]["arguments"] == {
            "task_id": "task_browser_live",
            "session_id": "sess_browser_live",
        }

        # Wrong confirmation is rejected locally and never reaches the tool.
        page.locator("#end-confirm").fill("sess_wrong")
        page.get_by_role("button", name="End session").click()
        calls = page.evaluate("window.__liveCalls")
        assert not any(
            call.get("name") == "tools/call"
            and call.get("args", {}).get("name") == "workspace_end"
            for call in calls
        )
        expect(page.locator("#status")).to_contain_text(
            "does not exactly match"
        )

        # Exact confirmation sends the task identity plus the explicit selected session.
        page.locator("#end-confirm").fill("sess_browser_live")
        page.get_by_role("button", name="End session").click()
        expect(page.locator("#status")).to_have_text("Execution session ended.")
        calls = page.evaluate("window.__liveCalls")
        end_calls = [
            call
            for call in calls
            if call.get("name") == "tools/call"
            and call.get("args", {}).get("name") == "workspace_end"
        ]
        assert end_calls == [
            {
                "name": "tools/call",
                "args": {
                    "name": "workspace_end",
                    "arguments": {
                        "task_id": "task_browser_live",
                        "session_id": "sess_browser_live",
                        "confirm_session_id": "sess_browser_live",
                    },
                },
            }
        ]

        # A host teardown closes the App bridge and prevents later user refreshes.
        tool_calls_before_teardown = page.evaluate(
            "window.__liveCalls.filter((call) => call.name === 'tools/call').length"
        )
        page.evaluate(
            """window.postMessage({
                jsonrpc: "2.0",
                id: 9001,
                method: "ui/resource-teardown",
                params: {}
            }, "*")"""
        )
        page.get_by_role("button", name="Refresh").click()
        page.wait_for_timeout(50)
        assert (
            page.evaluate(
                "window.__liveCalls.filter((call) => call.name === 'tools/call').length"
            )
            == tool_calls_before_teardown
        )

        assert not console_errors
        assert not page_errors

        # Preserve Live Workspace identity through a first-time WebUI OAuth
        # round trip. The callback must restore the original deep link rather
        # than dropping back to an unscoped overview.
        oauth_query = urlencode(
            {
                "session_id": "sess_oauth_deep_link",
                "executor_id": harness.executor_id,
                "workdir": ".",
            }
        )
        return_url = f"{harness.base_url}/ui?{oauth_query}#files"
        response = page.goto(return_url, wait_until="domcontentloaded")
        assert response is not None and response.status == 200
        expect(page.locator("#auth-panel")).to_be_visible()
        page.locator("#oauth-login").click()
        page.wait_for_url("**/oauth/authorize?*")
        page.locator('input[name="pin"]').fill(harness.admin_pin)
        page.get_by_role("button", name="Approve").click()
        page.wait_for_url("**/ui/callback?*")
        expect(page.locator("#connection-state")).to_have_text("Connected")
        expect(page).to_have_url(return_url)
        expect(page.locator("#page-title")).to_have_text("Files")
    finally:
        context.close()
