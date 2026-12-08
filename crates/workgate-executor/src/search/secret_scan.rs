//! L1 heuristic secret scanner handler.

use std::path::Path;

use globset::Glob;
use regex::RegexBuilder;
use serde_json::{json, Value};
use walkdir::WalkDir;

use crate::path::resolve_path;
use crate::protocol::{ExecutorCommand, ExecutorResult};

pub async fn handle_secret_scan(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let max_results = cmd
        .args
        .get("max_results")
        .and_then(Value::as_u64)
        .unwrap_or(200) as usize;
    let glob_matcher = match cmd.args.get("glob").and_then(Value::as_str) {
        Some(pat) if !pat.is_empty() => match Glob::new(pat) {
            Ok(g) => Some(g.compile_matcher()),
            Err(err) => {
                return ExecutorResult::err(
                    &cmd.id,
                    "invalid_pattern",
                    format!("invalid glob pattern: {err}"),
                );
            }
        },
        _ => None,
    };
    let base = workdir.to_path_buf();
    let root = match cmd.args.get("cwd").and_then(Value::as_str) {
        Some(c) if !c.is_empty() && c != "." => resolve_path(&base, c),
        _ => base,
    };

    let rules: [(&str, &str); 7] = [
        ("aws_access_key", r"AKIA[0-9A-Z]{16}"),
        ("github_token", r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}"),
        ("github_pat", r"github_pat_[A-Za-z0-9_]{20,}"),
        ("private_key_header", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
        ("slack_token", r"xox[baprs]-[A-Za-z0-9-]{10,}"),
        ("openai_key", r"sk-[A-Za-z0-9]{20,}"),
        (
            "generic_secret_assignment",
            r#"(?i)\b(?:password|passwd|secret|api_key|apikey|access_token|auth_token)\b\s*[:=]\s*['"][^'"\s]{8,}['"]"#,
        ),
    ];
    let compiled: Vec<(&str, regex::Regex)> = rules
        .iter()
        .filter_map(|(name, pat)| {
            RegexBuilder::new(pat).build().ok().map(|re| (*name, re))
        })
        .collect();

    let mut findings = Vec::new();
    let mut truncated = false;
    for entry in WalkDir::new(&root)
        .sort_by_file_name()
        .into_iter()
        .filter_map(Result::ok)
    {
        if !entry.file_type().is_file() {
            continue;
        }
        let rel = entry
            .path()
            .strip_prefix(&root)
            .unwrap_or(entry.path())
            .to_string_lossy()
            .into_owned();
        if rel.starts_with(".git/") || rel.contains("/.git/") {
            continue;
        }
        if let Some(ref matcher) = glob_matcher {
            let name = entry.file_name().to_string_lossy();
            if !matcher.is_match(rel.as_str())
                && !matcher.is_match(name.as_ref())
            {
                continue;
            }
        }
        let Ok(text) = std::fs::read_to_string(entry.path()) else {
            continue;
        };
        for (idx, line) in text.lines().enumerate() {
            for (rule_name, re) in &compiled {
                if let Some(m) = re.find(line) {
                    if findings.len() >= max_results {
                        truncated = true;
                        break;
                    }
                    let matched = m.as_str();
                    let prefix: String = matched.chars().take(4).collect();
                    let finding_path = entry
                        .path()
                        .strip_prefix(workdir)
                        .unwrap_or(entry.path())
                        .to_string_lossy()
                        .replace('\\', "/");
                    findings.push(json!({
                        "type": rule_name,
                        "rule": rule_name,
                        "path": finding_path,
                        "line": idx + 1,
                        "redacted_preview": format!("{prefix}****"),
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
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "findings": findings,
            "truncated": truncated,
            "truncated_files": 0,
            "skipped_files": 0,
        }),
    )
}

