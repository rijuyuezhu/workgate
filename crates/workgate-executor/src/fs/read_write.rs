//! L1 filesystem read/write/list/delete handlers.

use std::path::Path;

use serde_json::{json, Value};
use tokio::fs;

use crate::path::{resolve_path, truncate_utf8};
use crate::protocol::{ExecutorCommand, ExecutorResult};

const DEFAULT_MAX_READ_BYTES: usize = 2 * 1024 * 1024;

pub async fn handle_read(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "read requires string 'path'",
        );
    };
    let base = workdir.to_path_buf();
    let path = resolve_path(&base, raw_path);
    match fs::read(&path).await {
        Ok(bytes) => {
            let (content, truncated) =
                truncate_utf8(&bytes, DEFAULT_MAX_READ_BYTES);
            ExecutorResult::ok(
                &cmd.id,
                json!({
                    "path": path.to_string_lossy(),
                    "content": content,
                    "bytes": bytes.len(),
                    "truncated": truncated,
                }),
            )
        }
        Err(err) => ExecutorResult::err(
            &cmd.id,
            "io_error",
            format!("failed to read {}: {err}", path.display()),
        ),
    }
}


pub async fn handle_write_file(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "write_file requires string 'path'",
        );
    };
    let Some(content) = cmd.args.get("content").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "write_file requires string 'content'",
        );
    };
    let overwrite = cmd
        .args
        .get("overwrite")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let base = workdir.to_path_buf();
    let path = resolve_path(&base, raw_path);
    if !overwrite && path.exists() {
        return ExecutorResult::err(
            &cmd.id,
            "already_exists",
            format!("file already exists: {}", path.display()),
        );
    }
    if let Some(parent) = path.parent() {
        if let Err(err) = fs::create_dir_all(parent).await {
            return ExecutorResult::err(
                &cmd.id,
                "io_error",
                format!("failed to create parent directory: {err}"),
            );
        }
    }
    match fs::write(&path, content.as_bytes()).await {
        Ok(()) => ExecutorResult::ok(
            &cmd.id,
            json!({
                "path": path.to_string_lossy(),
                "bytes": content.len(),
            }),
        ),
        Err(err) => ExecutorResult::err(
            &cmd.id,
            "io_error",
            format!("failed to write {}: {err}", path.display()),
        ),
    }
}


pub async fn handle_list_files(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let raw_path = cmd.args.get("path").and_then(Value::as_str).unwrap_or(".");
    let base = workdir.to_path_buf();
    let path = resolve_path(&base, raw_path);
    let mut reader = match fs::read_dir(&path).await {
        Ok(r) => r,
        Err(err) => {
            return ExecutorResult::err(
                &cmd.id,
                "io_error",
                format!("failed to list {}: {err}", path.display()),
            );
        }
    };
    let mut entries: Vec<Value> = Vec::new();
    while let Ok(Some(entry)) = reader.next_entry().await {
        let file_type = entry.file_type().await.ok();
        let kind = match file_type {
            Some(ft) if ft.is_dir() => "dir",
            Some(ft) if ft.is_symlink() => "symlink",
            _ => "file",
        };
        entries.push(json!({
            "name": entry.file_name().to_string_lossy(),
            "kind": kind,
        }));
    }
    entries.sort_by(|a, b| a["name"].as_str().cmp(&b["name"].as_str()));
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "path": path.to_string_lossy(),
            "entries": entries,
        }),
    )
}


pub async fn handle_delete_file_or_dir(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "delete_file_or_dir requires string 'path'",
        );
    };
    let recursive = cmd
        .args
        .get("recursive")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let base = workdir.to_path_buf();
    let path = resolve_path(&base, raw_path);
    let meta = match fs::symlink_metadata(&path).await {
        Ok(m) => m,
        Err(err) => {
            return ExecutorResult::err(
                &cmd.id,
                "io_error",
                format!("failed to stat {}: {err}", path.display()),
            );
        }
    };
    let res = if meta.is_dir() && !meta.file_type().is_symlink() {
        if recursive {
            fs::remove_dir_all(&path).await
        } else {
            fs::remove_dir(&path).await
        }
    } else {
        fs::remove_file(&path).await
    };
    match res {
        Ok(()) => ExecutorResult::ok(
            &cmd.id,
            json!({
                "path": path.to_string_lossy(),
                "deleted": true,
            }),
        ),
        Err(err) => ExecutorResult::err(
            &cmd.id,
            "io_error",
            format!("failed to delete {}: {err}", path.display()),
        ),
    }
}

