//! L1 WebUI interactive terminal bridge (`*_terminal_bridge`).

use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use base64::engine::general_purpose::STANDARD as BASE64;
use base64::Engine;
use serde_json::{json, Value};

use crate::protocol::{ExecutorCommand, ExecutorResult};
use crate::shell::pty::ShellManager;

static BRIDGE_SEQ: AtomicU64 = AtomicU64::new(1);

#[derive(Debug, Clone)]
struct BridgeState {
    shell_id: String,
    cursor: usize,
}

#[derive(Debug, Clone, Default)]
pub struct TerminalBridgeManager {
    bridges: Arc<Mutex<HashMap<String, BridgeState>>>,
}

impl TerminalBridgeManager {
    pub fn new() -> Self {
        Self::default()
    }
}

pub async fn handle_open_terminal_bridge(
    cmd: &ExecutorCommand,
    bridges: &TerminalBridgeManager,
    shells: &ShellManager,
) -> ExecutorResult {
    let Some(shell_id) = cmd.args.get("shell_id").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "open_terminal_bridge requires shell_id",
        );
    };
    let cols = cmd.args.get("cols").and_then(Value::as_u64).unwrap_or(120) as u16;
    let rows = cmd.args.get("rows").and_then(Value::as_u64).unwrap_or(36) as u16;
    let (rows, cols) = match shells.resize_by_id(shell_id, rows, cols) {
        Ok(sz) => sz,
        Err(err) => return ExecutorResult::err(&cmd.id, "shell_not_found", err),
    };
    let bridge_id = format!(
        "bridge_{}_{}",
        std::process::id(),
        BRIDGE_SEQ.fetch_add(1, Ordering::Relaxed)
    );
    if let Ok(mut guard) = bridges.bridges.lock() {
        guard.insert(
            bridge_id.clone(),
            BridgeState {
                shell_id: shell_id.to_string(),
                cursor: 0,
            },
        );
    }
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "bridge_id": bridge_id,
            "shell_id": shell_id,
            "cols": cols,
            "rows": rows,
        }),
    )
}

pub async fn handle_read_terminal_bridge(
    cmd: &ExecutorCommand,
    bridges: &TerminalBridgeManager,
    shells: &ShellManager,
) -> ExecutorResult {
    let Some(bridge_id) = cmd.args.get("bridge_id").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "read_terminal_bridge requires bridge_id",
        );
    };
    let max_bytes = cmd
        .args
        .get("max_bytes")
        .and_then(Value::as_u64)
        .unwrap_or(65_536) as usize;
    let wait_ms = cmd
        .args
        .get("wait_ms")
        .and_then(Value::as_u64)
        .unwrap_or(0)
        .min(5000);

    let (shell_id, cursor) = match bridges.bridges.lock() {
        Ok(guard) => match guard.get(bridge_id) {
            Some(b) => (b.shell_id.clone(), b.cursor),
            None => {
                return ExecutorResult::err(
                    &cmd.id,
                    "bridge_not_found",
                    format!("unknown bridge_id: {bridge_id}"),
                )
            }
        },
        Err(_) => {
            return ExecutorResult::err(&cmd.id, "internal_error", "bridge lock poisoned")
        }
    };

    let mut result = shells.read_raw_since(&shell_id, cursor, max_bytes);
    if wait_ms > 0 {
        if let Ok((ref bytes, _, true)) = result {
            if bytes.is_empty() {
                tokio::time::sleep(Duration::from_millis(wait_ms.min(50))).await;
                result = shells.read_raw_since(&shell_id, cursor, max_bytes);
            }
        }
    }

    match result {
        Ok((bytes, new_cursor, alive)) => {
            if let Ok(mut guard) = bridges.bridges.lock() {
                if let Some(b) = guard.get_mut(bridge_id) {
                    b.cursor = new_cursor;
                }
            }
            ExecutorResult::ok(
                &cmd.id,
                json!({
                    "bridge_id": bridge_id,
                    "data_b64": BASE64.encode(&bytes),
                    "eof": !alive && bytes.is_empty(),
                    "alive": alive,
                }),
            )
        }
        Err(err) => ExecutorResult::err(&cmd.id, "shell_not_found", err),
    }
}

pub async fn handle_write_terminal_bridge(
    cmd: &ExecutorCommand,
    bridges: &TerminalBridgeManager,
    shells: &ShellManager,
) -> ExecutorResult {
    let Some(bridge_id) = cmd.args.get("bridge_id").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "write_terminal_bridge requires bridge_id",
        );
    };
    let data_b64 = cmd.args.get("data_b64").and_then(Value::as_str).unwrap_or("");
    let raw = match BASE64.decode(data_b64) {
        Ok(b) => b,
        Err(err) => {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                format!("invalid base64 in data_b64: {err}"),
            )
        }
    };
    let shell_id = match bridges.bridges.lock() {
        Ok(guard) => match guard.get(bridge_id) {
            Some(b) => b.shell_id.clone(),
            None => {
                return ExecutorResult::err(
                    &cmd.id,
                    "bridge_not_found",
                    format!("unknown bridge_id: {bridge_id}"),
                )
            }
        },
        Err(_) => {
            return ExecutorResult::err(&cmd.id, "internal_error", "bridge lock poisoned")
        }
    };
    match shells.write_raw_by_id(&shell_id, &raw) {
        Ok(written) => ExecutorResult::ok(
            &cmd.id,
            json!({ "bridge_id": bridge_id, "bytes_written": written }),
        ),
        Err(err) => ExecutorResult::err(&cmd.id, "io_error", err),
    }
}

pub async fn handle_resize_terminal_bridge(
    cmd: &ExecutorCommand,
    bridges: &TerminalBridgeManager,
    shells: &ShellManager,
) -> ExecutorResult {
    let Some(bridge_id) = cmd.args.get("bridge_id").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "resize_terminal_bridge requires bridge_id",
        );
    };
    let cols = cmd.args.get("cols").and_then(Value::as_u64).unwrap_or(120) as u16;
    let rows = cmd.args.get("rows").and_then(Value::as_u64).unwrap_or(36) as u16;
    let shell_id = match bridges.bridges.lock() {
        Ok(guard) => match guard.get(bridge_id) {
            Some(b) => b.shell_id.clone(),
            None => {
                return ExecutorResult::err(
                    &cmd.id,
                    "bridge_not_found",
                    format!("unknown bridge_id: {bridge_id}"),
                )
            }
        },
        Err(_) => {
            return ExecutorResult::err(&cmd.id, "internal_error", "bridge lock poisoned")
        }
    };
    match shells.resize_by_id(&shell_id, rows, cols) {
        Ok((rows, cols)) => ExecutorResult::ok(
            &cmd.id,
            json!({ "bridge_id": bridge_id, "rows": rows, "cols": cols }),
        ),
        Err(err) => ExecutorResult::err(&cmd.id, "shell_not_found", err),
    }
}

pub async fn handle_close_terminal_bridge(
    cmd: &ExecutorCommand,
    bridges: &TerminalBridgeManager,
) -> ExecutorResult {
    let Some(bridge_id) = cmd.args.get("bridge_id").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "close_terminal_bridge requires bridge_id",
        );
    };
    let removed = bridges
        .bridges
        .lock()
        .map(|mut g| g.remove(bridge_id).is_some())
        .unwrap_or(false);
    ExecutorResult::ok(
        &cmd.id,
        json!({ "bridge_id": bridge_id, "closed": removed }),
    )
}
