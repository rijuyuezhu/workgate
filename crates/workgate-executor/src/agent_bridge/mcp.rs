//! L1 executor-owned stdio MCP server registry and JSON-RPC 2.0 client.

use std::collections::BTreeMap;
use std::path::Path;
use std::process::Stdio;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::Command;
use tokio::time::timeout;

use crate::protocol::{ExecutorCommand, ExecutorResult};

const MCP_RPC_TIMEOUT_S: u64 = 30;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StdioMcpServerConfig {
    pub name: String,
    pub command: String,
    #[serde(default)]
    pub args: Vec<String>,
    #[serde(default)]
    pub env: BTreeMap<String, String>,
    #[serde(default = "default_true")]
    pub enabled: bool,
    #[serde(default, rename = "integrationId")]
    pub integration_id: String,
    #[serde(default)]
    pub revision: String,
}

fn default_true() -> bool {
    true
}

#[derive(Debug, Clone, Default)]
pub struct StdioMcpRegistry {
    servers: Arc<Mutex<BTreeMap<String, StdioMcpServerConfig>>>,
}

impl StdioMcpRegistry {
    pub fn new() -> Self {
        Self::default()
    }

    fn get(&self, name: &str) -> Option<StdioMcpServerConfig> {
        self.servers.lock().ok().and_then(|g| g.get(name).cloned())
    }

    fn list(&self) -> Vec<StdioMcpServerConfig> {
        self.servers
            .lock()
            .map(|g| g.values().cloned().collect())
            .unwrap_or_default()
    }
}

async fn stdio_jsonrpc_call(
    cfg: &StdioMcpServerConfig,
    workdir: &Path,
    method: &str,
    params: Value,
) -> Result<Value, String> {
    let mut child = Command::new(&cfg.command)
        .args(&cfg.args)
        .envs(&cfg.env)
        .current_dir(workdir)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|err| format!("failed to spawn stdio MCP '{}': {err}", cfg.name))?;

    let mut stdin = child
        .stdin
        .take()
        .ok_or_else(|| "stdio MCP stdin unavailable".to_string())?;
    let stdout = child
        .stdout
        .take()
        .ok_or_else(|| "stdio MCP stdout unavailable".to_string())?;
    let mut reader = BufReader::new(stdout);

    let init_req = json!({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": { "name": "workgate-executor-rs", "version": env!("CARGO_PKG_VERSION") }
        }
    });
    let init_notif = json!({
        "jsonrpc": "2.0",
        "method": "notifications/initialized",
        "params": {}
    });
    let call_req = json!({
        "jsonrpc": "2.0",
        "id": 2,
        "method": method,
        "params": params
    });

    let wire = format!("{init_req}\n{init_notif}\n{call_req}\n");
    stdin
        .write_all(wire.as_bytes())
        .await
        .map_err(|err| format!("failed to write to stdio MCP: {err}"))?;
    let _ = stdin.flush().await;
    drop(stdin);

    let read_future = async {
        let mut line = String::new();
        loop {
            line.clear();
            let n = reader
                .read_line(&mut line)
                .await
                .map_err(|err| format!("failed to read stdio MCP stdout: {err}"))?;
            if n == 0 {
                return Err("stdio MCP closed stdout before responding".to_string());
            }
            let Ok(msg) = serde_json::from_str::<Value>(line.trim()) else {
                continue;
            };
            if msg.get("id").and_then(Value::as_i64) == Some(2) {
                if let Some(err) = msg.get("error") {
                    return Err(format!("MCP JSON-RPC error: {err}"));
                }
                return Ok(msg.get("result").cloned().unwrap_or(Value::Null));
            }
        }
    };

    let res = timeout(Duration::from_secs(MCP_RPC_TIMEOUT_S), read_future)
        .await
        .map_err(|_| format!("stdio MCP '{}' timed out after {MCP_RPC_TIMEOUT_S}s", cfg.name))?;
    let _ = child.kill().await;
    res
}

fn compute_mcp_revision(s: &StdioMcpServerConfig) -> String {
    use sha2::{Digest, Sha256};
    let payload = json!({
        "name": s.name,
        "type": "stdio",
        "command": s.command,
        "args": s.args,
        "env": s.env,
        "enabled": s.enabled,
        "integrationId": s.integration_id,
    });
    let mut h = Sha256::new();
    h.update(payload.to_string().as_bytes());
    format!("{:x}", h.finalize())
}

fn server_to_json(s: &StdioMcpServerConfig) -> Value {
    json!({
        "name": s.name,
        "type": "stdio",
        "command": s.command,
        "args": s.args,
        "env": s.env,
        "enabled": s.enabled,
        "integrationId": s.integration_id,
        "revision": s.revision,
        "config": {
            "type": "stdio",
            "command": s.command,
            "args": s.args,
            "env": s.env,
            "enabled": s.enabled,
            "integrationId": s.integration_id,
        },
    })
}

pub async fn handle_mcp_list_servers(
    cmd: &ExecutorCommand,
    registry: &StdioMcpRegistry,
) -> ExecutorResult {
    let rows: Vec<Value> = registry.list().iter().map(server_to_json).collect();
    ExecutorResult::ok(&cmd.id, json!({ "servers": rows }))
}

pub async fn handle_mcp_manage(
    cmd: &ExecutorCommand,
    registry: &StdioMcpRegistry,
) -> ExecutorResult {
    let Some(action) = cmd.args.get("action").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "agent_mcp.manage requires action");
    };
    let expected_revision = cmd.args.get("expected_revision").and_then(Value::as_str);
    match action {
        "list" => handle_mcp_list_servers(cmd, registry).await,
        "get" => {
            let Some(name) = cmd.args.get("name").and_then(Value::as_str) else {
                return ExecutorResult::err(&cmd.id, "invalid_args", "get requires name");
            };
            match registry.get(name) {
                Some(cfg) => ExecutorResult::ok(&cmd.id, json!({ "server": server_to_json(&cfg) })),
                None => ExecutorResult::err_typed(
                    &cmd.id,
                    "KeyError",
                    format!("unknown MCP server: {name}"),
                ),
            }
        }
        "register" | "update" => {
            let Some(name) = cmd.args.get("name").and_then(Value::as_str) else {
                return ExecutorResult::err(&cmd.id, "invalid_args", format!("{action} requires name"));
            };
            let Some(cfg_val) = cmd.args.get("config").and_then(Value::as_object) else {
                return ExecutorResult::err(&cmd.id, "invalid_args", format!("{action} requires config"));
            };
            let Some(command) = cfg_val.get("command").and_then(Value::as_str) else {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", "stdio config requires command");
            };
            if command.trim().is_empty() {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", "stdio config requires non-empty command");
            }
            let args: Vec<String> = cfg_val
                .get("args")
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(Value::as_str)
                        .map(ToOwned::to_owned)
                        .collect()
                })
                .unwrap_or_default();
            let env: BTreeMap<String, String> = cfg_val
                .get("env")
                .and_then(Value::as_object)
                .map(|obj| {
                    obj.iter()
                        .filter_map(|(k, v)| v.as_str().map(|s| (k.clone(), s.to_string())))
                        .collect()
                })
                .unwrap_or_default();
            let enabled = cfg_val
                .get("enabled")
                .and_then(Value::as_bool)
                .unwrap_or(true);
            let provided_id = cfg_val
                .get("integrationId")
                .or_else(|| cfg_val.get("integration_id"))
                .and_then(Value::as_str)
                .map(ToOwned::to_owned);
            let mut guard = match registry.servers.lock() {
                Ok(g) => g,
                Err(_) => return ExecutorResult::err(&cmd.id, "internal_error", "lock poisoned"),
            };
            if action == "register" && guard.contains_key(name) {
                return ExecutorResult::err_typed(
                    &cmd.id,
                    "ValueError",
                    format!("MCP server already exists: {name}"),
                );
            }
            let integration_id = if action == "update" {
                let Some(existing) = guard.get(name) else {
                    return ExecutorResult::err_typed(
                        &cmd.id,
                        "KeyError",
                        format!("unknown MCP server: {name}"),
                    );
                };
                if let Some(exp) = expected_revision {
                    if existing.revision != exp {
                        return ExecutorResult::err_typed(
                            &cmd.id,
                            "ValueError",
                            format!("revision mismatch for MCP server: {name}"),
                        );
                    }
                }
                provided_id.unwrap_or_else(|| existing.integration_id.clone())
            } else {
                provided_id.unwrap_or_else(|| {
                    use std::sync::atomic::{AtomicU64, Ordering};
                    static NEXT_ID: AtomicU64 = AtomicU64::new(1);
                    let seq = NEXT_ID.fetch_add(1, Ordering::Relaxed);
                    let nanos = std::time::SystemTime::now()
                        .duration_since(std::time::UNIX_EPOCH)
                        .map(|d| d.as_nanos())
                        .unwrap_or(0);
                    format!("int_{nanos:x}_{seq}")
                })
            };
            let mut entry = StdioMcpServerConfig {
                name: name.to_string(),
                command: command.to_string(),
                args,
                env,
                enabled,
                integration_id,
                revision: String::new(),
            };
            entry.revision = compute_mcp_revision(&entry);
            guard.insert(name.to_string(), entry.clone());
            ExecutorResult::ok(
                &cmd.id,
                json!({ "status": action, "server": server_to_json(&entry) }),
            )
        }
        "enable" | "disable" => {
            let Some(name) = cmd.args.get("name").and_then(Value::as_str) else {
                return ExecutorResult::err(&cmd.id, "invalid_args", format!("{action} requires name"));
            };
            let flag = action == "enable";
            if let Ok(mut guard) = registry.servers.lock() {
                if let Some(s) = guard.get_mut(name) {
                    if let Some(exp) = expected_revision {
                        if s.revision != exp {
                            return ExecutorResult::err_typed(
                                &cmd.id,
                                "ValueError",
                                format!("revision mismatch for MCP server: {name}"),
                            );
                        }
                    }
                    s.enabled = flag;
                    s.revision = compute_mcp_revision(s);
                    return ExecutorResult::ok(
                        &cmd.id,
                        json!({ "name": name, "enabled": flag, "server": server_to_json(s) }),
                    );
                }
            }
            ExecutorResult::err_typed(
                &cmd.id,
                "KeyError",
                format!("unknown MCP server: {name}"),
            )
        }
        "remove" => {
            let Some(name) = cmd.args.get("name").and_then(Value::as_str) else {
                return ExecutorResult::err(&cmd.id, "invalid_args", "remove requires name");
            };
            let mut guard = match registry.servers.lock() {
                Ok(g) => g,
                Err(_) => return ExecutorResult::err(&cmd.id, "internal_error", "lock poisoned"),
            };
            let Some(existing) = guard.get(name) else {
                return ExecutorResult::err_typed(
                    &cmd.id,
                    "KeyError",
                    format!("unknown MCP server: {name}"),
                );
            };
            if let Some(exp) = expected_revision {
                if existing.revision != exp {
                    return ExecutorResult::err_typed(
                        &cmd.id,
                        "ValueError",
                        format!("revision mismatch for MCP server: {name}"),
                    );
                }
            }
            guard.remove(name);
            ExecutorResult::ok(&cmd.id, json!({ "name": name, "removed": true }))
        }
        other => ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            format!("unsupported agent_mcp.manage action: {other}"),
        ),
    }
}

pub async fn handle_mcp_list_tools(
    cmd: &ExecutorCommand,
    registry: &StdioMcpRegistry,
    workdir: &Path,
) -> ExecutorResult {
    let filter_server = cmd.args.get("server").and_then(Value::as_str);
    let mut all_tools: Vec<Value> = Vec::new();
    for cfg in registry.list() {
        if !cfg.enabled {
            continue;
        }
        if let Some(target) = filter_server {
            if cfg.name != target {
                continue;
            }
        }
        match stdio_jsonrpc_call(&cfg, workdir, "tools/list", json!({})).await {
            Ok(result) => {
                if let Some(tools) = result.get("tools").and_then(Value::as_array) {
                    for tool in tools {
                        let mut item = tool.clone();
                        if let Some(obj) = item.as_object_mut() {
                            obj.insert("server".into(), json!(cfg.name));
                        }
                        all_tools.push(item);
                    }
                }
            }
            Err(err) => {
                if filter_server.is_some() {
                    return ExecutorResult::err(&cmd.id, "mcp_error", err);
                }
            }
        }
    }
    ExecutorResult::ok(&cmd.id, json!({ "tools": all_tools }))
}

pub async fn handle_mcp_call_tool(
    cmd: &ExecutorCommand,
    registry: &StdioMcpRegistry,
    workdir: &Path,
) -> ExecutorResult {
    let Some(server) = cmd.args.get("server").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "agent_mcp.call_tool requires server");
    };
    let Some(tool) = cmd.args.get("tool").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "agent_mcp.call_tool requires tool");
    };
    let Some(cfg) = registry.get(server) else {
        return ExecutorResult::err(&cmd.id, "not_found", format!("unknown MCP server: {server}"));
    };
    if !cfg.enabled {
        return ExecutorResult::err(&cmd.id, "disabled", format!("MCP server '{server}' is disabled"));
    }
    let arguments = cmd.args.get("args").cloned().unwrap_or_else(|| json!({}));
    match stdio_jsonrpc_call(
        &cfg,
        workdir,
        "tools/call",
        json!({ "name": tool, "arguments": arguments }),
    )
    .await
    {
        Ok(result) => ExecutorResult::ok(&cmd.id, result),
        Err(err) => ExecutorResult::err(&cmd.id, "mcp_error", err),
    }
}
