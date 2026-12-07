//! L1 line-level and grounded file edit handlers.

use std::path::Path;

use serde_json::{json, Value};
use tokio::fs;

use crate::fs::snapshot::SnapshotStore;
use crate::path::resolve_path;
use crate::protocol::{ExecutorCommand, ExecutorResult};

pub async fn handle_edit_lines(
    cmd: &ExecutorCommand,
    snapshots: &SnapshotStore,
    workdir: &Path,
) -> ExecutorResult {
    let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "edit_lines requires string 'path'",
        );
    };
    let Some(start_line) =
        cmd.args.get("start_line").and_then(Value::as_u64)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "edit_lines requires positive integer 'start_line'",
        );
    };
    let Some(end_line) = cmd.args.get("end_line").and_then(Value::as_u64)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "edit_lines requires positive integer 'end_line'",
        );
    };
    let Some(replacement) =
        cmd.args.get("replacement").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "edit_lines requires string 'replacement'",
        );
    };
    if start_line == 0 || end_line < start_line {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "edit_lines requires 1 <= start_line <= end_line",
        );
    }

    let base = workdir.to_path_buf();
    let path = resolve_path(&base, raw_path);
    let content = match fs::read_to_string(&path).await {
        Ok(c) => c,
        Err(err) => {
            return ExecutorResult::err(
                &cmd.id,
                "io_error",
                format!("failed to read {}: {err}", path.display()),
            );
        }
    };
    if let Some(snap_id) = cmd.args.get("snapshot_id").and_then(Value::as_str) {
        let current_sha = SnapshotStore::sha256_hex(content.as_bytes());
        if let Err(msg) = snapshots.verify_range(
            snap_id,
            &path,
            &current_sha,
            start_line as usize,
            end_line as usize,
        ) {
            return ExecutorResult::err(&cmd.id, "stale_snapshot", msg);
        }
    }
    let had_trailing_nl = content.ends_with('\n');
    let mut lines: Vec<&str> = content.lines().collect();
    let start_idx = (start_line - 1) as usize;
    let end_idx = end_line as usize;
    if end_idx > lines.len() {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_range",
            format!(
                "end_line {end_line} exceeds file line count {}",
                lines.len()
            ),
        );
    }
    let rep_lines: Vec<&str> = if replacement.is_empty() {
        Vec::new()
    } else {
        replacement.lines().collect()
    };
    let rep_count = rep_lines.len();
    let old_lines: Vec<String> = lines[start_idx..end_idx].iter().map(|s| (*s).to_string()).collect();
    let mut diff_text = format!(
        "@@ -{start_line},{} +{start_line},{rep_count} @@\n",
        old_lines.len()
    );
    for old_l in &old_lines {
        diff_text.push_str(&format!("-{old_l}\n"));
    }
    for new_l in &rep_lines {
        diff_text.push_str(&format!("+{new_l}\n"));
    }
    lines.splice(start_idx..end_idx, rep_lines);
    let mut updated = lines.join("\n");
    if had_trailing_nl && !updated.is_empty() {
        updated.push('\n');
    }
    let rel_display = path
        .strip_prefix(workdir)
        .unwrap_or(&path)
        .to_string_lossy()
        .replace('\\', "/");
    let sl = start_line as usize;
    let ctx_start = sl.saturating_sub(2).max(1);
    let ctx_end = (sl + rep_count + 1).min(lines.len()).max(ctx_start);
    let numbered: String = if lines.is_empty() {
        String::new()
    } else {
        (ctx_start..=ctx_end.min(lines.len()))
            .map(|ln| format!("{ln}:{}", lines[ln - 1]))
            .collect::<Vec<_>>()
            .join("\n")
    };
    match fs::write(&path, updated.as_bytes()).await {
        Ok(()) => ExecutorResult::ok(
            &cmd.id,
            json!({
                "path": rel_display,
                "lines": lines.len(),
                "start_line": start_line,
                "end_line": end_line,
                "replacement_line_count": rep_count,
                "diff": diff_text,
                "context": {
                    "path": rel_display,
                    "snapshot_id": null,
                    "start_line": if lines.is_empty() { Value::Null } else { json!(ctx_start) },
                    "end_line": if lines.is_empty() { Value::Null } else { json!(ctx_end.min(lines.len())) },
                    "truncated": false,
                    "numbered_content": numbered,
                },
            }),
        ),
        Err(err) => ExecutorResult::err(
            &cmd.id,
            "io_error",
            format!("failed to write {}: {err}", path.display()),
        ),
    }
}

