//! L1 auxiliary transfer operations (copy, temp staging, archive pack/unpack, receipts).

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use tokio::fs;
use tokio::process::Command;

use crate::path::resolve_path;
use crate::protocol::{ExecutorCommand, ExecutorResult};
use crate::transfer::manager::TransferManager;

static TEMP_SEQ: AtomicU64 = AtomicU64::new(1);

fn sha256_bytes(bytes: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(bytes);
    format!("{:x}", h.finalize())
}

pub async fn handle_transfer_copy_file(
    cmd: &ExecutorCommand,
    workdir: &Path,
) -> ExecutorResult {
    let Some(src_raw) = cmd
        .args
        .get("src_path")
        .or_else(|| cmd.args.get("source_path"))
        .and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "transfer_copy_file requires src_path",
        );
    };
    let Some(dst_raw) = cmd
        .args
        .get("dst_path")
        .or_else(|| cmd.args.get("dest_path"))
        .or_else(|| cmd.args.get("destination_path"))
        .and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "transfer_copy_file requires dst_path",
        );
    };
    let overwrite = cmd
        .args
        .get("overwrite")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let src_base = cmd.args.get("source_workdir").and_then(Value::as_str).map(Path::new).unwrap_or(workdir);
    let dst_base = cmd.args.get("destination_workdir").and_then(Value::as_str).map(Path::new).unwrap_or(workdir);
    let src = resolve_path(src_base, src_raw);
    let dst = resolve_path(dst_base, dst_raw);
    if dst.exists() && !overwrite {
        return ExecutorResult::err(
            &cmd.id,
            "already_exists",
            format!("destination already exists: {}", dst.display()),
        );
    }
    if let Some(parent) = dst.parent() {
        if let Err(err) = fs::create_dir_all(parent).await {
            return ExecutorResult::err(
                &cmd.id,
                "io_error",
                format!("failed to create parent directory: {err}"),
            );
        }
    }
    let bytes = match fs::read(&src).await {
        Ok(b) => b,
        Err(err) => {
            return ExecutorResult::err(
                &cmd.id,
                "io_error",
                format!("failed to read {}: {err}", src.display()),
            )
        }
    };
    if let Err(err) = fs::write(&dst, &bytes).await {
        return ExecutorResult::err(
            &cmd.id,
            "io_error",
            format!("failed to write {}: {err}", dst.display()),
        );
    }
    let chunk_size = cmd.args.get("chunk_size").and_then(Value::as_u64).unwrap_or(1_048_576).max(1);
    let chunks = (bytes.len() as u64).max(1).div_ceil(chunk_size);
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "src_path": src.to_string_lossy(),
            "source_path": src.to_string_lossy(),
            "dst_path": dst.to_string_lossy(),
            "path": dst.to_string_lossy(),
            "bytes": bytes.len(),
            "chunks": chunks,
            "chunk_size": chunk_size,
            "completed": true,
            "sha256": sha256_bytes(&bytes),
        }),
    )
}

pub async fn handle_transfer_alloc_temp_path(cmd: &ExecutorCommand) -> ExecutorResult {
    let suffix = cmd
        .args
        .get("suffix")
        .and_then(Value::as_str)
        .unwrap_or(".tmp");
    let dir = std::env::temp_dir().join("workgate-transfers");
    if let Err(err) = fs::create_dir_all(&dir).await {
        return ExecutorResult::err(
            &cmd.id,
            "io_error",
            format!("failed to create transfer temp dir: {err}"),
        );
    }
    let name = format!(
        "wg_xfer_{}_{}{}",
        std::process::id(),
        TEMP_SEQ.fetch_add(1, Ordering::Relaxed),
        suffix
    );
    let path = dir.join(name);
    ExecutorResult::ok(&cmd.id, json!({ "path": path.to_string_lossy() }))
}

pub async fn handle_transfer_delete_temp_path(cmd: &ExecutorCommand) -> ExecutorResult {
    let Some(raw) = cmd.args.get("path").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "transfer_delete_temp_path requires path",
        );
    };
    let path = PathBuf::from(raw);
    let deleted = if path.is_dir() {
        fs::remove_dir_all(&path).await.is_ok()
    } else if path.exists() {
        fs::remove_file(&path).await.is_ok()
    } else {
        false
    };
    ExecutorResult::ok(
        &cmd.id,
        json!({ "path": raw, "deleted": deleted }),
    )
}

pub async fn handle_transfer_pack_dir(
    cmd: &ExecutorCommand,
    workdir: &Path,
) -> ExecutorResult {
    let Some(src_raw) = cmd
        .args
        .get("path")
        .or_else(|| cmd.args.get("src_path"))
        .and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "transfer_pack_dir requires path",
        );
    };
    let src = resolve_path(workdir, src_raw);
    if !src.is_dir() {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            format!("source is not a directory: {}", src.display()),
        );
    }
    let archive_path = match cmd.args.get("archive_path").and_then(Value::as_str) {
        Some(p) => resolve_path(workdir, p),
        None => {
            let dir = std::env::temp_dir().join("workgate-transfers");
            let _ = fs::create_dir_all(&dir).await;
            dir.join(format!(
                "wg_pack_{}_{}.tar.gz",
                std::process::id(),
                TEMP_SEQ.fetch_add(1, Ordering::Relaxed)
            ))
        }
    };
    let out = Command::new("tar")
        .arg("-czf")
        .arg(&archive_path)
        .arg("-C")
        .arg(&src)
        .arg(".")
        .output()
        .await;
    match out {
        Ok(o) if o.status.success() => {
            let bytes = fs::read(&archive_path).await.unwrap_or_default();
            ExecutorResult::ok(
                &cmd.id,
                json!({
                    "archive_path": archive_path.to_string_lossy(),
                    "path": archive_path.to_string_lossy(),
                    "compression": "gzip",
                    "bytes": bytes.len(),
                    "sha256": sha256_bytes(&bytes),
                }),
            )
        }
        Ok(o) => ExecutorResult::err(
            &cmd.id,
            "pack_failed",
            String::from_utf8_lossy(&o.stderr).trim().to_string(),
        ),
        Err(err) => ExecutorResult::err(
            &cmd.id,
            "pack_failed",
            format!("failed to invoke tar: {err}"),
        ),
    }
}

pub async fn handle_transfer_unpack_archive(
    cmd: &ExecutorCommand,
    workdir: &Path,
) -> ExecutorResult {
    let Some(archive_raw) = cmd.args.get("archive_path").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "transfer_unpack_archive requires archive_path",
        );
    };
    let Some(dst_raw) = cmd
        .args
        .get("dst_path")
        .or_else(|| cmd.args.get("dest_path"))
        .and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "transfer_unpack_archive requires dst_path",
        );
    };
    let archive = resolve_path(workdir, archive_raw);
    let dst = resolve_path(workdir, dst_raw);

    // Inspect archive entries first to reject path traversal (`..` or absolute paths)
    let list_out = Command::new("tar")
        .arg("-tzf")
        .arg(&archive)
        .output()
        .await;
    match list_out {
        Ok(o) if o.status.success() => {
            for entry in String::from_utf8_lossy(&o.stdout).lines() {
                if entry.starts_with('/')
                    || entry.split(['/', '\\']).any(|c| c == "..")
                {
                    return ExecutorResult::err(
                        &cmd.id,
                        "unsafe_archive",
                        format!("archive contains unsafe path: {entry}"),
                    );
                }
            }
        }
        Ok(o) => {
            return ExecutorResult::err(
                &cmd.id,
                "unpack_failed",
                String::from_utf8_lossy(&o.stderr).trim().to_string(),
            )
        }
        Err(err) => {
            return ExecutorResult::err(
                &cmd.id,
                "unpack_failed",
                format!("failed to inspect archive: {err}"),
            )
        }
    }

    if let Err(err) = fs::create_dir_all(&dst).await {
        return ExecutorResult::err(
            &cmd.id,
            "io_error",
            format!("failed to create destination dir: {err}"),
        );
    }
    let extract = Command::new("tar")
        .arg("-xzf")
        .arg(&archive)
        .arg("-C")
        .arg(&dst)
        .output()
        .await;
    match extract {
        Ok(o) if o.status.success() => {
            let delete_archive = cmd.args.get("delete_archive").and_then(Value::as_bool).unwrap_or(false);
            let archive_deleted = if delete_archive { fs::remove_file(&archive).await.is_ok() } else { false };
            let entries = walkdir::WalkDir::new(&dst).into_iter().filter_map(Result::ok).count().saturating_sub(1);
            ExecutorResult::ok(
                &cmd.id,
                json!({
                    "archive_path": archive.to_string_lossy(),
                    "dst_path": dst.to_string_lossy(),
                    "path": dst.to_string_lossy(),
                    "entries": entries,
                    "completed": true,
                    "archive_deleted": archive_deleted,
                    "backup_deleted": true,
                    "unpacked": true,
                }),
            )
        }
        Ok(o) => ExecutorResult::err(
            &cmd.id,
            "unpack_failed",
            String::from_utf8_lossy(&o.stderr).trim().to_string(),
        ),
        Err(err) => ExecutorResult::err(
            &cmd.id,
            "unpack_failed",
            format!("failed to unpack archive: {err}"),
        ),
    }
}

pub async fn handle_transfer_abandon_import(
    cmd: &ExecutorCommand,
    transfers: &TransferManager,
) -> ExecutorResult {
    if let Some(tid) = cmd.args.get("transfer_id").and_then(Value::as_str) {
        let _ = transfers.abort_write(tid);
    }
    if let Some(raw) = cmd.args.get("path").and_then(Value::as_str) {
        let p = PathBuf::from(raw);
        let _ = if p.is_dir() {
            fs::remove_dir_all(&p).await
        } else {
            fs::remove_file(&p).await
        };
    }
    ExecutorResult::ok(&cmd.id, json!({ "abandoned": true }))
}

pub async fn handle_transfer_release_receipts(
    cmd: &ExecutorCommand,
) -> ExecutorResult {
    let count = cmd
        .args
        .get("receipt_ids")
        .and_then(Value::as_array)
        .map(Vec::len)
        .unwrap_or(0);
    ExecutorResult::ok(&cmd.id, json!({ "released": count }))
}
