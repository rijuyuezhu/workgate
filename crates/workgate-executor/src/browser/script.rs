//! L1 Python Playwright script runner (`browser_run_script`).

use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::fs;
use tokio::process::Command;
use tokio::time::timeout;

use crate::path::truncate_utf8;
use crate::protocol::{ExecutorCommand, ExecutorResult};

static SCRIPT_SEQ: AtomicU64 = AtomicU64::new(1);

pub async fn handle_browser_run_script(
    cmd: &ExecutorCommand,
    workdir: &Path,
) -> ExecutorResult {
    let Some(script) = cmd.args.get("script").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "browser_run_script requires script",
        );
    };
    let timeout_s = cmd
        .args
        .get("timeout_s")
        .and_then(Value::as_u64)
        .unwrap_or(60)
        .clamp(1, 600);
    let max_output = cmd
        .args
        .get("max_output_bytes")
        .and_then(Value::as_u64)
        .map(|v| v as usize)
        .unwrap_or(256 * 1024);

    let path = std::env::temp_dir().join(format!(
        "wg_browser_script_{}_{}.py",
        std::process::id(),
        SCRIPT_SEQ.fetch_add(1, Ordering::Relaxed)
    ));
    if let Err(err) = fs::write(&path, script.as_bytes()).await {
        return ExecutorResult::err(&cmd.id, "io_error", err.to_string());
    }
    let py = if cfg!(windows) { "python" } else { "python3" };
    let res = timeout(
        Duration::from_secs(timeout_s),
        Command::new(py).arg(&path).current_dir(workdir).output(),
    )
    .await;
    let _ = fs::remove_file(&path).await;
    match res {
        Ok(Ok(out)) => {
            let (stdout, s_tr) = truncate_utf8(&out.stdout, max_output);
            let (stderr, e_tr) = truncate_utf8(&out.stderr, max_output);
            ExecutorResult::ok(
                &cmd.id,
                json!({
                    "exit_code": out.status.code().unwrap_or(-1),
                    "stdout": stdout,
                    "stderr": stderr,
                    "truncated": s_tr || e_tr,
                    "timed_out": false,
                }),
            )
        }
        Ok(Err(err)) => ExecutorResult::err(&cmd.id, "exec_failed", err.to_string()),
        Err(_) => ExecutorResult::ok(
            &cmd.id,
            json!({
                "exit_code": -1,
                "stdout": "",
                "stderr": format!("browser_run_script timed out after {timeout_s}s"),
                "truncated": false,
                "timed_out": true,
            }),
        ),
    }
}
