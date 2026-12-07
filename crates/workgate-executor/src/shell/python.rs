//! L1 ad hoc Python execution handler (`run_python_code`).

use std::path::Path;
use std::time::Duration;

use serde_json::{json, Value};
use tokio::fs;
use tokio::process::Command;
use tokio::time::timeout;
use std::sync::atomic::{AtomicU64, Ordering};

use crate::path::{resolve_path, truncate_utf8};
use crate::protocol::{ExecutorCommand, ExecutorResult};

const DEFAULT_PYTHON_TIMEOUT_S: u64 = 60;
const DEFAULT_MAX_OUTPUT_BYTES: usize = 256 * 1024;

fn python_executable() -> &'static str {
    if cfg!(windows) {
        "python"
    } else {
        "python3"
    }
}

pub async fn handle_run_python_code(
    cmd: &ExecutorCommand,
    workdir: &Path,
) -> ExecutorResult {
    let Some(code) = cmd.args.get("code").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "run_python_code requires code",
        );
    };
    let cwd = match cmd.args.get("cwd").and_then(Value::as_str) {
        Some(c) if !c.is_empty() && c != "." => resolve_path(workdir, c),
        _ => workdir.to_path_buf(),
    };
    let timeout_s = cmd
        .args
        .get("timeout_s")
        .and_then(Value::as_u64)
        .unwrap_or(DEFAULT_PYTHON_TIMEOUT_S)
        .clamp(1, 3600);
    let max_output = cmd
        .args
        .get("max_output_bytes")
        .and_then(Value::as_u64)
        .map(|v| v as usize)
        .unwrap_or(DEFAULT_MAX_OUTPUT_BYTES)
        .clamp(1024, 4 * 1024 * 1024);

    let script_path = std::env::temp_dir()
        .join({ static SEQ: AtomicU64 = AtomicU64::new(0); format!("workgate_py_{}_{}.py", std::process::id(), SEQ.fetch_add(1, Ordering::Relaxed)) });
    if let Err(err) = fs::write(&script_path, code.as_bytes()).await {
        return ExecutorResult::err(
            &cmd.id,
            "io_error",
            format!("failed to write temporary python script: {err}"),
        );
    }

    let mut proc = Command::new(python_executable());
    proc.arg(&script_path).current_dir(&cwd);
    if let Some(env_map) = cmd.args.get("env").and_then(Value::as_object) {
        for (k, v) in env_map {
            if let Some(val) = v.as_str() {
                proc.env(k, val);
            }
        }
    }

    let outcome = timeout(Duration::from_secs(timeout_s), proc.output()).await;
    let _ = fs::remove_file(&script_path).await;

    let script_str = script_path.to_string_lossy().to_string();
    let cmd_str = format!("{} {}", python_executable(), script_str);
    let cwd_str = cwd.to_string_lossy().to_string();
    match outcome {
        Ok(Ok(out)) => {
            let (stdout, stdout_trunc) = truncate_utf8(&out.stdout, max_output);
            let (stderr, stderr_trunc) = truncate_utf8(&out.stderr, max_output);
            let code = out.status.code().unwrap_or(-1);
            let truncated = stdout_trunc || stderr_trunc;
            let inner = json!({
                "ok": code == 0,
                "exit_code": code,
                "stdout": stdout,
                "stderr": stderr,
                "truncated": truncated,
                "timed_out": false,
            });
            ExecutorResult::ok(
                &cmd.id,
                json!({
                    "mode": "command",
                    "command": cmd_str,
                    "cwd": cwd_str,
                    "script_path": script_str,
                    "result": inner,
                    "exit_code": code,
                    "stdout": stdout,
                    "stderr": stderr,
                    "truncated": truncated,
                    "timed_out": false,
                }),
            )
        }
        Ok(Err(err)) => ExecutorResult::err(
            &cmd.id,
            "exec_failed",
            format!("failed to launch python: {err}"),
        ),
        Err(_) => {
            let msg = format!("command timed out after {timeout_s}s");
            let inner = json!({
                "exit_code": -1,
                "stdout": "",
                "stderr": msg,
                "truncated": false,
                "timed_out": true,
            });
            ExecutorResult::ok(
                &cmd.id,
                json!({
                    "mode": "command",
                    "command": cmd_str,
                    "cwd": cwd_str,
                    "script_path": script_str,
                    "result": inner,
                    "exit_code": -1,
                    "stdout": "",
                    "stderr": msg,
                    "truncated": false,
                    "timed_out": true,
                }),
            )
        }
    }
}
