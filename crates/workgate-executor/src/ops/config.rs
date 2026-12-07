//! L1 executor configuration inspection, atomic revision-checked saving, and diagnostics.

use std::path::{Path, PathBuf};

use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};

use crate::protocol::{ExecutorCommand, ExecutorResult};

fn default_config_path() -> PathBuf {
    if let Ok(p) = std::env::var("WORKGATE_EXECUTOR_CONFIG") {
        if !p.trim().is_empty() {
            return PathBuf::from(p);
        }
    }
    let home = std::env::var_os("HOME")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir);
    home.join(".config/workgate/executor.json")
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
    let parsed: Value = serde_json::from_slice(&raw)
        .map_err(|e| format!("invalid JSON in executor config: {e}"))?;
    let map = parsed
        .as_object()
        .cloned()
        .ok_or_else(|| "executor config root must be a JSON object".to_string())?;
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
            let fields: Vec<Value> = values
                .iter()
                .map(|(k, v)| {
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
                    json!({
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
                    })
                })
                .collect();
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
    let serialized = match serde_json::to_vec_pretty(&Value::Object(current)) {
        Ok(b) => b,
        Err(e) => return ExecutorResult::err(&cmd.id, "config_error", e.to_string()),
    };
    if let Some(parent) = path.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let tmp = path.with_extension("json.tmp");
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
        }),
    )
}
