//! L1 single-binary SHA-256 verified atomic self-update.

use std::path::{Path, PathBuf};

use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use crate::protocol::{ExecutorCommand, ExecutorResult};

pub fn compute_sha256_hex(bytes: &[u8]) -> String {
    let mut hasher = Sha256::new();
    hasher.update(bytes);
    format!("{:x}", hasher.finalize())
}

/// Atomically replace `target_exe` with `candidate_bytes` after verifying `expected_sha256`.
/// Preserves the prior executable at `<target_exe>.prev` for rollback.
pub fn apply_binary_update(
    target_exe: &Path,
    candidate_bytes: &[u8],
    expected_sha256: &str,
) -> Result<(String, PathBuf), String> {
    let expected = expected_sha256.trim().to_ascii_lowercase();
    if expected.len() != 64 || !expected.chars().all(|c| c.is_ascii_hexdigit()) {
        return Err("expected_sha256 must be a 64-character hex digest".into());
    }
    let actual = compute_sha256_hex(candidate_bytes);
    if actual != expected {
        return Err(format!(
            "SHA-256 mismatch: expected {expected}, got {actual}"
        ));
    }

    let parent = target_exe
        .parent()
        .ok_or_else(|| "target executable has no parent directory".to_string())?;
    let file_name = target_exe
        .file_name()
        .and_then(|n| n.to_str())
        .ok_or_else(|| "target executable has invalid filename".to_string())?;
    let staged = parent.join(format!(".{file_name}.new"));
    let backup = parent.join(format!("{file_name}.prev"));

    std::fs::write(&staged, candidate_bytes)
        .map_err(|e| format!("failed to write staged binary: {e}"))?;

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(
            &staged,
            std::fs::Permissions::from_mode(0o755),
        );
    }

    if target_exe.exists() {
        let _ = std::fs::remove_file(&backup);
        std::fs::rename(target_exe, &backup)
            .map_err(|e| format!("failed to back up current binary: {e}"))?;
    }
    if let Err(err) = std::fs::rename(&staged, target_exe) {
        if backup.exists() {
            let _ = std::fs::rename(&backup, target_exe);
        }
        let _ = std::fs::remove_file(&staged);
        return Err(format!("failed to swap updated binary: {err}"));
    }
    Ok((actual, backup))
}

pub async fn fetch_candidate_bytes(
    url: Option<&str>,
    from_file: Option<&Path>,
) -> Result<Vec<u8>, String> {
    if let Some(path) = from_file {
        return std::fs::read(path)
            .map_err(|e| format!("failed to read {}: {e}", path.display()));
    }
    let Some(url) = url else {
        return Err("self-update requires either url or from_file".into());
    };
    let resp = reqwest::get(url)
        .await
        .map_err(|e| format!("failed to download {url}: {e}"))?;
    if !resp.status().is_success() {
        return Err(format!("download failed with HTTP {}", resp.status()));
    }
    resp.bytes()
        .await
        .map(|b| b.to_vec())
        .map_err(|e| format!("failed to read download body: {e}"))
}

pub async fn handle_self_update(cmd: &ExecutorCommand) -> ExecutorResult {
    let Some(expected_sha256) = cmd.args.get("sha256").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "executor.self_update requires sha256",
        );
    };
    let url = cmd.args.get("url").and_then(Value::as_str);
    let from_file = cmd.args.get("from_file").and_then(Value::as_str).map(PathBuf::from);
    let target_exe = match cmd.args.get("target_exe").and_then(Value::as_str) {
        Some(p) => PathBuf::from(p),
        None => match std::env::current_exe() {
            Ok(p) => p,
            Err(e) => return ExecutorResult::err(&cmd.id, "io_error", e.to_string()),
        },
    };
    let bytes = match fetch_candidate_bytes(url, from_file.as_deref()).await {
        Ok(b) => b,
        Err(msg) => return ExecutorResult::err(&cmd.id, "download_failed", msg),
    };
    match apply_binary_update(&target_exe, &bytes, expected_sha256) {
        Ok((sha, backup)) => ExecutorResult::ok(
            &cmd.id,
            json!({
                "updated": true,
                "target_exe": target_exe.to_string_lossy(),
                "backup_exe": backup.to_string_lossy(),
                "sha256": sha,
            }),
        ),
        Err(msg) => ExecutorResult::err(&cmd.id, "update_failed", msg),
    }
}
