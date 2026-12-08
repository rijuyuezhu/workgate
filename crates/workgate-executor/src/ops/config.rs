//! L1 executor configuration inspection, atomic revision-checked saving, and diagnostics.

use std::path::{Path, PathBuf};

use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};

use crate::protocol::{ExecutorCommand, ExecutorResult};

fn default_config_path() -> PathBuf {
    for key in ["WORKGATE_EXECUTOR_CONFIG", "WORKGATE_CONFIG"] {
        if let Ok(p) = std::env::var(key) {
            if !p.trim().is_empty() {
                return PathBuf::from(p);
            }
        }
    }
    let home = std::env::var_os("HOME")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir);
    let yaml_path = home.join(".config/workgate/config.yaml");
    if yaml_path.is_file() {
        return yaml_path;
    }
    home.join(".config/workgate/executor.json")
}

fn is_yaml_path(path: &Path) -> bool {
    matches!(
        path.extension().and_then(|e| e.to_str()).map(|s| s.to_ascii_lowercase()).as_deref(),
        Some("yaml" | "yml")
    )
}

fn parse_yaml_scalar(raw: &str) -> Value {
    let s = raw.trim();
    if s.is_empty() || s == "null" || s == "~" {
        return Value::Null;
    }
    if s == "true" {
        return Value::Bool(true);
    }
    if s == "false" {
        return Value::Bool(false);
    }
    if let Ok(i) = s.parse::<i64>() {
        return Value::Number(i.into());
    }
    if let Ok(f) = s.parse::<f64>() {
        if let Some(n) = serde_json::Number::from_f64(f) {
            return Value::Number(n);
        }
    }
    if (s.starts_with('[') && s.ends_with(']')) || (s.starts_with('{') && s.ends_with('}')) {
        if let Ok(v) = serde_json::from_str::<Value>(s) {
            return v;
        }
    }
    if (s.starts_with('"') && s.ends_with('"') && s.len() >= 2)
        || (s.starts_with('\'') && s.ends_with('\'') && s.len() >= 2)
    {
        return Value::String(s[1..s.len() - 1].to_string());
    }
    Value::String(s.to_string())
}

fn parse_yaml_map(raw: &str) -> Map<String, Value> {
    let mut map = Map::new();
    for line in raw.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        if let Some((k, v)) = trimmed.split_once(':') {
            let key = k.trim();
            if !key.is_empty() && !key.starts_with('-') {
                map.insert(key.to_string(), parse_yaml_scalar(v));
            }
        }
    }
    map
}

fn render_yaml_map(map: &Map<String, Value>) -> Vec<u8> {
    let mut out = String::new();
    for (k, v) in map {
        let val = match v {
            Value::Null => "null".to_string(),
            Value::Bool(b) => b.to_string(),
            Value::Number(n) => n.to_string(),
            Value::String(s) => serde_json::to_string(s).unwrap_or_else(|_| format!("\"{s}\"")),
            other => serde_json::to_string(other).unwrap_or_else(|_| "null".to_string()),
        };
        out.push_str(&format!("{k}: {val}\n"));
    }
    out.into_bytes()
}

fn revision_for_bytes(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    let mut out = String::with_capacity(64);
    for b in digest {
        use std::fmt::Write;
        let _ = write!(out, "{b:02x}");
    }
    out
}

fn load_config_map(path: &Path) -> Result<(Map<String, Value>, String), String> {
    if !path.is_file() {
        return Ok((Map::new(), revision_for_bytes(b"{}")));
    }
    let raw = std::fs::read(path).map_err(|e| format!("failed to read config: {e}"))?;
    let rev = revision_for_bytes(&raw);
    let map = if is_yaml_path(path) {
        let txt = String::from_utf8(raw)
            .map_err(|e| format!("invalid UTF-8 in YAML config: {e}"))?;
        parse_yaml_map(&txt)
    } else {
        let parsed: Value = serde_json::from_slice(&raw)
            .map_err(|e| format!("invalid JSON in executor config: {e}"))?;
        parsed
            .as_object()
            .cloned()
            .ok_or_else(|| "executor config root must be a JSON object".to_string())?
    };
    Ok((map, rev))
}

pub async fn handle_ui_config_inspect(cmd: &ExecutorCommand) -> ExecutorResult {
    let path = cmd
        .args
        .get("config_path")
        .and_then(Value::as_str)
        .map(PathBuf::from)
        .unwrap_or_else(default_config_path);
    match load_config_map(&path) {
        Ok((values, revision)) => {
            let defaults: [(&str, &str, Value); 5] = [
                ("max_jobs", "int", json!(32)),
                ("log_level", "str", json!("info")),
                ("run_shell_default_timeout_s", "int", json!(30)),
                ("run_shell_max_timeout_s", "int", json!(300)),
                ("agent_bridge_enabled", "bool", json!(true)),
            ];
            let mut fields: Vec<Value> = Vec::new();
            let mut seen = std::collections::HashSet::new();
            for (name, ty, def) in defaults {
                seen.insert(name.to_string());
                let file_val = values.get(name);
                fields.push(json!({
                    "name": name,
                    "section": "executor",
                    "description": "",
                    "choices": null,
                    "type": ty,
                    "nullable": true,
                    "default_value": def,
                    "effective_value": file_val.cloned().unwrap_or(def),
                    "source": if file_val.is_some() { "file" } else { "default" },
                    "file_present": file_val.is_some(),
                    "file_value": file_val.cloned().unwrap_or(Value::Null),
                    "file_overridden": false,
                }));
            }
            for (k, v) in &values {
                if seen.contains(k) {
                    continue;
                }
                let ty = if v.is_boolean() {
                    "bool"
                } else if v.is_i64() || v.is_u64() {
                    "int"
                } else if v.is_f64() {
                    "float"
                } else if v.is_array() || v.is_object() {
                    "json"
                } else {
                    "str"
                };
                fields.push(json!({
                    "name": k,
                    "section": "executor",
                    "description": "",
                    "choices": null,
                    "type": ty,
                    "nullable": true,
                    "default_value": null,
                    "effective_value": v,
                    "source": "file",
                    "file_present": true,
                    "file_value": v,
                    "file_overridden": false,
                }));
            }
            let cfg_fmt = if path.extension().and_then(|e| e.to_str()) == Some("yaml") {
                "yaml"
            } else {
                "json"
            };
            ExecutorResult::ok(
                &cmd.id,
                json!({
                    "revision": revision,
                    "editable": true,
                    "edit_reason": null,
                    "role": "executor",
                    "status": "running",
                    "startup_version": env!("CARGO_PKG_VERSION"),
                    "config_path": path.to_string_lossy(),
                    "config_format": cfg_fmt,
                    "fields": fields,
                    "path": path.to_string_lossy(),
                    "values": values,
                    "runtime": "rust-native",
                }),
            )
        }
        Err(msg) => ExecutorResult::err(&cmd.id, "config_error", msg),
    }
}

pub async fn handle_ui_config_save(cmd: &ExecutorCommand) -> ExecutorResult {
    let Some(expected_rev) = cmd.args.get("revision").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "ui.config.save requires revision",
        );
    };
    let Some(changes) = cmd.args.get("changes").and_then(Value::as_object) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "ui.config.save requires changes object",
        );
    };
    let path = cmd
        .args
        .get("config_path")
        .and_then(Value::as_str)
        .map(PathBuf::from)
        .unwrap_or_else(default_config_path);
    let (mut current, actual_rev) = match load_config_map(&path) {
        Ok(pair) => pair,
        Err(msg) => return ExecutorResult::err(&cmd.id, "config_error", msg),
    };
    if actual_rev != expected_rev {
        return ExecutorResult::err(
            &cmd.id,
            "revision_conflict",
            format!("config revision mismatch: expected {expected_rev}, actual {actual_rev}"),
        );
    }
    for (k, v) in changes {
        if v.is_null() {
            current.remove(k);
        } else {
            current.insert(k.clone(), v.clone());
        }
    }
    let serialized = if is_yaml_path(&path) {
        render_yaml_map(&current)
    } else {
        match serde_json::to_vec_pretty(&Value::Object(current)) {
            Ok(b) => b,
            Err(e) => return ExecutorResult::err(&cmd.id, "config_error", e.to_string()),
        }
    };
    if let Some(parent) = path.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let tmp = path.with_extension("cfg.tmp");
    if let Err(e) = std::fs::write(&tmp, &serialized).and_then(|_| std::fs::rename(&tmp, &path)) {
        let _ = std::fs::remove_file(&tmp);
        return ExecutorResult::err(&cmd.id, "io_error", format!("failed to save config: {e}"));
    }
    let new_rev = revision_for_bytes(&serialized);
    ExecutorResult::ok(&cmd.id, json!({ "revision": new_rev }))
}

pub async fn handle_ui_config_apply(cmd: &ExecutorCommand) -> ExecutorResult {
    let path = cmd
        .args
        .get("config_path")
        .and_then(Value::as_str)
        .map(PathBuf::from)
        .unwrap_or_else(default_config_path);
    match load_config_map(&path) {
        Ok((_values, revision)) => ExecutorResult::ok(
            &cmd.id,
            json!({
                "applied": true,
                "restart_required": false,
                "revision": revision,
                "path": path.to_string_lossy(),
            }),
        ),
        Err(msg) => ExecutorResult::err(&cmd.id, "config_error", msg),
    }
}

pub async fn handle_ui_executor_diagnostics(cmd: &ExecutorCommand) -> ExecutorResult {
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "runtime": "rust-native",
            "crate_version": env!("CARGO_PKG_VERSION"),
            "os": std::env::consts::OS,
            "arch": std::env::consts::ARCH,
            "pid": std::process::id(),
            "telemetry": crate::ops::telemetry::collect_host_telemetry(),
            "bridge": {
                "status": "loaded",
                "skills_count": 0,
                "mcp_servers_count": 0,
                "errors": [],
            },
        }),
    )
}
