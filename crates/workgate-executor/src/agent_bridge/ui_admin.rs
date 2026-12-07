//! L1 WebUI Agent Bridge admin RPCs (`ui.skill.files`, `ui.mcp.test`, `ui.mcp.auth`).

use std::path::Path;

use serde_json::{json, Value};
use walkdir::WalkDir;

use crate::agent_bridge::mcp::{handle_mcp_list_tools, StdioMcpRegistry};
use crate::agent_bridge::skills::{managed_skills_root, sha256_hex};
use crate::protocol::{ExecutorCommand, ExecutorResult};

fn validate_aux_path(rel: &str) -> Result<String, String> {
    let clean = rel.trim().replace('\\', "/");
    if clean.is_empty()
        || clean.starts_with('/')
        || clean == "SKILL.md"
        || clean.split('/').any(|p| p.is_empty() || p == "." || p == "..")
    {
        return Err(format!("invalid auxiliary skill file path: {rel}"));
    }
    Ok(clean)
}

pub async fn handle_ui_skill_files(cmd: &ExecutorCommand, _workdir: &Path) -> ExecutorResult {
    let Some(name) = cmd.args.get("name").and_then(Value::as_str) else {
        return ExecutorResult::err_typed(&cmd.id, "ValueError", "ui.skill.files requires name");
    };
    if name.is_empty() || name.contains('/') || name.contains('\\') || name.contains("..") {
        return ExecutorResult::err_typed(&cmd.id, "ValueError", format!("invalid skill name: {name}"));
    }
    let dir = managed_skills_root().join(name);
    if !dir.join("SKILL.md").is_file() {
        return ExecutorResult::err_typed(&cmd.id, "FileNotFoundError", format!("managed skill not found: {name}"));
    }
    let action = cmd.args.get("action").and_then(Value::as_str).unwrap_or("list");
    if action == "list" {
        if cmd.args.get("path").and_then(Value::as_str).is_some() {
            return ExecutorResult::err_typed(&cmd.id, "ValueError", "list does not accept path");
        }
        let mut files = Vec::new();
        for entry in WalkDir::new(&dir).max_depth(6).into_iter().flatten() {
            if !entry.file_type().is_file() {
                continue;
            }
            if let Ok(rel) = entry.path().strip_prefix(&dir) {
                let s = rel.to_string_lossy().replace('\\', "/");
                if s != "SKILL.md" && !s.starts_with('.') {
                    files.push(s);
                }
            }
        }
        files.sort();
        return ExecutorResult::ok(&cmd.id, json!({ "files": files }));
    }
    let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str) else {
        return ExecutorResult::err_typed(&cmd.id, "ValueError", format!("action '{action}' requires path"));
    };
    let rel = match validate_aux_path(raw_path) {
        Ok(p) => p,
        Err(msg) => return ExecutorResult::err_typed(&cmd.id, "ValueError", msg),
    };
    let target = dir.join(&rel);
    match action {
        "get" => match std::fs::read(&target) {
            Ok(bytes) => ExecutorResult::ok(
                &cmd.id,
                json!({
                    "path": rel,
                    "content": String::from_utf8_lossy(&bytes),
                    "revision": sha256_hex(&bytes),
                }),
            ),
            Err(_) => ExecutorResult::err_typed(&cmd.id, "FileNotFoundError", format!("auxiliary file not found: {rel}")),
        },
        "create" => {
            if target.exists() {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", "Auxiliary file already exists");
            }
            let Some(content) = cmd.args.get("content").and_then(Value::as_str) else {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", "create requires content");
            };
            if let Some(parent) = target.parent() {
                let _ = std::fs::create_dir_all(parent);
            }
            if let Err(err) = std::fs::write(&target, content.as_bytes()) {
                return ExecutorResult::err(&cmd.id, "io_error", err.to_string());
            }
            ExecutorResult::ok(&cmd.id, json!({ "path": rel, "revision": sha256_hex(content.as_bytes()) }))
        }
        "update" | "delete" => {
            let Ok(existing) = std::fs::read(&target) else {
                return ExecutorResult::err_typed(&cmd.id, "FileNotFoundError", format!("auxiliary file not found: {rel}"));
            };
            let cur_rev = sha256_hex(&existing);
            let exp = cmd.args.get("expected_revision").and_then(Value::as_str);
            if exp != Some(cur_rev.as_str()) {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", "Auxiliary file changed; reload before editing");
            }
            if action == "update" {
                let Some(content) = cmd.args.get("content").and_then(Value::as_str) else {
                    return ExecutorResult::err_typed(&cmd.id, "ValueError", "update requires content");
                };
                if let Err(err) = std::fs::write(&target, content.as_bytes()) {
                    return ExecutorResult::err(&cmd.id, "io_error", err.to_string());
                }
                ExecutorResult::ok(&cmd.id, json!({ "path": rel, "revision": sha256_hex(content.as_bytes()) }))
            } else {
                let _ = std::fs::remove_file(&target);
                ExecutorResult::ok(&cmd.id, json!({ "deleted": rel }))
            }
        }
        other => ExecutorResult::err_typed(&cmd.id, "ValueError", format!("unsupported ui.skill.files action: {other}")),
    }
}
pub fn auth_store_path() -> std::path::PathBuf {
    if let Ok(auth_dir) = std::env::var("WORKGATE_AGENT_AUTH_DIR") {
        if !auth_dir.trim().is_empty() {
            return std::path::PathBuf::from(auth_dir).join("credentials.json");
        }
    }
    if let Ok(state_dir) = std::env::var("WORKGATE_STATE_DIR") {
        if !state_dir.trim().is_empty() {
            return std::path::PathBuf::from(state_dir)
                .join("agent_auth")
                .join("credentials.json");
        }
    }
    crate::agent_bridge::skills::agent_config_root()
        .join("agent_auth")
        .join("credentials.json")
}

pub fn read_auth_store() -> Value {
    let path = auth_store_path();
    std::fs::read_to_string(&path)
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_else(|| {
            json!({
                "version": 1,
                "servers": {},
                "credential_revisions": {},
                "credential_redaction_history": {},
            })
        })
}

fn write_auth_store(data: &Value) -> Result<(), String> {
    let path = auth_store_path();
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
    }
    let text = serde_json::to_string_pretty(data).map_err(|e| e.to_string())?;
    std::fs::write(&path, format!("{text}\n")).map_err(|e| e.to_string())
}

pub fn lookup_secret(identity: &str, name_fallback: &str, secret_name: &str) -> Option<String> {
    let data = read_auth_store();
    let servers = data.get("servers")?.as_object()?;
    for key in [identity, name_fallback] {
        if key.is_empty() {
            continue;
        }
        if let Some(val) = servers
            .get(key)
            .and_then(|s| s.get("secrets"))
            .and_then(|sec| sec.get(secret_name))
            .and_then(Value::as_str)
        {
            return Some(val.to_string());
        }
    }
    None
}

pub fn list_stored_secret_names(identity: &str, name_fallback: &str) -> Vec<String> {
    let data = read_auth_store();
    let Some(servers) = data.get("servers").and_then(Value::as_object) else {
        return Vec::new();
    };
    for key in [identity, name_fallback] {
        if key.is_empty() {
            continue;
        }
        if let Some(sec) = servers
            .get(key)
            .and_then(|s| s.get("secrets"))
            .and_then(Value::as_object)
        {
            let mut names: Vec<String> = sec.keys().cloned().collect();
            names.sort();
            return names;
        }
    }
    Vec::new()
}

pub fn mcp_auth_status_for(cfg: &crate::agent_bridge::mcp::StdioMcpServerConfig) -> Value {
    let mode = cfg
        .auth
        .get("mode")
        .and_then(Value::as_str)
        .unwrap_or("none");
    let mut required: Vec<String> = cfg
        .env
        .values()
        .filter_map(|v| v.as_object()?.get("secret")?.as_str().map(str::to_string))
        .collect();
    required.sort();
    required.dedup();
    let stored = list_stored_secret_names(&cfg.integration_id, &cfg.name);
    let missing: Vec<String> = required
        .iter()
        .filter(|r| !stored.contains(r))
        .cloned()
        .collect();
    let (authorized, status) = match mode {
        "none" => (true, "not_required"),
        "secret" if !required.is_empty() && missing.is_empty() => (true, "authorized"),
        "secret" => (false, "missing_secret"),
        _ => (false, "unauthenticated"),
    };
    json!({
        "mode": mode,
        "status": status,
        "authorized": authorized,
        "required_secrets": required,
        "missing_secrets": missing,
        "configured_secrets": stored,
    })
}

pub async fn handle_ui_mcp_test(
    cmd: &ExecutorCommand,
    registry: &StdioMcpRegistry,
    workdir: &Path,
) -> ExecutorResult {
    let server = cmd
        .args
        .get("server")
        .or_else(|| cmd.args.get("name"))
        .and_then(Value::as_str)
        .unwrap_or("");
    let Some(cfg) = registry.get_effective(server) else {
        return ExecutorResult::err_typed(
            &cmd.id,
            "ValueError",
            format!("Unknown stdio MCP server: {server}"),
        );
    };
    if !cfg.enabled {
        return ExecutorResult::ok(&cmd.id, json!({ "status": "disabled", "tools": [] }));
    }
    let mut list_cmd = cmd.clone();
    list_cmd.args.insert("server".into(), json!(server));
    let listed = handle_mcp_list_tools(&list_cmd, registry, workdir).await;
    if !listed.ok {
        return ExecutorResult::ok(&cmd.id, json!({ "status": "unavailable", "tools": [] }));
    }
    let result = listed.result.unwrap_or(Value::Null);
    let tools = result
        .get("tools")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let compact: Vec<Value> = tools
        .iter()
        .take(100)
        .map(|t| {
            json!({
                "name": t.get("name").and_then(Value::as_str).unwrap_or(""),
                "description": t.get("description").and_then(Value::as_str).unwrap_or(""),
            })
        })
        .collect();
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "status": "available",
            "ok": true,
            "server": server,
            "tool_count": compact.len(),
            "tools": compact,
        }),
    )
}

pub async fn handle_ui_mcp_auth(cmd: &ExecutorCommand) -> ExecutorResult {
    let action = cmd
        .args
        .get("action")
        .and_then(Value::as_str)
        .unwrap_or("status");
    if !matches!(action, "status" | "set_secret" | "delete_secret" | "clear_oauth") {
        return ExecutorResult::err_typed(&cmd.id, "ValueError", "Unsupported MCP auth action");
    }
    let name = cmd
        .args
        .get("name")
        .or_else(|| cmd.args.get("server"))
        .and_then(Value::as_str)
        .unwrap_or("");
    if name.is_empty() || name.len() > 128 {
        return ExecutorResult::err_typed(
            &cmd.id,
            "ValueError",
            "A configured MCP server name is required",
        );
    }
    let Some(cfg) = crate::agent_bridge::mcp::load_disk_server(name) else {
        return ExecutorResult::err_typed(
            &cmd.id,
            "ValueError",
            "MCP server is not configured on this owner",
        );
    };
    let secret_name = cmd.args.get("secret_name").and_then(Value::as_str);
    let secret_value = cmd.args.get("secret_value").and_then(Value::as_str);
    if matches!(action, "set_secret" | "delete_secret") {
        let Some(sn) = secret_name else {
            return ExecutorResult::err_typed(&cmd.id, "ValueError", "Secret reference name is required");
        };
        if sn.is_empty() || sn.len() > 128 {
            return ExecutorResult::err_typed(&cmd.id, "ValueError", "Secret reference name is required");
        }
        if action == "set_secret" {
            let Some(sv) = secret_value else {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", "Invalid or oversized secret value");
            };
            if sv.is_empty() || sv.len() > 65_536 {
                return ExecutorResult::err_typed(&cmd.id, "ValueError", "Invalid or oversized secret value");
            }
        }
    } else if secret_name.is_some() || secret_value.is_some() {
        return ExecutorResult::err_typed(
            &cmd.id,
            "ValueError",
            "Secret parameters do not belong to this auth action",
        );
    }
    if action == "clear_oauth" {
        return ExecutorResult::err_typed(
            &cmd.id,
            "ValueError",
            "OAuth credentials are not configured for this MCP",
        );
    }
    let identity = if !cfg.integration_id.is_empty() {
        cfg.integration_id.as_str()
    } else {
        cfg.name.as_str()
    };
    let mut changed: Option<bool> = None;
    if matches!(action, "set_secret" | "delete_secret") {
        let sn = secret_name.unwrap_or("");
        let mut store = read_auth_store();
        let servers = store
            .as_object_mut()
            .unwrap()
            .entry("servers")
            .or_insert_with(|| json!({}))
            .as_object_mut()
            .unwrap();
        let srv_entry = servers
            .entry(identity.to_string())
            .or_insert_with(|| json!({ "secrets": {} }))
            .as_object_mut()
            .unwrap();
        let secrets = srv_entry
            .entry("secrets")
            .or_insert_with(|| json!({}))
            .as_object_mut()
            .unwrap();
        if action == "set_secret" {
            secrets.insert(sn.to_string(), json!(secret_value.unwrap_or("")));
            changed = Some(true);
        } else {
            changed = Some(secrets.remove(sn).is_some());
        }
        if let Err(err) = write_auth_store(&store) {
            return ExecutorResult::err(&cmd.id, "io_error", err);
        }
    }
    let auth = mcp_auth_status_for(&cfg);
    let secret_names = list_stored_secret_names(&cfg.integration_id, &cfg.name);
    let mut out = json!({
        "name": name,
        "auth": auth,
        "secret_names": secret_names,
    });
    if let Some(c) = changed {
        if let Some(obj) = out.as_object_mut() {
            obj.insert("changed".into(), json!(c));
        }
    }
    ExecutorResult::ok(&cmd.id, out)
}
