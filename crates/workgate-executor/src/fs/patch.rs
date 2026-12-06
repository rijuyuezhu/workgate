//! L1 unified diff / apply_patch handler.

use std::path::Path;

use serde_json::{json, Value};
use tokio::process::Command;

use crate::path::resolve_path;
use crate::protocol::{ExecutorCommand, ExecutorResult};

pub async fn handle_apply_patch(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let Some(patch) = cmd.args.get("patch").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "apply_patch requires string 'patch'",
        );
    };
    for line in patch.lines() {
        if let Some(target) =
            line.strip_prefix("+++ ").or_else(|| line.strip_prefix("--- "))
        {
            let trimmed = target.trim();
            if trimmed == "/dev/null" {
                continue;
            }
            let clean = trimmed
                .strip_prefix("a/")
                .or_else(|| trimmed.strip_prefix("b/"))
                .unwrap_or(trimmed);
            if clean.starts_with('/') || clean.split('/').any(|p| p == "..")
            {
                return ExecutorResult::err(
                    &cmd.id,
                    "invalid_patch_path",
                    format!("patch path escapes cwd: {clean}"),
                );
            }
        }
    }
    let base = workdir.to_path_buf();
    let cwd = match cmd.args.get("cwd").and_then(Value::as_str) {
        Some(c) if !c.is_empty() && c != "." => resolve_path(&base, c),
        _ => base,
    };
    for check_only in [true, false] {
        let mut proc = Command::new("git");
        proc.arg("apply");
        if check_only {
            proc.arg("--check");
        }
        proc.arg("-")
            .current_dir(&cwd)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped());
        let mut child = match proc.spawn() {
            Ok(c) => c,
            Err(err) => {
                return ExecutorResult::err(
                    &cmd.id,
                    "apply_patch_failed",
                    format!("failed to spawn git apply: {err}"),
                );
            }
        };
        if let Some(mut stdin) = child.stdin.take() {
            use tokio::io::AsyncWriteExt;
            let _ = stdin.write_all(patch.as_bytes()).await;
        }
        match child.wait_with_output().await {
            Ok(out) if out.status.success() => {}
            Ok(out) => {
                let stderr = String::from_utf8_lossy(&out.stderr);
                return ExecutorResult::err(
                    &cmd.id,
                    "apply_patch_failed",
                    format!("git apply failed: {}", stderr.trim()),
                );
            }
            Err(err) => {
                return ExecutorResult::err(
                    &cmd.id,
                    "apply_patch_failed",
                    format!("git apply wait failed: {err}"),
                );
            }
        }
    }
    ExecutorResult::ok(&cmd.id, json!({ "applied": true }))
}

