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
    pub env: BTreeMap<String, Value>,
    #[serde(default = "default_true")]
    pub enabled: bool,
    #[serde(default = "default_auth")]
    pub auth: Value,
    #[serde(default, rename = "integrationId")]
    pub integration_id: String,
    #[serde(default)]
    pub revision: String,
}

fn default_true() -> bool {
    true
}

fn default_auth() -> Value {
    json!({ "mode": "none", "scopes": [] })
}

fn disk_config_enabled() -> bool {
    ["WORKGATE_AGENT_CONFIG_DIR", "XDG_CONFIG_HOME"]
        .iter()
        .any(|k| std::env::var(k).ok().is_some_and(|s| !s.trim().is_empty()))
}

pub fn load_disk_servers() -> BTreeMap<String, StdioMcpServerConfig> {
    let mut out = BTreeMap::new();
    let path = crate::agent_bridge::skills::agent_config_root().join("config.json");
    let Ok(val) = std::fs::read_to_string(&path).ok().and_then(|s| serde_json::from_str::<Value>(&s).ok()).ok_or(()) else {
        return out;
    };
    let Some(map) = val.get("mcpServers").or_else(|| val.get("mcp_servers")).and_then(Value::as_object) else {
        return out;
    };
    for (name, item) in map {
        let Some(obj) = item.as_object() else { continue; };
        if obj.get("type").and_then(Value::as_str).unwrap_or("stdio") != "stdio" { continue; }
        let Some(command) = obj.get("command").and_then(Value::as_str).filter(|c| !c.trim().is_empty()) else { continue; };
        let args = obj.get("args").and_then(Value::as_array).map(|a| a.iter().filter_map(Value::as_str).map(str::to_string).collect()).unwrap_or_default();
        let env = obj.get("env").and_then(Value::as_object).map(|e| e.iter().map(|(k, v)| (k.clone(), v.clone())).collect()).unwrap_or_default();
        let enabled = obj.get("enabled").and_then(Value::as_bool).unwrap_or(true);
        let auth = obj.get("auth").cloned().unwrap_or_else(default_auth);
        let integration_id = obj.get("integrationId").or_else(|| obj.get("integration_id")).and_then(Value::as_str).unwrap_or("").to_string();
        let mut cfg = StdioMcpServerConfig {
            name: name.clone(), command: command.to_string(), args, env, enabled, auth, integration_id, revision: String::new(),
        };
        cfg.revision = compute_mcp_revision(&cfg);
        out.insert(name.clone(), cfg);
    }
    out
}

pub fn load_disk_server(name: &str) -> Option<StdioMcpServerConfig> {
    load_disk_servers().remove(name)
}

fn save_disk_server(name: &str, cfg: Option<&StdioMcpServerConfig>) {
    if !disk_config_enabled() { return; }
    let dir = crate::agent_bridge::skills::agent_config_root();
    let _ = std::fs::create_dir_all(&dir);
    let path = dir.join("config.json");
    let mut val: Value = std::fs::read_to_string(&path).ok().and_then(|s| serde_json::from_str(&s).ok()).unwrap_or_else(|| json!({ "version": 1 }));
    if let Some(obj) = val.as_object_mut() {
        obj.entry("version").or_insert(json!(1));
        if let Some(sm) = obj.entry("mcpServers").or_insert_with(|| json!({})).as_object_mut() {
            if let Some(s) = cfg {
                let mut row = json!({ "type": "stdio", "command": s.command, "args": s.args, "env": s.env, "enabled": s.enabled, "auth": s.auth });
                if !s.integration_id.is_empty() {
                    if let Some(ro) = row.as_object_mut() { ro.insert("integrationId".into(), json!(s.integration_id)); }
                }
                sm.insert(name.to_string(), row);
            } else {
                sm.remove(name);
            }
        }
    }
    if let Ok(text) = serde_json::to_string_pretty(&val) {
        let _ = std::fs::write(&path, format!("{text}\n"));
    }
}

#[derive(Debug, Clone, Default)]
pub struct StdioMcpRegistry {
    servers: Arc<Mutex<BTreeMap<String, StdioMcpServerConfig>>>,
}

impl StdioMcpRegistry {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn get_effective(&self, name: &str) -> Option<StdioMcpServerConfig> {
        if disk_config_enabled() {
            if let Some(s) = load_disk_server(name) {
                return Some(s);
            }
        }
        self.servers.lock().ok().and_then(|g| g.get(name).cloned())
    }

    pub fn list_effective(&self) -> Vec<StdioMcpServerConfig> {
        let mut merged = if disk_config_enabled() {
            load_disk_servers()
        } else {
            BTreeMap::new()
        };
        if let Ok(g) = self.servers.lock() {
            for (k, v) in g.iter() {
                merged.entry(k.clone()).or_insert_with(|| v.clone());
            }
        }
        merged.into_values().collect()
    }
}

async fn stdio_jsonrpc_call(
    cfg: &StdioMcpServerConfig,
    workdir: &Path,
    method: &str,
    params: Value,
) -> Result<Value, String> {
    let mut resolved_env: BTreeMap<String, String> = BTreeMap::new();
    for (k, v) in &cfg.env {
        if let Some(s) = v.as_str() {
            resolved_env.insert(k.clone(), s.to_string());
        } else if let Some(sec_name) = v.as_object().and_then(|o| o.get("secret")).and_then(Value::as_str) {
            let secret_val = crate::agent_bridge::ui_admin::lookup_secret(
                &cfg.integration_id,
                &cfg.name,
                sec_name,
            )
            .ok_or_else(|| format!("missing Agent Bridge secret '{sec_name}' for server '{}'", cfg.name))?;
            resolved_env.insert(k.clone(), secret_val);
        }
    }
    let mut child = Command::new(&cfg.command)
        .args(&cfg.args)
        .envs(&resolved_env)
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
    drop(stdin);
    let _ = child.kill().await;
    res
}

fn compute_mcp_revision(s: &StdioMcpServerConfig) -> String {
    use sha2::{Digest, Sha256};
    let payload = json!({
        "name": s.name, "type": "stdio", "command": s.command,
        "args": s.args, "env": s.env, "enabled": s.enabled,
        "auth": s.auth, "integrationId": s.integration_id,
    });
    let mut h = Sha256::new();
    h.update(payload.to_string().as_bytes());
    format!("{:x}", h.finalize())
}

fn server_to_json(s: &StdioMcpServerConfig, include_auth_flag: bool) -> Value {
    let safe_env: serde_json::Map<String, Value> = s
        .env
        .iter()
        .map(|(k, v)| {
            let safe = if v.as_object().and_then(|o| o.get("secret")).is_some() {
                v.clone()
            } else {
                json!("<redacted>")
            };
            (k.clone(), safe)
        })
        .collect();
    let mut row = json!({
        "name": s.name, "type": "stdio", "enabled": s.enabled,
        "revision": s.revision,
        "integrationId": if s.integration_id.is_empty() { Value::Null } else { json!(s.integration_id) },
        "auth": s.auth, "env": safe_env, "headers": {},
        "command": s.command, "args": s.args,
    });
    if include_auth_flag && s.enabled {
        let mode = s.auth.get("mode").and_then(Value::as_str).unwrap_or("none");
        if mode != "none" {
            let st = crate::agent_bridge::ui_admin::mcp_auth_status_for(s);
            if let Some(obj) = row.as_object_mut() {
                obj.insert("auth_authorized".into(), st["authorized"].clone());
            }
        }
    }
    row
}

fn editable_config_json(s: &StdioMcpServerConfig) -> Value {
    let mut cfg = json!({
        "type": "stdio", "command": s.command, "args": s.args,
        "env": s.env, "enabled": s.enabled, "auth": s.auth,
    });
    if !s.integration_id.is_empty() {
        if let Some(obj) = cfg.as_object_mut() {
            obj.insert("integrationId".into(), json!(s.integration_id));
        }
    }
    cfg
}

pub async fn handle_mcp_list_servers(cmd: &ExecutorCommand, registry: &StdioMcpRegistry, workdir: &Path) -> ExecutorResult {
    let probe = cmd.args.get("probe_mcp_tools").and_then(Value::as_bool).unwrap_or(true);
    let mut map = serde_json::Map::new();
    for s in registry.list_effective() {
        let mut row = server_to_json(&s, true);
        let available = if !s.enabled {
            false
        } else if probe {
            stdio_jsonrpc_call(&s, workdir, "tools/list", json!({})).await.is_ok()
        } else {
            true
        };
        if let Some(obj) = row.as_object_mut() {
            obj.insert("available".into(), json!(available));
            obj.insert("status".into(), json!(if !s.enabled { "disabled" } else if available { "available" } else { "unavailable" }));
        }
        map.insert(s.name.clone(), row);
    }
    ExecutorResult::ok(&cmd.id, Value::Object(map))
}

fn gen_integration_id() -> String {
    use std::sync::atomic::{AtomicU64, Ordering};
    static NEXT_ID: AtomicU64 = AtomicU64::new(1);
    let seq = NEXT_ID.fetch_add(1, Ordering::Relaxed);
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    format!("int_{nanos:x}_{seq}")
}

pub async fn handle_mcp_manage(cmd: &ExecutorCommand, registry: &StdioMcpRegistry) -> ExecutorResult {
    let Some(action) = cmd.args.get("action").and_then(Value::as_str) else {
        return ExecutorResult::err_typed(&cmd.id, "ValueError", "agent_mcp.manage requires action");
    };
    let expected_revision = cmd.args.get("expected_revision").and_then(Value::as_str);
    match action {
        "list" => {
            let rows: Vec<Value> = registry.list_effective().iter().map(|s| server_to_json(s, true)).collect();
            ExecutorResult::ok(&cmd.id, json!({ "servers": rows }))
        }
        "get" => {
            let Some(name) = cmd.args.get("name").and_then(Value::as_str) else {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", "get requires name");
            };
            match registry.get_effective(name) {
                Some(cfg) => ExecutorResult::ok(
                    &cmd.id,
                    json!({ "server": server_to_json(&cfg, true), "editable_config": editable_config_json(&cfg) }),
                ),
                None => ExecutorResult::err_typed(&cmd.id, "ValueError", format!("Unknown stdio MCP server: {name}")),
            }
        }
        "register" | "update" => {
            let Some(name) = cmd.args.get("name").and_then(Value::as_str) else {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", format!("{action} requires name"));
            };
            let Some(cfg_val) = cmd.args.get("config").and_then(Value::as_object) else {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", format!("{action} requires config"));
            };
            let transport = cfg_val.get("type").and_then(Value::as_str).unwrap_or("stdio");
            if transport != "stdio" {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", format!("{transport} MCP must be managed by its owning plane"));
            }
            if cfg_val.get("url").is_some_and(|v| !v.is_null()) || cfg_val.get("headers").and_then(Value::as_object).is_some_and(|h| !h.is_empty()) {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", "stdio MCP does not use URL or headers");
            }
            let Some(command) = cfg_val.get("command").and_then(Value::as_str).filter(|c| !c.trim().is_empty()) else {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", "stdio MCP requires a command");
            };
            let args: Vec<String> = cfg_val
                .get("args").and_then(Value::as_array)
                .map(|a| a.iter().filter_map(Value::as_str).map(ToOwned::to_owned).collect())
                .unwrap_or_default();
            let env: BTreeMap<String, Value> = cfg_val
                .get("env").and_then(Value::as_object)
                .map(|obj| obj.iter().map(|(k, v)| (k.clone(), v.clone())).collect())
                .unwrap_or_default();
            let enabled = cfg_val.get("enabled").and_then(Value::as_bool).unwrap_or(true);
            let auth = cfg_val.get("auth").cloned().unwrap_or_else(default_auth);
            let auth_mode = auth.get("mode").and_then(Value::as_str).unwrap_or("none");
            if env.values().any(|v| v.as_object().and_then(|o| o.get("secret")).is_none()) {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", "env entries must use secret references");
            }
            let has_secret_ref = !env.is_empty();
            if auth_mode == "oauth" {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", "OAuth authentication is valid only for HTTP MCP servers");
            }
            if auth_mode == "secret" && !has_secret_ref {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", "secret authentication requires at least one env secret reference");
            }
            if auth_mode != "secret" && has_secret_ref {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", "env secret references require auth.mode='secret'");
            }
            let provided_id = cfg_val
                .get("integrationId").or_else(|| cfg_val.get("integration_id"))
                .and_then(Value::as_str).map(ToOwned::to_owned);
            let existing = registry.get_effective(name);
            if action == "register" && existing.is_some() {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", format!("MCP server already exists: {name}"));
            }
            let integration_id = if action == "update" {
                let Some(cur) = existing.as_ref() else {
                    return ExecutorResult::err_typed(&cmd.id, "ValueError", format!("Unknown stdio MCP server: {name}"));
                };
                if let Some(exp) = expected_revision {
                    if cur.revision != exp {
                        return ExecutorResult::err_typed(&cmd.id, "ValueError", "MCP config changed; reload before editing");
                    }
                }
                if !cur.integration_id.is_empty() {
                    if let Some(ref pid) = provided_id {
                        if pid != &cur.integration_id {
                            return ExecutorResult::err_typed(&cmd.id, "ValueError", "integrationId must be preserved when updating");
                        }
                    }
                    cur.integration_id.clone()
                } else {
                    provided_id.unwrap_or_else(|| if auth_mode != "none" { gen_integration_id() } else { String::new() })
                }
            } else {
                provided_id.unwrap_or_else(|| if auth_mode != "none" { gen_integration_id() } else { String::new() })
            };
            let mut entry = StdioMcpServerConfig {
                name: name.to_string(), command: command.to_string(), args, env, enabled, auth, integration_id, revision: String::new(),
            };
            entry.revision = compute_mcp_revision(&entry);
            if let Ok(mut guard) = registry.servers.lock() {
                guard.insert(name.to_string(), entry.clone());
            }
            save_disk_server(name, Some(&entry));
            ExecutorResult::ok(
                &cmd.id,
                json!({ "action": action, "name": name, "updated": true, "status": action, "server": server_to_json(&entry, true) }),
            )
        }
        "enable" | "disable" => {
            let Some(name) = cmd.args.get("name").and_then(Value::as_str) else {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", format!("{action} requires name"));
            };
            let Some(mut s) = registry.get_effective(name) else {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", format!("Unknown stdio MCP server: {name}"));
            };
            if let Some(exp) = expected_revision {
                if s.revision != exp {
                    return ExecutorResult::err_typed(&cmd.id, "ValueError", "MCP config changed; reload before editing");
                }
            }
            s.enabled = action == "enable";
            s.revision = compute_mcp_revision(&s);
            if let Ok(mut guard) = registry.servers.lock() {
                guard.insert(name.to_string(), s.clone());
            }
            save_disk_server(name, Some(&s));
            ExecutorResult::ok(
                &cmd.id,
                json!({ "action": action, "name": name, "updated": true, "enabled": s.enabled, "server": server_to_json(&s, true) }),
            )
        }
        "remove" => {
            let Some(name) = cmd.args.get("name").and_then(Value::as_str) else {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", "remove requires name");
            };
            let Some(existing) = registry.get_effective(name) else {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", format!("Unknown stdio MCP server: {name}"));
            };
            if let Some(exp) = expected_revision {
                if existing.revision != exp {
                    return ExecutorResult::err_typed(&cmd.id, "ValueError", "MCP config changed; reload before editing");
                }
            }
            if let Ok(mut guard) = registry.servers.lock() {
                guard.remove(name);
            }
            save_disk_server(name, None);
            ExecutorResult::ok(&cmd.id, json!({ "action": "remove", "name": name, "updated": true, "removed": true }))
        }
        other => ExecutorResult::err_typed(&cmd.id, "ValueError", format!("unsupported agent_mcp.manage action: {other}")),
    }
}

pub async fn handle_mcp_list_tools(cmd: &ExecutorCommand, registry: &StdioMcpRegistry, workdir: &Path) -> ExecutorResult {
    let filter_server = cmd.args.get("server").and_then(Value::as_str);
    let mut all_tools: Vec<Value> = Vec::new();
    for cfg in registry.list_effective() {
        if !cfg.enabled || filter_server.is_some_and(|t| cfg.name != t) {
            continue;
        }
        match stdio_jsonrpc_call(&cfg, workdir, "tools/list", json!({})).await {
            Ok(result) => {
                if let Some(tools) = result.get("tools").and_then(Value::as_array) {
                    for tool in tools {
                        let mut item = tool.clone();
                        if let Some(obj) = item.as_object_mut() {
                            let tname = obj.get("name").and_then(Value::as_str).unwrap_or("").to_string();
                            obj.insert("server".into(), json!(cfg.name));
                            obj.entry("tool").or_insert(json!(tname));
                            if let Some(schema) = obj.get("inputSchema").cloned() {
                                obj.entry("input_schema").or_insert(schema);
                            }
                        }
                        all_tools.push(item);
                    }
                }
            }
            Err(err) if filter_server.is_some() => return ExecutorResult::err(&cmd.id, "mcp_error", err),
            Err(_) => {}
        }
    }
    ExecutorResult::ok(&cmd.id, json!({ "tools": all_tools }))
}

pub async fn handle_mcp_call_tool(cmd: &ExecutorCommand, registry: &StdioMcpRegistry, workdir: &Path) -> ExecutorResult {
    let Some(server) = cmd.args.get("server").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "agent_mcp.call_tool requires server");
    };
    let Some(tool) = cmd.args.get("tool").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "agent_mcp.call_tool requires tool");
    };
    let Some(cfg) = registry.get_effective(server) else {
        return ExecutorResult::err(&cmd.id, "not_found", format!("unknown MCP server: {server}"));
    };
    if !cfg.enabled {
        return ExecutorResult::err(&cmd.id, "disabled", format!("MCP server '{server}' is disabled"));
    }
    let arguments = cmd.args.get("args").or_else(|| cmd.args.get("arguments")).cloned().unwrap_or_else(|| json!({}));
    match stdio_jsonrpc_call(&cfg, workdir, "tools/call", json!({ "name": tool, "arguments": arguments })).await {
        Ok(result) => {
            let secrets: Vec<String> = cfg.env.values()
                .filter_map(|v| v.as_object()?.get("secret")?.as_str())
                .filter_map(|sn| crate::agent_bridge::ui_admin::lookup_secret(&cfg.integration_id, &cfg.name, sn))
                .filter(|sv| !sv.is_empty())
                .collect();
            let mut text = serde_json::to_string(&result).unwrap_or_default();
            for sv in &secrets {
                text = text.replace(sv, "<redacted>");
            }
            let mut clean: Value = serde_json::from_str(&text).unwrap_or(result);
            if let Some(obj) = clean.as_object_mut() {
                obj.insert("server".into(), json!(server));
                obj.insert("tool".into(), json!(tool));
                let is_err = obj.get("isError").and_then(Value::as_bool).unwrap_or(false);
                obj.entry("is_error").or_insert(json!(is_err));
                if let Some(sc) = obj.get("structuredContent").cloned() {
                    obj.entry("structured_content").or_insert(sc);
                }
            }
            ExecutorResult::ok(&cmd.id, clean)
        }
        Err(err) => ExecutorResult::err(&cmd.id, "mcp_error", err),
    }
}
