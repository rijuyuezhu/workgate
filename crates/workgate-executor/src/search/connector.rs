//! L1 connector-style workspace search and fetch handlers (`workspace_search`, `fetch`).

use std::path::Path;

use serde_json::{json, Value};
use tokio::fs;
use walkdir::WalkDir;

use crate::path::{resolve_path, truncate_utf8};
use crate::protocol::{ExecutorCommand, ExecutorResult};

const MAX_CONNECTOR_RESULTS: usize = 50;
const MAX_CONNECTOR_FILE_BYTES: u64 = 1024 * 1024;
const MAX_FETCH_BYTES: usize = 2 * 1024 * 1024;

pub async fn handle_workspace_search(
    cmd: &ExecutorCommand,
    workdir: &Path,
) -> ExecutorResult {
    let Some(query) = cmd.args.get("query").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "workspace_search requires query",
        );
    };
    let needle = query.trim().to_lowercase();
    if needle.is_empty() {
        return ExecutorResult::ok(&cmd.id, json!({ "results": [] }));
    }

    let mut results = Vec::new();
    for entry in WalkDir::new(workdir)
        .follow_links(false)
        .into_iter()
        .filter_entry(|e| {
            let name = e.file_name().to_string_lossy();
            !(e.file_type().is_dir()
                && matches!(
                    name.as_ref(),
                    ".git" | "node_modules" | ".venv" | "target" | "__pycache__"
                ))
        })
        .flatten()
    {
        if !entry.file_type().is_file() {
            continue;
        }
        let Ok(meta) = entry.metadata() else {
            continue;
        };
        if meta.len() > MAX_CONNECTOR_FILE_BYTES {
            continue;
        }
        let Ok(content) = std::fs::read_to_string(entry.path()) else {
            continue;
        };
        if content.to_lowercase().contains(&needle) {
            let rel = entry
                .path()
                .strip_prefix(workdir)
                .unwrap_or(entry.path())
                .to_string_lossy()
                .replace('\\', "/");
            results.push(json!({
                "id": rel,
                "title": rel,
                "url": format!("workgate://workspace/{rel}"),
            }));
            if results.len() >= MAX_CONNECTOR_RESULTS {
                break;
            }
        }
    }

    ExecutorResult::ok(&cmd.id, json!({ "results": results }))
}

pub async fn handle_fetch(
    cmd: &ExecutorCommand,
    workdir: &Path,
) -> ExecutorResult {
    let Some(id) = cmd.args.get("id").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "fetch requires id");
    };
    let full = resolve_path(workdir, id);
    let bytes = match fs::read(&full).await {
        Ok(b) => b,
        Err(err) => {
            return ExecutorResult::err(
                &cmd.id,
                "io_error",
                format!("failed to fetch {}: {err}", full.display()),
            )
        }
    };
    let (text, truncated) = truncate_utf8(&bytes, MAX_FETCH_BYTES);
    let rel = full
        .strip_prefix(workdir)
        .unwrap_or(&full)
        .to_string_lossy()
        .replace('\\', "/");
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "id": rel,
            "title": rel,
            "text": text,
            "url": format!("workgate://workspace/{rel}"),
            "metadata": {
                "bytes": bytes.len(),
                "truncated": truncated,
            },
        }),
    )
}
