//! L1 filesystem read/write/list/delete handlers.

use std::path::Path;

use serde_json::{json, Value};
use tokio::fs;

use crate::fs::snapshot::{
    display_rel_path, format_numbered_content, parse_read_selector,
    SnapshotStore,
};
use crate::path::{resolve_path, truncate_utf8};
use crate::protocol::{ExecutorCommand, ExecutorResult};

const DEFAULT_MAX_READ_BYTES: usize = 2 * 1024 * 1024;

pub async fn handle_read(
    cmd: &ExecutorCommand,
    snapshots: &SnapshotStore,
    workdir: &Path,
) -> ExecutorResult {
    let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "read requires string 'path'",
        );
    };
    let sel = parse_read_selector(raw_path);
    let raw_mode = sel.raw
        || cmd.args.get("raw").and_then(Value::as_bool).unwrap_or(false);
    let path = resolve_path(workdir, &sel.path);
    match fs::read(&path).await {
        Ok(bytes) => {
            let file_sha256 = SnapshotStore::sha256_hex(&bytes);
            let (full_content, truncated) =
                truncate_utf8(&bytes, DEFAULT_MAX_READ_BYTES);
            let all_lines: Vec<&str> = full_content.lines().collect();
            let total_lines = all_lines.len();
            let ranges = if sel.ranges.is_empty() {
                if total_lines == 0 {
                    Vec::new()
                } else {
                    vec![(1, total_lines)]
                }
            } else {
                sel.ranges
                    .iter()
                    .filter_map(|&(s, e)| {
                        if s > total_lines || total_lines == 0 {
                            None
                        } else {
                            Some((s, e.min(total_lines)))
                        }
                    })
                    .collect()
            };
            let selected: Vec<(usize, &str)> = ranges
                .iter()
                .flat_map(|&(s, e)| (s..=e).map(|n| (n, all_lines[n - 1])))
                .collect();
            let snapshot_id =
                snapshots.record(path.clone(), file_sha256.clone(), ranges.clone());
            let display = display_rel_path(workdir, &path);
            let numbered =
                format_numbered_content(&display, &snapshot_id, &selected);
            let content = if raw_mode {
                if sel.ranges.is_empty() {
                    full_content.clone()
                } else {
                    selected
                        .iter()
                        .map(|(_, t)| *t)
                        .collect::<Vec<_>>()
                        .join("
")
                }
            } else {
                numbered.clone()
            };
            let start_line = selected.first().map(|(n, _)| *n);
            let end_line = selected.last().map(|(n, _)| *n);
            let seen_json: Vec<Value> = ranges
                .iter()
                .map(|&(s, e)| json!({"start": s, "end": e}))
                .collect();
            ExecutorResult::ok(
                &cmd.id,
                json!({
                    "kind": "file",
                    "path": display,
                    "raw": raw_mode,
                    "content": content,
                    "bytes": bytes.len(),
                    "truncated": truncated,
                    "snapshot_id": snapshot_id,
                    "file_sha256": file_sha256,
                    "file": {
                        "path": display,
                        "bytes": bytes.len(),
                        "total_lines": total_lines,
                        "start_line": start_line,
                        "end_line": end_line,
                        "line_count": selected.len(),
                        "session_id": cmd.session_id,
                        "snapshot_id": snapshot_id,
                        "file_sha256": file_sha256,
                        "seen_ranges": seen_json,
                        "truncated": truncated,
                    },
                }),
            )
        }
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => ExecutorResult::err_typed(
            &cmd.id,
            "FileNotFoundError",
            format!("File not found: {}", path.display()),
        ),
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
    let existed = path.exists();
    if !overwrite && existed {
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
                "path": display_rel_path(workdir, &path),
                "bytes": content.len(),
                "created": !existed,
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
    let recursive = cmd
        .args
        .get("recursive")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let max_entries = cmd
        .args
        .get("max_entries")
        .and_then(Value::as_u64)
        .unwrap_or(500) as usize;
    let base = workdir.to_path_buf();
    let path = resolve_path(&base, raw_path);
    if !path.is_dir() {
        return ExecutorResult::err(
            &cmd.id,
            "io_error",
            format!("failed to list {}: not a directory", path.display()),
        );
    }
    let mut walker = walkdir::WalkDir::new(&path).sort_by_file_name();
    if !recursive {
        walker = walker.max_depth(1);
    }
    let mut entries: Vec<Value> = Vec::new();
    let mut truncated = false;
    for entry in walker.into_iter().filter_map(Result::ok) {
        if entry.depth() == 0 {
            continue;
        }
        if entries.len() >= max_entries {
            truncated = true;
            break;
        }
        let ft = entry.file_type();
        let kind = if ft.is_dir() {
            "dir"
        } else if ft.is_symlink() {
            "symlink"
        } else {
            "file"
        };
        let rel_name = entry
            .path()
            .strip_prefix(&path)
            .unwrap_or(entry.path())
            .to_string_lossy()
            .replace('\\', "/");
        let rel_path = display_rel_path(workdir, entry.path());
        let meta = entry.metadata().ok();
        let size = if kind == "file" { meta.as_ref().map(|m| m.len()) } else { None };
        let modified = meta
            .as_ref()
            .and_then(|m| m.modified().ok())
            .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
            .map(|d| d.as_secs_f64())
            .unwrap_or(0.0);
        entries.push(json!({
            "name": rel_name,
            "path": rel_path,
            "kind": kind,
            "type": kind,
            "size": size,
            "modified": modified,
        }));
    }
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "path": path.to_string_lossy(),
            "limit_count": max_entries,
            "count": entries.len(),
            "is_truncated": truncated,
            "truncated": truncated,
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
    let kind = if meta.file_type().is_symlink() {
        "link"
    } else if meta.is_dir() {
        "directory"
    } else {
        "file"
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
                "path": display_rel_path(workdir, &path),
                "deleted": kind,
            }),
        ),
        Err(err) => ExecutorResult::err(
            &cmd.id,
            "io_error",
            format!("failed to delete {}: {err}", path.display()),
        ),
    }
}

