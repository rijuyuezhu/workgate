//! L1 authenticated peer-to-peer probe and direct TCP file transfer (`peer.probe_*`, `transfer.peer_*`).

use std::collections::HashMap;
use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::Mutex;
use tokio::task::JoinHandle;
use tokio::time::timeout;

use crate::path::resolve_path;
use crate::protocol::{ExecutorCommand, ExecutorResult};

static PEER_SEQ: AtomicU64 = AtomicU64::new(1);

fn sha256_hex(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    let mut out = String::with_capacity(64);
    for b in digest {
        use std::fmt::Write;
        let _ = write!(out, "{b:02x}");
    }
    out
}

fn mint_token(prefix: &str) -> String {
    let seq = PEER_SEQ.fetch_add(1, Ordering::Relaxed);
    let h = sha256_hex(format!("{prefix}:{}:{seq}", std::process::id()).as_bytes());
    format!("{prefix}_{}", &h[..24])
}

#[derive(Debug, Clone)]
pub struct PeerTransferStatus {
    pub status: String,
    pub bytes: usize,
    pub sha256: Option<String>,
    pub error: Option<String>,
}

#[derive(Clone, Default)]
pub struct PeerTransferManager {
    probes: Arc<Mutex<HashMap<String, JoinHandle<()>>>>,
    tasks: Arc<Mutex<HashMap<String, JoinHandle<()>>>>,
    statuses: Arc<Mutex<HashMap<String, PeerTransferStatus>>>,
}

impl PeerTransferManager {
    pub fn new() -> Self {
        Self::default()
    }
}

pub async fn handle_peer_probe_op(
    cmd: &ExecutorCommand,
    mgr: &PeerTransferManager,
) -> ExecutorResult {
    match cmd.op.as_str() {
        "peer.probe_prepare" => op_probe_prepare(cmd, mgr).await,
        "peer.probe_connect" => op_probe_connect(cmd).await,
        "peer.probe_cancel" => op_probe_cancel(cmd, mgr).await,
        other => ExecutorResult::err(
            &cmd.id,
            "unsupported_operation",
            format!("unsupported peer.* op: {other}"),
        ),
    }
}

pub async fn handle_transfer_peer_op(
    cmd: &ExecutorCommand,
    mgr: &PeerTransferManager,
    workdir: &Path,
) -> ExecutorResult {
    match cmd.op.as_str() {
        "transfer.peer_prepare" => op_peer_prepare(cmd, mgr, workdir).await,
        "transfer.peer_send" => op_peer_send(cmd, workdir).await,
        "transfer.peer_status" => op_peer_status(cmd, mgr).await,
        "transfer.peer_cancel" => op_peer_cancel(cmd, mgr).await,
        other => ExecutorResult::err(
            &cmd.id,
            "unsupported_operation",
            format!("unsupported transfer.peer_* op: {other}"),
        ),
    }
}

async fn op_probe_prepare(
    cmd: &ExecutorCommand,
    mgr: &PeerTransferManager,
) -> ExecutorResult {
    let bind_host = cmd
        .args
        .get("bind_host")
        .and_then(Value::as_str)
        .unwrap_or("127.0.0.1");
    let listener = match TcpListener::bind((bind_host, 0)).await {
        Ok(l) => l,
        Err(e) => return ExecutorResult::err(&cmd.id, "io_error", format!("bind failed: {e}")),
    };
    let port = listener.local_addr().map(|a| a.port()).unwrap_or(0);
    let probe_id = mint_token("probe");
    let token = mint_token("tok");
    let expected = token.clone();
    let handle = tokio::spawn(async move {
        if let Ok(Ok((stream, _))) = timeout(Duration::from_secs(30), listener.accept()).await {
            let mut reader = BufReader::new(stream);
            let mut line = String::new();
            if reader.read_line(&mut line).await.is_ok() && line.trim() == expected {
                let mut stream = reader.into_inner();
                let _ = stream.write_all(b"OK\n").await;
            }
        }
    });
    mgr.probes.lock().await.insert(probe_id.clone(), handle);
    ExecutorResult::ok(
        &cmd.id,
        json!({ "probe_id": probe_id, "host": bind_host, "port": port, "token": token }),
    )
}

async fn op_probe_connect(cmd: &ExecutorCommand) -> ExecutorResult {
    let Some(host) = cmd.args.get("host").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "peer.probe_connect requires 'host'");
    };
    let Some(port) = cmd.args.get("port").and_then(Value::as_u64) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "peer.probe_connect requires 'port'");
    };
    let Some(token) = cmd.args.get("token").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "peer.probe_connect requires 'token'");
    };
    let started = Instant::now();
    let Ok(Ok(mut stream)) = timeout(Duration::from_secs(10), TcpStream::connect((host, port as u16))).await else {
        return ExecutorResult::err(&cmd.id, "connect_failed", "peer probe connect failed");
    };
    if stream.write_all(format!("{token}\n").as_bytes()).await.is_err() {
        return ExecutorResult::err(&cmd.id, "io_error", "failed to send probe token");
    }
    let mut reader = BufReader::new(stream);
    let mut reply = String::new();
    match timeout(Duration::from_secs(5), reader.read_line(&mut reply)).await {
        Ok(Ok(_)) if reply.trim() == "OK" => ExecutorResult::ok(
            &cmd.id,
            json!({
                "connected": true,
                "latency_ms": started.elapsed().as_millis() as u64,
            }),
        ),
        _ => ExecutorResult::err(&cmd.id, "auth_failed", "peer probe handshake rejected"),
    }
}

async fn op_probe_cancel(
    cmd: &ExecutorCommand,
    mgr: &PeerTransferManager,
) -> ExecutorResult {
    let Some(probe_id) = cmd.args.get("probe_id").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "peer.probe_cancel requires 'probe_id'");
    };
    let cancelled = if let Some(h) = mgr.probes.lock().await.remove(probe_id) {
        h.abort();
        true
    } else {
        false
    };
    ExecutorResult::ok(&cmd.id, json!({ "probe_id": probe_id, "cancelled": cancelled }))
}

async fn op_peer_prepare(
    cmd: &ExecutorCommand,
    mgr: &PeerTransferManager,
    workdir: &Path,
) -> ExecutorResult {
    let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "transfer.peer_prepare requires 'path'");
    };
    let bind_host = cmd
        .args
        .get("bind_host")
        .and_then(Value::as_str)
        .unwrap_or("127.0.0.1");
    let listener = match TcpListener::bind((bind_host, 0)).await {
        Ok(l) => l,
        Err(e) => return ExecutorResult::err(&cmd.id, "io_error", format!("bind failed: {e}")),
    };
    let port = listener.local_addr().map(|a| a.port()).unwrap_or(0);
    let transfer_id = mint_token("ptx");
    let token = mint_token("ptok");
    let dst = resolve_path(workdir, raw_path);

    mgr.statuses.lock().await.insert(
        transfer_id.clone(),
        PeerTransferStatus {
            status: "waiting".to_string(),
            bytes: 0,
            sha256: None,
            error: None,
        },
    );

    let tid = transfer_id.clone();
    let expected = token.clone();
    let statuses = mgr.statuses.clone();
    let handle = tokio::spawn(async move {
        let res: Result<(usize, String), String> = async {
            let (stream, _) = timeout(Duration::from_secs(60), listener.accept())
                .await
                .map_err(|_| "peer accept timed out".to_string())?
                .map_err(|e| format!("accept failed: {e}"))?;
            let mut reader = BufReader::new(stream);
            let mut line = String::new();
            reader.read_line(&mut line).await.map_err(|e| e.to_string())?;
            if line.trim() != expected {
                return Err("peer transfer token mismatch".into());
            }
            let mut data = Vec::new();
            reader.read_to_end(&mut data).await.map_err(|e| e.to_string())?;
            let sha = sha256_hex(&data);
            if let Some(parent) = dst.parent() {
                let _ = std::fs::create_dir_all(parent);
            }
            std::fs::write(&dst, &data).map_err(|e| e.to_string())?;
            Ok((data.len(), sha))
        }
        .await;
        let mut guard = statuses.lock().await;
        match res {
            Ok((bytes, sha)) => {
                guard.insert(
                    tid,
                    PeerTransferStatus {
                        status: "completed".to_string(),
                        bytes,
                        sha256: Some(sha),
                        error: None,
                    },
                );
            }
            Err(err) => {
                guard.insert(
                    tid,
                    PeerTransferStatus {
                        status: "failed".to_string(),
                        bytes: 0,
                        sha256: None,
                        error: Some(err),
                    },
                );
            }
        }
    });
    mgr.tasks.lock().await.insert(transfer_id.clone(), handle);
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "transfer_id": transfer_id,
            "host": bind_host,
            "port": port,
            "token": token,
        }),
    )
}

async fn op_peer_send(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let Some(host) = cmd.args.get("host").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "transfer.peer_send requires 'host'");
    };
    let Some(port) = cmd.args.get("port").and_then(Value::as_u64) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "transfer.peer_send requires 'port'");
    };
    let Some(token) = cmd.args.get("token").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "transfer.peer_send requires 'token'");
    };
    let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "transfer.peer_send requires 'path'");
    };
    let src = resolve_path(workdir, raw_path);
    let data = match std::fs::read(&src) {
        Ok(b) => b,
        Err(e) => return ExecutorResult::err(&cmd.id, "io_error", format!("read failed: {e}")),
    };
    let sha = sha256_hex(&data);
    let Ok(Ok(mut stream)) = timeout(Duration::from_secs(15), TcpStream::connect((host, port as u16))).await else {
        return ExecutorResult::err(&cmd.id, "connect_failed", "peer send connect failed");
    };
    if stream.write_all(format!("{token}\n").as_bytes()).await.is_err()
        || stream.write_all(&data).await.is_err()
        || stream.shutdown().await.is_err()
    {
        return ExecutorResult::err(&cmd.id, "io_error", "peer send write failed");
    }
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "bytes": data.len(),
            "sha256": sha,
        }),
    )
}

async fn op_peer_status(
    cmd: &ExecutorCommand,
    mgr: &PeerTransferManager,
) -> ExecutorResult {
    let Some(tid) = cmd.args.get("transfer_id").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "transfer.peer_status requires 'transfer_id'");
    };
    let guard = mgr.statuses.lock().await;
    let Some(st) = guard.get(tid) else {
        return ExecutorResult::err(&cmd.id, "not_found", format!("unknown peer transfer '{tid}'"));
    };
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "transfer_id": tid,
            "status": st.status,
            "bytes": st.bytes,
            "sha256": st.sha256,
            "error": st.error,
        }),
    )
}

async fn op_peer_cancel(
    cmd: &ExecutorCommand,
    mgr: &PeerTransferManager,
) -> ExecutorResult {
    let Some(tid) = cmd.args.get("transfer_id").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "transfer.peer_cancel requires 'transfer_id'");
    };
    let cancelled = if let Some(h) = mgr.tasks.lock().await.remove(tid) {
        h.abort();
        true
    } else {
        false
    };
    ExecutorResult::ok(&cmd.id, json!({ "transfer_id": tid, "cancelled": cancelled }))
}
