//! L1 bounded shell command execution handler.

use std::path::Path;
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

    let fut = proc.output();
    match timeout(Duration::from_secs(timeout_s), fut).await {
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
            format!("failed to spawn command: {err}"),
        ),
        Err(_) => ExecutorResult::ok(
            &cmd.id,
            json!({
                "exit_code": -1,
                "stdout": "",
                "stderr": format!("command timed out after {timeout_s}s"),
                "truncated": false,
                "timed_out": true,
            }),
        ),
    }
}

