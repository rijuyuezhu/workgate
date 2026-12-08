//! L1 chunked SHA-256 file transfer RPC handlers.

use std::path::Path;

use serde_json::Value;

use crate::path::resolve_path;
use crate::protocol::{ExecutorCommand, ExecutorResult};
use crate::transfer::manager::TransferManager;

pub async fn handle_transfer_stat(cmd: &ExecutorCommand, transfers: &TransferManager, workdir: &Path) -> ExecutorResult {
    let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "transfer.stat requires string 'path'",
        );
    };
    let base = workdir.to_path_buf();
    let path = resolve_path(&base, raw_path);
    match transfers.stat(&path) {
        Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
        Err(msg) => ExecutorResult::err(&cmd.id, "transfer_error", msg),
    }
}


pub async fn handle_transfer_read_chunk(cmd: &ExecutorCommand, transfers: &TransferManager, workdir: &Path) -> ExecutorResult {
    let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "transfer.read_chunk requires string 'path'",
        );
    };
    let offset = cmd.args.get("offset").and_then(Value::as_u64).unwrap_or(0);
    let length = cmd
        .args
        .get("chunk_size")
        .or_else(|| cmd.args.get("length"))
        .and_then(Value::as_u64)
        .map(|n| n as usize);
    let base = workdir.to_path_buf();
    let path = resolve_path(&base, raw_path);
    match transfers.read_chunk(&path, offset, length) {
        Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
        Err(msg) => ExecutorResult::err(&cmd.id, "transfer_error", msg),
    }
}


pub async fn handle_transfer_begin_write(cmd: &ExecutorCommand, transfers: &TransferManager, workdir: &Path) -> ExecutorResult {
    let transfer_id = cmd
        .args
        .get("transfer_id")
        .and_then(Value::as_str)
        .filter(|s| !s.trim().is_empty())
        .map(str::to_string)
        .unwrap_or_else(|| {
            use std::sync::atomic::{AtomicU64, Ordering};
            static TX_SEQ: AtomicU64 = AtomicU64::new(1);
            let seq = TX_SEQ.fetch_add(1, Ordering::Relaxed);
            let ts = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0);
            format!("tx_{ts:x}_{seq}")
        });
    let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "transfer.begin_write requires string 'path'",
        );
    };
    let overwrite = cmd
        .args
        .get("overwrite")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let base = workdir.to_path_buf();
    let dest = resolve_path(&base, raw_path);
    match transfers
        .begin_write(transfer_id, dest, overwrite)
    {
        Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
        Err(msg) => ExecutorResult::err(&cmd.id, "transfer_error", msg),
    }
}


pub async fn handle_transfer_write_chunk(cmd: &ExecutorCommand, transfers: &TransferManager) -> ExecutorResult {
    let Some(transfer_id) =
        cmd.args.get("transfer_id").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "transfer.write_chunk requires string 'transfer_id'",
        );
    };
    let offset = cmd.args.get("offset").and_then(Value::as_u64).unwrap_or(0);
    let Some(data_b64) = cmd.args.get("data_b64").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "transfer.write_chunk requires string 'data_b64'",
        );
    };
    match transfers.write_chunk(transfer_id, offset, data_b64) {
        Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
        Err(msg) => ExecutorResult::err(&cmd.id, "transfer_error", msg),
    }
}


pub async fn handle_transfer_finish_write(cmd: &ExecutorCommand, transfers: &TransferManager) -> ExecutorResult {
    let Some(transfer_id) =
        cmd.args.get("transfer_id").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "transfer.finish_write requires string 'transfer_id'",
        );
    };
    let expected_sha256 =
        cmd.args.get("expected_sha256").and_then(Value::as_str);
    match transfers.finish_write(transfer_id, expected_sha256) {
        Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
        Err(msg) => ExecutorResult::err(&cmd.id, "transfer_error", msg),
    }
}


pub async fn handle_transfer_abort_write(cmd: &ExecutorCommand, transfers: &TransferManager) -> ExecutorResult {
    let Some(transfer_id) =
        cmd.args.get("transfer_id").and_then(Value::as_str)
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "transfer.abort_write requires string 'transfer_id'",
        );
    };
    match transfers.abort_write(transfer_id) {
        Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
        Err(msg) => ExecutorResult::err(&cmd.id, "transfer_error", msg),
    }
}

