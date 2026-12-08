//! L0 disk-backed log and metadata persistence for detached background jobs.

use std::fs;
use std::path::{Path, PathBuf};
#[cfg(unix)]
use std::process::Stdio;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PersistedJobMeta {
    pub job_id: String,
    pub session_id: String,
    pub attempt: u64,
    pub name: Option<String>,
    pub pid: Option<u32>,
    pub status: String,
    pub exit_code: Option<i32>,
    pub started_at: f64,
    pub finished_at: Option<f64>,
}

pub fn jobs_state_dir() -> PathBuf {
    let dir = std::env::temp_dir().join("workgate-jobs");
    let _ = fs::create_dir_all(&dir);
    dir
}

pub fn job_artifact_paths(job_id: &str, attempt: u64) -> (PathBuf, PathBuf) {
    let safe: String = job_id
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || c == '-' || c == '_' {
                c
            } else {
                '_'
            }
        })
        .collect();
    let dir = jobs_state_dir();
    (
        dir.join(format!("{safe}_{attempt}.log")),
        dir.join(format!("{safe}_{attempt}.meta.json")),
    )
}

pub fn write_job_meta(path: &Path, meta: &PersistedJobMeta) {
    if let Ok(bytes) = serde_json::to_vec(meta) {
        let _ = fs::write(path, bytes);
    }
}

pub fn read_tail_lines(path: &Path, lines: usize) -> String {
    let Ok(raw) = fs::read(path) else {
        return String::new();
    };
    let text = String::from_utf8_lossy(&raw);
    let all: Vec<&str> = text.lines().collect();
    let start = all.len().saturating_sub(lines);
    all[start..].join("\n")
}

#[cfg(unix)]
pub fn pid_is_alive(pid: u32) -> bool {
    std::process::Command::new("kill")
        .args(["-0", &pid.to_string()])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .map(|s| s.success())
        .unwrap_or(false)
}

#[cfg(not(unix))]
pub fn pid_is_alive(_pid: u32) -> bool {
    false
}

pub fn recover_persisted_attempt(
    session_id: &str,
    job_id: &str,
    attempt: u64,
    lines: usize,
) -> Result<Value, String> {
    let (log_path, meta_path) = job_artifact_paths(job_id, attempt);
    let raw_meta = fs::read_to_string(&meta_path)
        .map_err(|_| format!("job attempt not found: {job_id}#{attempt}"))?;
    let meta: PersistedJobMeta = serde_json::from_str(&raw_meta)
        .map_err(|_| format!("job attempt not found: {job_id}#{attempt}"))?;
    if meta.session_id != session_id {
        return Err(format!(
            "job {job_id} does not belong to session {session_id}"
        ));
    }
    let status = if meta.status == "running" {
        if meta.pid.map(pid_is_alive).unwrap_or(false) {
            "running".to_string()
        } else {
            "succeeded".to_string()
        }
    } else {
        meta.status
    };
    Ok(json!({
        "job_id": meta.job_id,
        "session_id": meta.session_id,
        "attempt": meta.attempt,
        "name": meta.name,
        "status": status,
        "exit_code": meta.exit_code,
        "started_at": meta.started_at,
        "finished_at": meta.finished_at,
        "output": read_tail_lines(&log_path, lines),
    }))
}
