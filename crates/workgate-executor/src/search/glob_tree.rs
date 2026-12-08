//! L1 glob and directory tree handlers.

use std::path::Path;

use globset::Glob;
use serde_json::{json, Value};
use walkdir::WalkDir;

use crate::path::resolve_path;
use crate::protocol::{ExecutorCommand, ExecutorResult};

pub async fn handle_glob_search(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let Some(pattern) = cmd.args.get("pattern").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "glob_search requires string 'pattern'",
        );
    };
    let matcher = match Glob::new(pattern) {
        Ok(g) => g.compile_matcher(),
        Err(err) => {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_pattern",
                format!("invalid glob pattern: {err}"),
            );
        }
    };
    let max_results = cmd
        .args
        .get("max_results")
        .and_then(Value::as_u64)
        .unwrap_or(500) as usize;
    let base = workdir.to_path_buf();
    let root = match cmd.args.get("cwd").and_then(Value::as_str) {
        Some(c) if !c.is_empty() && c != "." => resolve_path(&base, c),
        _ => base,
    };

    let mut matches = Vec::new();
    let mut truncated = false;
    for entry in WalkDir::new(&root).into_iter().filter_map(Result::ok) {
        if entry.depth() == 0 {
            continue;
        }
        let Ok(rel) = entry.path().strip_prefix(&root) else {
            continue;
        };
        let rel_str = rel.to_string_lossy();
        let file_name = entry.file_name().to_string_lossy();
        if matcher.is_match(rel_str.as_ref())
            || matcher.is_match(file_name.as_ref())
        {
            if matches.len() >= max_results {
                truncated = true;
                break;
            }
            matches.push(rel_str.into_owned());
        }
    }
    matches.sort();
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "paths": matches,
            "truncated": truncated,
        }),
    )
}


pub async fn handle_tree_view(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let depth = cmd
        .args
        .get("depth")
        .and_then(Value::as_u64)
        .unwrap_or(3) as usize;
    let max_entries = cmd
        .args
        .get("max_entries")
        .and_then(Value::as_u64)
        .unwrap_or(500) as usize;
    let base = workdir.to_path_buf();
    let root = match cmd.args.get("cwd").and_then(Value::as_str) {
        Some(c) if !c.is_empty() && c != "." => resolve_path(&base, c),
        _ => base,
    };

    let mut entries = Vec::new();
    let mut truncated = false;
    for entry in WalkDir::new(&root)
        .max_depth(depth)
        .sort_by_file_name()
        .into_iter()
        .filter_map(Result::ok)
    {
        if entry.depth() == 0 {
            continue;
        }
        if entries.len() >= max_entries {
            truncated = true;
            break;
        }
        let rel = entry
            .path()
            .strip_prefix(&root)
            .unwrap_or(entry.path())
            .to_string_lossy()
            .into_owned();
        let label = if entry.file_type().is_dir() {
            format!("{rel}/")
        } else {
            rel
        };
        entries.push(label);
    }
    let exists = root.exists();
    let is_directory = root.is_dir();
    let count = entries.len();
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "root": root.to_string_lossy(),
            "exists": exists,
            "is_directory": is_directory,
            "entries": entries,
            "count": count,
            "truncated": truncated,
        }),
    )
}

