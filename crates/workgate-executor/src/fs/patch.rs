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
    let started = std::time::Instant::now();
    if patch.trim_start().starts_with("*** Begin Patch") {
        return match apply_envelope_patch(patch, &cwd) {
            Ok(()) => ExecutorResult::ok(
                &cmd.id,
                json!({
                    "ok": true,
                    "exit_code": 0,
                    "timed_out": false,
                    "duration_ms": started.elapsed().as_millis() as u64,
                    "cwd": cwd.to_string_lossy(),
                    "command": "apply_patch envelope",
                    "stdout": "",
                    "stderr": "",
                    "truncated": false,
                    "patch_path": "",
                    "checked": true,
                    "applied": true,
                }),
            ),
            Err(msg) => ExecutorResult::err(&cmd.id, "apply_patch_failed", msg),
        };
    }
    let mut last_stdout = String::new();
    let mut last_stderr = String::new();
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
            Ok(out) if out.status.success() => {
                last_stdout = String::from_utf8_lossy(&out.stdout).into_owned();
                last_stderr = String::from_utf8_lossy(&out.stderr).into_owned();
            }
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
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "ok": true,
            "exit_code": 0,
            "timed_out": false,
            "duration_ms": started.elapsed().as_millis() as u64,
            "cwd": cwd.to_string_lossy(),
            "command": "git apply -",
            "stdout": last_stdout,
            "stderr": last_stderr,
            "truncated": false,
            "patch_path": "",
            "checked": true,
            "applied": true,
        }),
    )
}

fn validate_rel(rel: &str) -> Result<(), String> {
    if rel.is_empty() || rel.starts_with('/') || rel.split('/').any(|p| p == "..") {
        return Err(format!("patch path escapes cwd: {rel}"));
    }
    Ok(())
}

fn apply_envelope_patch(patch: &str, cwd: &Path) -> Result<(), String> {
    let lines: Vec<&str> = patch.lines().collect();
    let mut i = 0usize;
    while i < lines.len() && lines[i].trim().is_empty() {
        i += 1;
    }
    if lines.get(i).map(|s| s.trim()) != Some("*** Begin Patch") {
        return Err("missing *** Begin Patch".into());
    }
    i += 1;
    while i < lines.len() {
        let line = lines[i];
        if line.trim() == "*** End Patch" {
            return Ok(());
        }
        if let Some(rel) = line.strip_prefix("*** Add File: ") {
            let rel = rel.trim();
            validate_rel(rel)?;
            i += 1;
            let mut body = Vec::new();
            while i < lines.len() && !lines[i].starts_with("*** ") {
                body.push(lines[i].strip_prefix('+').unwrap_or(lines[i]));
                i += 1;
            }
            let target = cwd.join(rel);
            if let Some(parent) = target.parent() {
                std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
            }
            let mut text = body.join("\n");
            if !text.is_empty() {
                text.push('\n');
            }
            std::fs::write(&target, text).map_err(|e| e.to_string())?;
        } else if let Some(rel) = line.strip_prefix("*** Delete File: ") {
            let rel = rel.trim();
            validate_rel(rel)?;
            i += 1;
            let target = cwd.join(rel);
            if target.exists() {
                std::fs::remove_file(&target).map_err(|e| e.to_string())?;
            }
        } else if let Some(rel) = line.strip_prefix("*** Update File: ") {
            let rel = rel.trim();
            validate_rel(rel)?;
            i += 1;
            let mut move_to: Option<&str> = None;
            if let Some(m) = lines.get(i).and_then(|l| l.strip_prefix("*** Move to: ")) {
                let m = m.trim();
                validate_rel(m)?;
                move_to = Some(m);
                i += 1;
            }
            let target = cwd.join(rel);
            let orig = std::fs::read_to_string(&target)
                .map_err(|e| format!("failed to read {rel}: {e}"))?;
            let had_nl = orig.ends_with('\n');
            let mut file_lines: Vec<String> = orig.lines().map(str::to_string).collect();
            while i < lines.len() && !lines[i].starts_with("*** ") {
                if lines[i].starts_with("@@") {
                    i += 1;
                    let mut old_chunk: Vec<String> = Vec::new();
                    let mut new_chunk: Vec<String> = Vec::new();
                    while i < lines.len()
                        && !lines[i].starts_with("@@")
                        && !lines[i].starts_with("*** ")
                    {
                        let l = lines[i];
                        if let Some(rest) = l.strip_prefix('-') {
                            old_chunk.push(rest.to_string());
                        } else if let Some(rest) = l.strip_prefix('+') {
                            new_chunk.push(rest.to_string());
                        } else if let Some(rest) = l.strip_prefix(' ') {
                            old_chunk.push(rest.to_string());
                            new_chunk.push(rest.to_string());
                        }
                        i += 1;
                    }
                    if old_chunk.is_empty() {
                        file_lines.extend(new_chunk);
                    } else {
                        let pos = file_lines
                            .windows(old_chunk.len())
                            .position(|w| w == old_chunk.as_slice())
                            .ok_or_else(|| format!("hunk not found in {rel}"))?;
                        file_lines.splice(pos..(pos + old_chunk.len()), new_chunk);
                    }
                } else {
                    i += 1;
                }
            }
            let mut updated = file_lines.join("\n");
            if had_nl && !updated.is_empty() {
                updated.push('\n');
            }
            let dest = move_to.map(|m| cwd.join(m)).unwrap_or_else(|| target.clone());
            if let Some(parent) = dest.parent() {
                std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
            }
            std::fs::write(&dest, updated).map_err(|e| e.to_string())?;
            if move_to.is_some() && dest != target {
                let _ = std::fs::remove_file(&target);
            }
        } else {
            i += 1;
        }
    }
    Err("missing *** End Patch".into())
}

