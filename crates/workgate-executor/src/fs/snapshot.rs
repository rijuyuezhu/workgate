//! L1 grounded file snapshot store and `read` path-selector parser.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use sha2::{Digest, Sha256};

#[derive(Debug, Clone)]
pub struct FileSnapshot {
    pub path: PathBuf,
    pub file_sha256: String,
    pub seen_ranges: Vec<(usize, usize)>,
}

#[derive(Debug, Clone, Default)]
pub struct SnapshotStore {
    inner: Arc<Mutex<HashMap<String, FileSnapshot>>>,
}

impl SnapshotStore {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn sha256_hex(bytes: &[u8]) -> String {
        let mut h = Sha256::new();
        h.update(bytes);
        format!("{:x}", h.finalize())
    }

    pub fn record(
        &self,
        path: PathBuf,
        file_sha256: String,
        seen_ranges: Vec<(usize, usize)>,
    ) -> String {
        let snapshot_id = file_sha256[..12.min(file_sha256.len())].to_string();
        if let Ok(mut guard) = self.inner.lock() {
            let entry = guard.entry(snapshot_id.clone()).or_insert_with(|| {
                FileSnapshot {
                    path: path.clone(),
                    file_sha256: file_sha256.clone(),
                    seen_ranges: Vec::new(),
                }
            });
            entry.path = path;
            entry.file_sha256 = file_sha256;
            entry.seen_ranges.extend(seen_ranges);
        }
        snapshot_id
    }

    pub fn verify(
        &self,
        snapshot_id: &str,
        expected_path: &Path,
        current_sha256: &str,
    ) -> Result<(), String> {
        let guard = self
            .inner
            .lock()
            .map_err(|_| "snapshot store lock poisoned".to_string())?;
        let Some(snap) = guard.get(snapshot_id) else {
            return Err(format!(
                "unknown or expired snapshot_id '{snapshot_id}'; re-read the file first"
            ));
        };
        if snap.path != expected_path {
            return Err(format!(
                "snapshot_id '{snapshot_id}' does not match target path"
            ));
        }
        if snap.file_sha256 != current_sha256 {
            return Err(format!(
                "stale snapshot_id '{snapshot_id}': file changed since it was read"
            ));
        }
        Ok(())
    }

    /// Verifies both snapshot freshness and that every 1-based line in `[start_line, end_line]`
    /// was covered by at least one `seen_ranges` entry from a prior `read`.
    pub fn verify_range(
        &self,
        snapshot_id: &str,
        expected_path: &Path,
        current_sha256: &str,
        start_line: usize,
        end_line: usize,
    ) -> Result<(), String> {
        self.verify(snapshot_id, expected_path, current_sha256)?;
        let guard = self
            .inner
            .lock()
            .map_err(|_| "snapshot store lock poisoned".to_string())?;
        let Some(snap) = guard.get(snapshot_id) else {
            return Err(format!("unknown snapshot_id '{snapshot_id}'"));
        };
        if snap.seen_ranges.is_empty() {
            return Ok(());
        }
        for line in start_line..=end_line {
            let covered = snap
                .seen_ranges
                .iter()
                .any(|&(lo, hi)| line >= lo && line <= hi);
            if !covered {
                return Err(format!(
                    "line {line} was not shown in snapshot '{snapshot_id}'; read that range before editing"
                ));
            }
        }
        Ok(())
    }
}

/// Parsed `read` selector such as `file.py:10-20,30+5:raw`.
#[derive(Debug, Clone)]
pub struct ReadSelector {
    pub path: String,
    pub ranges: Vec<(usize, usize)>,
    pub raw: bool,
}

pub fn parse_read_selector(input: &str) -> ReadSelector {
    let mut s = input.trim();
    let mut raw = false;
    if let Some(stripped) = s.strip_suffix(":raw") {
        raw = true;
        s = stripped;
    }
    // Find last `:` that precedes a valid line selector (avoid splitting Windows drive `C:\...`)
    if let Some(idx) = s.rfind(':') {
        let candidate = &s[idx + 1..];
        if idx > 1 && !candidate.is_empty() && !candidate.contains(['/', '\\']) {
            if let Some(ranges) = parse_ranges(candidate) {
                return ReadSelector {
                    path: s[..idx].to_string(),
                    ranges,
                    raw,
                };
            }
        }
    }
    ReadSelector {
        path: s.to_string(),
        ranges: Vec::new(),
        raw,
    }
}

fn parse_ranges(spec: &str) -> Option<Vec<(usize, usize)>> {
    let mut out = Vec::new();
    for part in spec.split(',') {
        let part = part.trim();
        if let Some((a, b)) = part.split_once('-') {
            let start: usize = a.parse().ok()?;
            let end: usize = b.parse().ok()?;
            if start == 0 || end < start {
                return None;
            }
            out.push((start, end));
        } else if let Some((a, count)) = part.split_once('+') {
            let start: usize = a.parse().ok()?;
            let len: usize = count.parse().ok()?;
            if start == 0 || len == 0 {
                return None;
            }
            out.push((start, start + len - 1));
        } else {
            let line: usize = part.parse().ok()?;
            if line == 0 {
                return None;
            }
            out.push((line, line));
        }
    }
    Some(out)
}

pub fn format_numbered_content(
    display_path: &str,
    snapshot_id: &str,
    lines: &[(usize, &str)],
) -> String {
    let mut parts = Vec::with_capacity(lines.len() + 1);
    parts.push(format!("[{display_path}#{snapshot_id}]"));
    for (num, text) in lines {
        parts.push(format!("{num}:{text}"));
    }
    parts.join("\n")
}

pub fn display_rel_path(workdir: &Path, full: &Path) -> String {
    full.strip_prefix(workdir)
        .unwrap_or(full)
        .to_string_lossy()
        .replace('\\', "/")
}
