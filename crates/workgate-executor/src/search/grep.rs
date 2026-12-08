//! L1 regex/literal content search handler with skip pagination, paths scoping, and gitignore toggle.

use std::path::{Path, PathBuf};

use regex::RegexBuilder;
use serde_json::{json, Value};
use walkdir::WalkDir;

use crate::path::resolve_path;
use crate::protocol::{ExecutorCommand, ExecutorResult};

fn is_ignored_dir(name: &str) -> bool {
    matches!(name, ".git" | "node_modules" | "target" | ".venv" | "__pycache__")
}

pub async fn handle_search(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let Some(pattern) = cmd.args.get("pattern").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "search requires string 'pattern'",
        );
    };
    let use_regex = cmd.args.get("regex").and_then(Value::as_bool).unwrap_or(true);
    let case_sensitive = cmd
        .args
        .get("case_sensitive")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let gitignore = cmd
        .args
        .get("gitignore")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let skip = cmd.args.get("skip").and_then(Value::as_u64).unwrap_or(0) as usize;
    let max_results = cmd
        .args
        .get("max_results")
        .and_then(Value::as_u64)
        .unwrap_or(200) as usize;

    let compiled_pattern = if use_regex {
        pattern.to_string()
    } else {
        regex::escape(pattern)
    };
    let re = match RegexBuilder::new(&compiled_pattern)
        .case_insensitive(!case_sensitive)
        .build()
    {
        Ok(r) => r,
        Err(err) => {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_pattern",
                format!("invalid search pattern: {err}"),
            );
        }
    };

    let base = workdir.to_path_buf();
    let roots: Vec<PathBuf> = match cmd.args.get("paths") {
        Some(Value::String(s)) if !s.trim().is_empty() => vec![resolve_path(&base, s)],
        Some(Value::Array(arr)) => arr
            .iter()
            .filter_map(Value::as_str)
            .map(|s| resolve_path(&base, s))
            .collect(),
        _ => vec![base.clone()],
    };

    let mut matches = Vec::new();
    let mut seen_matches = 0usize;
    let mut truncated = false;
    for root in roots {
        let iter = WalkDir::new(&root)
            .sort_by_file_name()
            .into_iter()
            .filter_entry(|e| {
                if !gitignore {
                    return true;
                }
                if e.depth() == 0 {
                    return true;
                }
                !(e.file_type().is_dir()
                    && e.file_name().to_str().map(is_ignored_dir).unwrap_or(false))
            });
        for entry in iter.filter_map(Result::ok) {
            if !entry.file_type().is_file() {
                continue;
            }
            let Ok(text) = std::fs::read_to_string(entry.path()) else {
                continue;
            };
            let rel = entry
                .path()
                .strip_prefix(&base)
                .unwrap_or(entry.path())
                .to_string_lossy()
                .into_owned();
            let file_sha256 = {
                use sha2::{Digest, Sha256};
                let d = Sha256::digest(text.as_bytes());
                d.iter().map(|b| format!("{b:02x}")).collect::<String>()
            };
            let snap_id = &file_sha256[..12.min(file_sha256.len())];
            for (idx, line) in text.lines().enumerate() {
                if let Some(m) = re.find(line) {
                    if seen_matches < skip {
                        seen_matches += 1;
                        continue;
                    }
                    if matches.len() >= max_results {
                        truncated = true;
                        break;
                    }
                    seen_matches += 1;
                    let line_num = idx + 1;
                    let numbered_line = format!("[{rel}#{snap_id}]\n{line_num}:{line}");
                    matches.push(json!({
                        "path": rel,
                        "line": line_num,
                        "column": m.start() + 1,
                        "text": line,
                        "session_id": cmd.session_id,
                        "snapshot_id": snap_id,
                        "file_sha256": file_sha256,
                        "numbered_line": numbered_line,
                    }));
                }
            }
            if truncated {
                break;
            }
        }
        if truncated {
            break;
        }
    }
    let numbered_content: String = matches
        .iter()
        .map(|m| {
            format!(
                "{}:{}:{}",
                m["path"].as_str().unwrap_or(""),
                m["line"].as_u64().unwrap_or(0),
                m["text"].as_str().unwrap_or(""),
            )
        })
        .collect::<Vec<_>>()
        .join("\n");
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "ok": true,
            "matches": matches,
            "count": matches.len(),
            "numbered_content": numbered_content,
            "truncated": truncated,
            "skipped": skip,
            "stderr": "",
        }),
    )
}
