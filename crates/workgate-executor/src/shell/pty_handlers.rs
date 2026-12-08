//! L1 persistent PTY shell RPC handlers.

use std::collections::HashMap;
use std::path::Path;

use serde_json::{json, Value};

use crate::path::resolve_path;
use crate::protocol::{ExecutorCommand, ExecutorResult};
use crate::shell::pty::{ShellManager, StartShellSpec};

pub async fn handle_shell_start(cmd: &ExecutorCommand, shells: &ShellManager, workdir: &Path) -> ExecutorResult {
    let Some(session_id) = cmd.session_id.as_deref() else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "shell.start_reserved requires session_id",
        );
    };
    let Some(shell_id) = cmd.args.get("shell_id").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "shell.start_reserved requires string 'shell_id'",
        );
    };
    let Some(command_str) = cmd.args.get("command").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "shell.start_reserved requires string 'command'",
        );
    };
    let base = workdir.to_path_buf();
    let cwd = match cmd.args.get("cwd").and_then(Value::as_str) {
        Some(c) if !c.is_empty() && c != "." => resolve_path(&base, c),
        _ => base,
    };
    let rows = cmd.args.get("rows").and_then(Value::as_u64).map(|r| r as u16);
    let cols = cmd.args.get("cols").and_then(Value::as_u64).map(|c| c as u16);
    let mut env = HashMap::new();
    if let Some(env_obj) = cmd.args.get("env").and_then(Value::as_object) {
        for (k, v) in env_obj {
            if let Some(vs) = v.as_str() {
                env.insert(k.clone(), vs.to_string());
            }
        }
    }
    let cwd_display = cwd.to_string_lossy().to_string();
    match shells.start_shell(StartShellSpec {
        shell_id: shell_id.to_string(),
        session_id: session_id.to_string(),
        command: command_str.to_string(),
        cwd,
        rows,
        cols,
        env,
    }) {
        Ok(payload) => ExecutorResult::ok(
            &cmd.id,
            json!({
                "mode": "pty",
                "command": command_str,
                "cwd": cwd_display,
                "result": payload,
                "shell_id": shell_id,
                "session_id": session_id,
            }),
        ),
        Err(msg) => ExecutorResult::err(&cmd.id, "shell_error", msg),
    }
}


pub async fn handle_shell_lookup(cmd: &ExecutorCommand, shells: &ShellManager) -> ExecutorResult {
    let Some(session_id) = cmd.session_id.as_deref() else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "shell.lookup_reserved requires session_id",
        );
    };
    let Some(shell_id) = cmd.args.get("shell_id").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "shell.lookup_reserved requires string 'shell_id'",
        );
    };
    let payload = shells.lookup_shell(session_id, shell_id);
    ExecutorResult::ok(&cmd.id, payload)
}


pub async fn handle_shell_list(cmd: &ExecutorCommand, shells: &ShellManager) -> ExecutorResult {
    let Some(session_id) = cmd.session_id.as_deref() else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "list_persistent_shells requires session_id",
        );
    };
    let payload = shells.list_shells(session_id);
    ExecutorResult::ok(&cmd.id, payload)
}


pub async fn handle_shell_send_input(cmd: &ExecutorCommand, shells: &ShellManager) -> ExecutorResult {
    let Some(session_id) = cmd.session_id.as_deref() else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "send_persistent_shell_input requires session_id",
        );
    };
    let Some(shell_id) = cmd.args.get("shell_id").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "send_persistent_shell_input requires string 'shell_id'",
        );
    };
    let Some(input_text) =
        cmd.args.get("input_text").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "send_persistent_shell_input requires string 'input_text'",
        );
    };
    let enter = cmd
        .args
        .get("enter")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    match shells
        .send_input(session_id, shell_id, input_text, enter)
    {
        Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
        Err(msg) => ExecutorResult::err(&cmd.id, "shell_error", msg),
    }
}


pub async fn handle_shell_read_output(cmd: &ExecutorCommand, shells: &ShellManager) -> ExecutorResult {
    let Some(session_id) = cmd.session_id.as_deref() else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "read_persistent_shell_output requires session_id",
        );
    };
    let Some(shell_id) = cmd.args.get("shell_id").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "read_persistent_shell_output requires string 'shell_id'",
        );
    };
    let lines = cmd
        .args
        .get("lines")
        .and_then(Value::as_u64)
        .unwrap_or(200) as usize;
    match shells.read_output(session_id, shell_id, lines) {
        Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
        Err(msg) => ExecutorResult::err(&cmd.id, "shell_error", msg),
    }
}


pub async fn handle_shell_resize(cmd: &ExecutorCommand, shells: &ShellManager) -> ExecutorResult {
    let Some(session_id) = cmd.session_id.as_deref() else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "resize_persistent_shell requires session_id",
        );
    };
    let Some(shell_id) = cmd.args.get("shell_id").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "resize_persistent_shell requires string 'shell_id'",
        );
    };
    let Some(rows) = cmd.args.get("rows").and_then(Value::as_u64) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "resize_persistent_shell requires integer 'rows'",
        );
    };
    let Some(cols) = cmd.args.get("cols").and_then(Value::as_u64) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "resize_persistent_shell requires integer 'cols'",
        );
    };
    if !(3..=500).contains(&rows) || !(20..=1600).contains(&cols) {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "resize_persistent_shell requires rows in 3..=500 and cols in 20..=1600",
        );
    }
    match shells
        .resize_shell(session_id, shell_id, rows as u16, cols as u16)
    {
        Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
        Err(msg) => ExecutorResult::err(&cmd.id, "shell_error", msg),
    }
}


pub async fn handle_shell_kill(cmd: &ExecutorCommand, shells: &ShellManager) -> ExecutorResult {
    let Some(session_id) = cmd.session_id.as_deref() else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "kill_persistent_shell requires session_id",
        );
    };
    let Some(shell_id) = cmd.args.get("shell_id").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "kill_persistent_shell requires string 'shell_id'",
        );
    };
    match shells.kill_shell(session_id, shell_id) {
        Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
        Err(msg) => ExecutorResult::err(&cmd.id, "shell_error", msg),
    }
}

