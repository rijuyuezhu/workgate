//! L1 HTTP/URL streaming file transfers (`transfer.http_*` and `transfer.url_*`).

use std::path::Path;
use std::time::Duration;

use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use crate::path::resolve_path;
use crate::protocol::{ExecutorCommand, ExecutorResult};

const TRANSFER_TOKEN_HEADER: &str = "x-workgate-transfer-token";

fn sha256_hex(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    let mut out = String::with_capacity(64);
    for b in digest {
        use std::fmt::Write;
        let _ = write!(out, "{b:02x}");
    }
    out
}

pub async fn handle_transfer_http_op(
    cmd: &ExecutorCommand,
    workdir: &Path,
) -> ExecutorResult {
    match cmd.op.as_str() {
        "transfer.http_download" | "transfer.url_download" => {
            op_http_download(cmd, workdir).await
        }
        "transfer.http_upload" | "transfer.url_upload" => {
            op_http_upload(cmd, workdir).await
        }
        other => ExecutorResult::err(
            &cmd.id,
            "unsupported_operation",
            format!("unsupported transfer.* op: {other}"),
        ),
    }
}

async fn op_http_download(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let Some(url) = cmd.args.get("url").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "download requires 'url'");
    };
    let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "download requires 'path'");
    };
    let token = cmd.args.get("token").and_then(Value::as_str);
    let expected_sha = cmd.args.get("expected_sha256").and_then(Value::as_str);
    let timeout_s = cmd.args.get("timeout_s").and_then(Value::as_u64).unwrap_or(120);

    let client = match reqwest::Client::builder()
        .timeout(Duration::from_secs(timeout_s.max(5)))
        .build()
    {
        Ok(c) => c,
        Err(e) => return ExecutorResult::err(&cmd.id, "transport_error", e.to_string()),
    };
    let mut req = client.get(url);
    if let Some(tok) = token {
        req = req.header(TRANSFER_TOKEN_HEADER, tok);
    }
    let resp = match req.send().await {
        Ok(r) => r,
        Err(e) => return ExecutorResult::err(&cmd.id, "transport_error", format!("download failed: {e}")),
    };
    if !resp.status().is_success() {
        return ExecutorResult::err(
            &cmd.id,
            "http_error",
            format!("download returned HTTP {}", resp.status()),
        );
    }
    let bytes = match resp.bytes().await {
        Ok(b) => b,
        Err(e) => return ExecutorResult::err(&cmd.id, "transport_error", e.to_string()),
    };
    let actual_sha = sha256_hex(&bytes);
    if let Some(exp) = expected_sha {
        if !actual_sha.eq_ignore_ascii_case(exp) {
            return ExecutorResult::err(
                &cmd.id,
                "checksum_mismatch",
                format!("SHA-256 mismatch: expected {exp}, got {actual_sha}"),
            );
        }
    }
    let dst = resolve_path(workdir, raw_path);
    if let Some(parent) = dst.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let tmp = dst.with_extension("wgdl.tmp");
    if let Err(e) = std::fs::write(&tmp, &bytes).and_then(|_| std::fs::rename(&tmp, &dst)) {
        let _ = std::fs::remove_file(&tmp);
        return ExecutorResult::err(&cmd.id, "io_error", format!("failed to write download: {e}"));
    }
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "path": dst.to_string_lossy(),
            "bytes": bytes.len(),
            "sha256": actual_sha,
        }),
    )
}

async fn op_http_upload(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let Some(url) = cmd.args.get("url").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "upload requires 'url'");
    };
    let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "upload requires 'path'");
    };
    let token = cmd.args.get("token").and_then(Value::as_str);
    let method = cmd.args.get("method").and_then(Value::as_str).unwrap_or("PUT");
    let timeout_s = cmd.args.get("timeout_s").and_then(Value::as_u64).unwrap_or(120);

    let src = resolve_path(workdir, raw_path);
    let bytes = match std::fs::read(&src) {
        Ok(b) => b,
        Err(e) => return ExecutorResult::err(&cmd.id, "io_error", format!("failed to read {}: {e}", src.display())),
    };
    let sha = sha256_hex(&bytes);
    let len = bytes.len();

    let client = match reqwest::Client::builder()
        .timeout(Duration::from_secs(timeout_s.max(5)))
        .build()
    {
        Ok(c) => c,
        Err(e) => return ExecutorResult::err(&cmd.id, "transport_error", e.to_string()),
    };
    let mut req = if method.eq_ignore_ascii_case("POST") {
        client.post(url)
    } else {
        client.put(url)
    };
    if let Some(tok) = token {
        req = req.header(TRANSFER_TOKEN_HEADER, tok);
    }
    let resp = match req.body(bytes).send().await {
        Ok(r) => r,
        Err(e) => return ExecutorResult::err(&cmd.id, "transport_error", format!("upload failed: {e}")),
    };
    let status = resp.status().as_u16();
    if !resp.status().is_success() {
        return ExecutorResult::err(&cmd.id, "http_error", format!("upload returned HTTP {status}"));
    }
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "path": src.to_string_lossy(),
            "bytes": len,
            "sha256": sha,
            "status": status,
        }),
    )
}
