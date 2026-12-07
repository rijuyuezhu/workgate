//! L1 WebUI Agent Bridge admin RPCs (`ui.skill.files`, `ui.mcp.test`, `ui.mcp.auth`).

use std::path::Path;

use serde_json::{json, Value};

use crate::agent_bridge::mcp::{handle_mcp_list_tools, StdioMcpRegistry};
use crate::agent_bridge::skills::handle_activate_agent_skill;
use crate::protocol::{ExecutorCommand, ExecutorResult};

pub async fn handle_ui_skill_files(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let activated = handle_activate_agent_skill(cmd, workdir).await;
    if !activated.ok {
        return activated;
    }
    let result = activated.result.unwrap_or(Value::Null);
    let name = result
        .get("name")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let files = result
        .get("related_files")
        .cloned()
        .unwrap_or_else(|| json!([]));
    ExecutorResult::ok(&cmd.id, json!({ "name": name, "files": files }))
}

pub async fn handle_ui_mcp_test(
    cmd: &ExecutorCommand,
    registry: &StdioMcpRegistry,
    workdir: &Path,
) -> ExecutorResult {
    let listed = handle_mcp_list_tools(cmd, registry, workdir).await;
    if !listed.ok {
        return listed;
    }
    let result = listed.result.unwrap_or(Value::Null);
    let tools = result
        .get("tools")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let server = cmd
        .args
        .get("server")
        .or_else(|| cmd.args.get("name"))
        .and_then(Value::as_str)
        .unwrap_or("");
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "ok": true,
            "server": server,
            "tool_count": tools.len(),
            "tools": tools,
        }),
    )
}

pub async fn handle_ui_mcp_auth(cmd: &ExecutorCommand) -> ExecutorResult {
    let server = cmd
        .args
        .get("server")
        .or_else(|| cmd.args.get("name"))
        .and_then(Value::as_str)
        .unwrap_or("");
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "server": server,
            "auth_mode": "stdio_local",
            "authenticated": true,
        }),
    )
}
