//! L1 WebUI terminal management RPC handlers (`ui.terminals.*`).

use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};

use serde_json::{json, Value};

use crate::protocol::{ExecutorCommand, ExecutorResult};
use crate::shell::pty::ShellManager;
use crate::shell::pty_handlers::{
    handle_shell_kill, handle_shell_list, handle_shell_read_output, handle_shell_start,
};

static UI_TERM_SEQ: AtomicU64 = AtomicU64::new(1);

fn default_interactive_shell() -> String {
    if cfg!(windows) {
        "cmd.exe".to_string()
    } else {
        std::env::var("WORKGATE_SHELL_EXECUTABLE")
            .or_else(|_| std::env::var("SHELL"))
            .unwrap_or_else(|_| "/bin/bash".to_string())
    }
}

pub async fn handle_ui_terminals_op(
    cmd: &ExecutorCommand,
    shells: &ShellManager,
    workdir: &Path,
) -> ExecutorResult {
    let session_scoped = cmd.session_id.is_some()
        || cmd.args.get("session_id").and_then(Value::as_str).is_some();
    match cmd.op.as_str() {
        "ui.terminals.list" => {
            if session_scoped {
                handle_shell_list(cmd, shells).await
            } else {
                ExecutorResult::ok(&cmd.id, json!({ "shells": shells.inventory() }))
            }
        }
        "ui.terminals.start" => {
            let mut patched = cmd.clone();
            if patched.session_id.is_none() {
                patched.session_id = Some(
                    patched
                        .args
                        .get("session_id")
                        .and_then(Value::as_str)
                        .unwrap_or("ui")
                        .to_string(),
                );
            }
            {
                let obj = &mut patched.args;
                if obj.get("shell_id").and_then(Value::as_str).is_none() {
                    let seq = UI_TERM_SEQ.fetch_add(1, Ordering::Relaxed);
                    let id = obj
                        .get("name")
                        .and_then(Value::as_str)
                        .filter(|s| !s.trim().is_empty())
                        .map(|s| format!("{s}-{seq}"))
                        .unwrap_or_else(|| format!("ui-term-{seq}"));
                    obj.insert("shell_id".to_string(), json!(id));
                }
                if obj.get("command").and_then(Value::as_str).is_none() {
                    obj.insert("command".to_string(), json!(default_interactive_shell()));
                }
            }
            handle_shell_start(&patched, shells, workdir).await
        }
        "ui.terminals.read" | "ui.terminals.kill" => {
            let mut patched = cmd.clone();
            if patched.session_id.is_none() {
                patched.session_id = Some(
                    patched
                        .args
                        .get("session_id")
                        .and_then(Value::as_str)
                        .unwrap_or("ui")
                        .to_string(),
                );
            }
            if cmd.op == "ui.terminals.read" {
                handle_shell_read_output(&patched, shells).await
            } else {
                handle_shell_kill(&patched, shells).await
            }
        }
        other => ExecutorResult::err(
            &cmd.id,
            "unsupported_operation",
            format!("unsupported ui.terminals op: {other}"),
        ),
    }
}
