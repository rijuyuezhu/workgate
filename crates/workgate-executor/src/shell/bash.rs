//! L1 bounded shell command execution handler.

use std::path::Path;
use std::process::Stdio;
use std::time::Duration;

use serde_json::{json, Value};
use tokio::process::Command;
use tokio::time::timeout;

use crate::path::{resolve_path, truncate_utf8};
use crate::protocol::{ExecutorCommand, ExecutorResult};

const DEFAULT_BASH_TIMEOUT_S: u64 = 60;
const DEFAULT_MAX_OUTPUT_BYTES: usize = 256 * 1024;

pub async fn handle_bash(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let Some(command_str) = cmd.args.get("command").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "bash requires string 'command'",
        );
    };

    let base = workdir.to_path_buf();
    let cwd = match cmd.args.get("cwd").and_then(Value::as_str) {
        Some(c) if !c.is_empty() && c != "." => resolve_path(&base, c),
        _ => base,
    };
    let timeout_s = cmd
        .args
        .get("timeout_s")
        .and_then(Value::as_u64)
        .unwrap_or(DEFAULT_BASH_TIMEOUT_S)
        .max(1);
    let max_output = cmd
        .args
        .get("max_output_bytes")
        .and_then(Value::as_u64)
        .map(|n| n as usize)
        .unwrap_or(DEFAULT_MAX_OUTPUT_BYTES);

    let mut proc = if cfg!(windows) {
        let mut c = Command::new("cmd");
        c.args(["/C", command_str]);
        c
    } else {
        let mut c = Command::new("bash");
        c.args(["-lc", command_str]);
        c
    };
    proc.current_dir(&cwd);
    if let Some(env_obj) = cmd.args.get("env").and_then(Value::as_object) {
        for (k, v) in env_obj {
            if let Some(vs) = v.as_str() {
                proc.env(k, vs);
            }
        }
    }

    proc.stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);
    #[cfg(unix)]
    {
        proc.process_group(0);
    }
    let child = match proc.spawn() {
        Ok(c) => c,
        Err(err) => {
            return ExecutorResult::err(
                &cmd.id,
                "execution_failed",
                format!("failed to spawn command: {err}"),
            );
        }
    };
    let child_pid = child.id();
    match timeout(Duration::from_secs(timeout_s), child.wait_with_output()).await {
        Ok(Ok(output)) => {
            let (stdout, stdout_truncated) =
                truncate_utf8(&output.stdout, max_output);
            let (stderr, stderr_truncated) =
                truncate_utf8(&output.stderr, max_output);
            ExecutorResult::ok(
                &cmd.id,
                json!({
                    "exit_code": output.status.code().unwrap_or(-1),
                    "stdout": stdout,
                    "stderr": stderr,
                    "truncated": stdout_truncated || stderr_truncated,
                    "timed_out": false,
                }),
            )
        }
        Ok(Err(err)) => ExecutorResult::err(
            &cmd.id,
            "execution_failed",
            format!("failed to collect command output: {err}"),
        ),
        Err(_) => {
            cleanup_process_tree(child_pid).await;
            ExecutorResult::ok(
                &cmd.id,
                json!({
                    "exit_code": -1,
                    "stdout": "",
                    "stderr": format!("command timed out after {timeout_s}s"),
                    "truncated": false,
                    "timed_out": true,
                }),
            )
        }
    }
}

async fn cleanup_process_tree(pid: Option<u32>) {
    let Some(pgid) = pid else { return };
    #[cfg(unix)]
    {
        let neg = format!("-{pgid}");
        let _ = std::process::Command::new("kill")
            .args(["-TERM", &neg])
            .status();
        tokio::time::sleep(Duration::from_millis(120)).await;
        let _ = std::process::Command::new("kill")
            .args(["-KILL", &neg])
            .status();
    }
    #[cfg(windows)]
    {
        let _ = std::process::Command::new("taskkill")
            .args(["/T", "/F", "/PID", &pgid.to_string()])
            .status();
    }
}

