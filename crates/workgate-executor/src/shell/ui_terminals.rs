//! L1 WebUI terminal management (`ui.terminals.{list,start,read,kill}`).

use std::path::Path;

use serde_json::{json, Value};

use crate::protocol::{ExecutorCommand, ExecutorResult};
use crate::shell::pty::ShellManager;
use crate::shell::pty_handlers::{
    handle_shell_kill, handle_shell_list, handle_shell_read_output, handle_shell_start,
};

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
        "ui.terminals.start" => handle_shell_start(cmd, shells, workdir).await,
        "ui.terminals.read" => handle_shell_read_output(cmd, shells).await,
        "ui.terminals.kill" => handle_shell_kill(cmd, shells).await,
        other => ExecutorResult::err(
            &cmd.id,
            "unsupported_operation",
            format!("unsupported ui.terminals op: {other}"),
        ),
    }
}
