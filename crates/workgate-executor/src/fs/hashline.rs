//! L1 grounded `hashline_edit` handler.
//!
//! Accepts `[path#snapshot_id]` headers followed by `line:text` anchor rows and
//! `+replacement` rows. Rejects stale snapshots, unseen/mismatched anchor text,
//! and overlapping hunks before writing atomically.

use std::collections::BTreeMap;
use std::path::Path;

use serde_json::{json, Value};
use tokio::fs;

use crate::fs::snapshot::{
    display_rel_path, format_numbered_content, SnapshotStore,
};
use crate::path::resolve_path;
use crate::protocol::{ExecutorCommand, ExecutorResult};

#[derive(Debug)]
struct ParsedHunk {
    path: String,
    snapshot_id: String,
    anchors: Vec<(usize, String)>,
    replacement: Vec<String>,
}

fn parse_header(line: &str) -> Option<(String, String)> {
    let trimmed = line.trim();
    if !(trimmed.starts_with('[') && trimmed.ends_with(']')) {
        return None;
    }
    let inner = &trimmed[1..trimmed.len() - 1];
    let (path, snap) = inner.rsplit_once('#')?;
    if path.is_empty() || snap.is_empty() {
        return None;
    }
    Some((path.to_string(), snap.to_string()))
}

fn parse_anchor(line: &str) -> Option<(usize, String)> {
    let (num_str, text) = line.split_once(':')?;
    let num: usize = num_str.trim().parse().ok()?;
    if num == 0 {
        return None;
    }
    Some((num, text.to_string()))
}

fn parse_hunks(input: &str) -> Result<Vec<ParsedHunk>, String> {
    let mut hunks: Vec<ParsedHunk> = Vec::new();
    let mut current_header: Option<(String, String)> = None;
    let mut anchors: Vec<(usize, String)> = Vec::new();
    let mut replacement: Vec<String> = Vec::new();
    let mut in_replacement = false;

    let flush = |hunks: &mut Vec<ParsedHunk>,
                 header: &Option<(String, String)>,
                 anchors: &mut Vec<(usize, String)>,
                 replacement: &mut Vec<String>,
                 in_replacement: &mut bool|
     -> Result<(), String> {
        if anchors.is_empty() && replacement.is_empty() {
            return Ok(());
        }
        let Some((path, snap)) = header.clone() else {
            return Err("hashline_edit hunk missing [path#snapshot_id] header".into());
        };
        if anchors.is_empty() {
            return Err("hashline_edit hunk must include at least one line:text anchor".into());
        }
        hunks.push(ParsedHunk {
            path,
            snapshot_id: snap,
            anchors: std::mem::take(anchors),
            replacement: std::mem::take(replacement),
        });
        *in_replacement = false;
        Ok(())
    };

    for raw_line in input.lines() {
        if raw_line.trim().is_empty() {
            flush(
                &mut hunks,
                &current_header,
                &mut anchors,
                &mut replacement,
                &mut in_replacement,
            )?;
            continue;
        }
        if let Some(hdr) = parse_header(raw_line) {
            flush(
                &mut hunks,
                &current_header,
                &mut anchors,
                &mut replacement,
                &mut in_replacement,
            )?;
            current_header = Some(hdr);
            continue;
        }
        if let Some(rep) = raw_line.strip_prefix('+') {
            in_replacement = true;
            replacement.push(rep.to_string());
            continue;
        }
        if let Some(anchor) = parse_anchor(raw_line) {
            if in_replacement {
                flush(
                    &mut hunks,
                    &current_header,
                    &mut anchors,
                    &mut replacement,
                    &mut in_replacement,
                )?;
            }
            anchors.push(anchor);
            continue;
        }
        return Err(format!("unrecognized hashline_edit line: {raw_line}"));
    }
    flush(
        &mut hunks,
        &current_header,
        &mut anchors,
        &mut replacement,
        &mut in_replacement,
    )?;

    if hunks.is_empty() {
        return Err("hashline_edit requires at least one hunk".into());
    }
    Ok(hunks)
}

pub async fn handle_hashline_edit(
    cmd: &ExecutorCommand,
    snapshots: &SnapshotStore,
    workdir: &Path,
) -> ExecutorResult {
    let Some(input) = cmd.args.get("input").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "hashline_edit requires input",
        );
    };
    let hunks = match parse_hunks(input) {
        Ok(h) => h,
        Err(msg) => return ExecutorResult::err(&cmd.id, "invalid_args", msg),
    };

    // Group hunks by target path while preserving order
    let mut by_file: BTreeMap<String, Vec<usize>> = BTreeMap::new();
    for (idx, h) in hunks.iter().enumerate() {
        by_file.entry(h.path.clone()).or_default().push(idx);
    }

    let mut applied_hunks: Vec<Value> = Vec::with_capacity(hunks.len());
    let mut combined_diff = String::new();
    let mut total_replacement_lines: usize = 0;

    for (raw_path, indices) in by_file {
        let full = resolve_path(workdir, &raw_path);
        let original_bytes = match fs::read(&full).await {
            Ok(b) => b,
            Err(err) => {
                return ExecutorResult::err(
                    &cmd.id,
                    "io_error",
                    format!("failed to read {}: {err}", full.display()),
                )
            }
        };
        let original_sha = SnapshotStore::sha256_hex(&original_bytes);
        let original_text = match String::from_utf8(original_bytes) {
            Ok(s) => s,
            Err(err) => {
                return ExecutorResult::err(
                    &cmd.id,
                    "invalid_utf8",
                    format!("file is not valid UTF-8: {err}"),
                )
            }
        };
        let trailing_newline = original_text.ends_with('\n');
        let mut lines: Vec<String> =
            original_text.lines().map(ToOwned::to_owned).collect();

        // Validate all hunks for this file before mutating
        let mut ranges: Vec<(usize, usize, usize)> = Vec::new();
        for &idx in &indices {
            let h = &hunks[idx];
            let start = h.anchors.first().map(|(n, _)| *n).unwrap_or(1);
            let end = h.anchors.last().map(|(n, _)| *n).unwrap_or(start);
            if let Err(err) = snapshots.verify_range(&h.snapshot_id, &full, &original_sha, start, end) {
                return ExecutorResult::err(&cmd.id, "stale_snapshot", err);
            }
            if end > lines.len() || start > end {
                return ExecutorResult::err(
                    &cmd.id,
                    "invalid_range",
                    format!("anchor lines {start}-{end} out of bounds (file has {} lines)", lines.len()),
                );
            }
            for (line_num, expected_text) in &h.anchors {
                if lines[*line_num - 1] != *expected_text {
                    return ExecutorResult::err(
                        &cmd.id,
                        "anchor_mismatch",
                        format!(
                            "line {line_num} does not match expected text in {}",
                            display_rel_path(workdir, &full)
                        ),
                    );
                }
            }
            ranges.push((start, end, idx));
        }

        // Check for overlaps and apply bottom-to-top
        ranges.sort_by_key(|&(s, _, _)| s);
        for pair in ranges.windows(2) {
            if pair[0].1 >= pair[1].0 {
                return ExecutorResult::err(
                    &cmd.id,
                    "overlapping_hunks",
                    "hashline_edit hunks must not overlap",
                );
            }
        }
        for &(start, end, idx) in ranges.iter().rev() {
            let old_lines: Vec<String> = lines[(start - 1)..end].to_vec();
            let rep = &hunks[idx].replacement;
            lines.splice((start - 1)..end, rep.iter().cloned());
            total_replacement_lines += rep.len();
            combined_diff.push_str(&format!(
                "@@ -{start},{} +{start},{} @@\n",
                end - start + 1,
                rep.len()
            ));
            for old in &old_lines {
                combined_diff.push_str(&format!("-{old}\n"));
            }
            for new_l in rep {
                combined_diff.push_str(&format!("+{new_l}\n"));
            }
        }

        let mut new_text = lines.join("\n");
        if trailing_newline && !new_text.is_empty() {
            new_text.push('\n');
        }
        if let Err(err) = fs::write(&full, new_text.as_bytes()).await {
            return ExecutorResult::err(
                &cmd.id,
                "io_error",
                format!("failed to write {}: {err}", full.display()),
            );
        }

        let new_sha = SnapshotStore::sha256_hex(new_text.as_bytes());
        let display = display_rel_path(workdir, &full);
        let new_lines: Vec<&str> = new_text.lines().collect();
        let new_snap = snapshots.record(
            full.clone(),
            new_sha,
            vec![(1, new_lines.len().max(1))],
        );

        for &(start, end, idx) in &ranges {
            let ctx_start = start.saturating_sub(2).max(1);
            let ctx_end = (start + hunks[idx].replacement.len() + 2)
                .min(new_lines.len());
            let slice: Vec<(usize, &str)> = if new_lines.is_empty() || ctx_start > ctx_end {
                Vec::new()
            } else {
                (ctx_start..=ctx_end)
                    .map(|n| (n, new_lines[n - 1]))
                    .collect()
            };
            let numbered = format_numbered_content(&display, &new_snap, &slice);
            applied_hunks.push(json!({
                "path": display,
                "start_line": start,
                "end_line": end,
                "replacement_line_count": hunks[idx].replacement.len(),
                "context": {
                    "path": display,
                    "snapshot_id": new_snap,
                    "start_line": if slice.is_empty() { Value::Null } else { json!(ctx_start) },
                    "end_line": if slice.is_empty() { Value::Null } else { json!(ctx_end) },
                    "numbered_content": numbered,
                    "truncated": false,
                }
            }));
        }
    }

    let first_path = applied_hunks
        .first()
        .and_then(|v| v.get("path"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let first_start = applied_hunks
        .first()
        .and_then(|v| v.get("start_line"))
        .and_then(Value::as_u64)
        .unwrap_or(1);
    let last_end = applied_hunks
        .last()
        .and_then(|v| v.get("end_line"))
        .and_then(Value::as_u64)
        .unwrap_or(first_start);

    ExecutorResult::ok(
        &cmd.id,
        json!({
            "path": first_path,
            "start_line": first_start,
            "end_line": last_end,
            "replacement_line_count": total_replacement_lines,
            "diff": combined_diff,
            "hunk_count": applied_hunks.len(),
            "hunks": applied_hunks,
        }),
    )
}
