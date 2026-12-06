//! L1 regex/literal content search handler.

use std::path::Path;

use regex::RegexBuilder;
use serde_json::{json, Value};
use walkdir::WalkDir;

use crate::protocol::{ExecutorCommand, ExecutorResult};

pub async fn handle_search(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let Some(pattern) = cmd.args.get("pattern").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "search requires string 'pattern'",
        );
    };
    let use_regex = cmd
        .args
        .get("regex")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let case_sensitive = cmd
        .args
        .get("case_sensitive")
        .and_then(Value::as_bool)
        .unwrap_or(true);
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
    let mut matches = Vec::new();
    let mut truncated = false;
    for entry in WalkDir::new(&base).into_iter().filter_map(Result::ok) {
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
        for (idx, line) in text.lines().enumerate() {
            if re.is_match(line) {
                if matches.len() >= max_results {
                    truncated = true;
                    break;
                }
                matches.push(json!({
                    "path": rel,
                    "line": idx + 1,
                    "text": line,
                }));
            }
        }
        if truncated {
            break;
        }
    }
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "matches": matches,
            "truncated": truncated,
        }),
    )
}

