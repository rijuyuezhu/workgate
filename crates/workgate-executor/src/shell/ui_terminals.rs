//! L1 WebUI terminal management RPC handlers (`ui.terminals.*`, `terminal.attach`).

use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

use futures_util::{SinkExt, StreamExt};
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::CertificateDer;
use serde_json::{json, Value};
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::Message;
use tokio_tungstenite::Connector;

use crate::profile::ExecutorProfile;
use crate::protocol::{ExecutorCommand, ExecutorResult};
use crate::shell::pty::ShellManager;
use crate::shell::pty_handlers::{
    handle_shell_kill, handle_shell_list, handle_shell_read_output, handle_shell_start,
};

static UI_TERM_SEQ: AtomicU64 = AtomicU64::new(1);

fn default_interactive_shell() -> String {
    if cfg!(windows) {
        "cmd.exe".to_string()
    } else {
        std::env::var("WORKGATE_SHELL_EXECUTABLE")
            .or_else(|_| std::env::var("SHELL"))
            .unwrap_or_else(|_| "/bin/bash".to_string())
    }
}

fn build_ws_connector() -> Option<Connector> {
    let mut roots = rustls::RootCertStore::empty();
    roots.extend(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
    if let Some(cert_path) = std::env::var_os("SSL_CERT_FILE")
        .or_else(|| std::env::var_os("REQUESTS_CA_BUNDLE"))
    {
        if let Ok(pem) = std::fs::read(&cert_path) {
            for cert in CertificateDer::pem_slice_iter(&pem).flatten() {
                let _ = roots.add(cert);
            }
        }
    }
    let cfg = rustls::ClientConfig::builder()
        .with_root_certificates(roots)
        .with_no_client_auth();
    Some(Connector::Rustls(Arc::new(cfg)))
}

async fn handle_terminal_attach(
    cmd: &ExecutorCommand,
    shells: &ShellManager,
    profile: &ExecutorProfile,
) -> ExecutorResult {
    let Some(stream_id) = cmd.args.get("stream_id").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "terminal.attach requires stream_id");
    };
    let Some(shell_id) = cmd.args.get("shell_id").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "terminal.attach requires shell_id");
    };
    let cols = cmd.args.get("cols").and_then(Value::as_u64).unwrap_or(80) as u16;
    let rows = cmd.args.get("rows").and_then(Value::as_u64).unwrap_or(24) as u16;
    let _ = shells.resize_by_id(shell_id, rows, cols);

    let ws_base = profile
        .control_url
        .trim_end_matches('/')
        .replacen("https://", "wss://", 1)
        .replacen("http://", "ws://", 1);
    let ws_url = format!("{ws_base}/executor/v1/streams/{stream_id}");
    let mut req = match ws_url.into_client_request() {
        Ok(r) => r,
        Err(e) => return ExecutorResult::err(&cmd.id, "terminal_error", format!("invalid ws url: {e}")),
    };
    if let Ok(val) = format!("Bearer {}", profile.credential).parse() {
        req.headers_mut().insert("Authorization", val);
    }
    let connector = if ws_base.starts_with("wss://") {
        build_ws_connector()
    } else {
        None
    };
    let (mut ws, _) = match tokio_tungstenite::connect_async_tls_with_config(
        req,
        None,
        false,
        connector,
    )
    .await
    {
        Ok(pair) => pair,
        Err(e) => return ExecutorResult::err(&cmd.id, "terminal_error", format!("ws connect failed: {e}")),
    };
    // Wait for stream-accepted handshake from Control
    match tokio::time::timeout(Duration::from_secs(5), ws.next()).await {
        Ok(Some(Ok(Message::Text(_)))) => {}
        _ => return ExecutorResult::err(&cmd.id, "terminal_error", "stream-accepted handshake failed"),
    }
    let ready = json!({
        "type": "ready",
        "executor_id": profile.executor_id,
        "shell_id": shell_id,
        "mode": "pty",
        "cols": cols,
        "rows": rows,
    });
    if let Err(e) = ws.send(Message::Text(ready.to_string().into())).await {
        return ExecutorResult::err(&cmd.id, "terminal_error", format!("ws ready send failed: {e}"));
    }

    let shells_bg = shells.clone();
    let sid_bg = shell_id.to_string();
    tokio::spawn(async move {
        let (mut sink, mut stream) = ws.split();
        let mut cursor = shells_bg.read_raw_since(&sid_bg, 0, 65536).map(|(_, next, _)| next).unwrap_or(0);
        let mut poll = tokio::time::interval(Duration::from_millis(20));
        loop {
            tokio::select! {
                _ = poll.tick() => {
                    match shells_bg.read_raw_since(&sid_bg, cursor, 65536) {
                        Ok((bytes, next_cursor, alive)) => {
                            cursor = next_cursor;
                            if !bytes.is_empty() && sink.send(Message::Binary(bytes.into())).await.is_err() {
                                break;
                            }
                            if !alive {
                                let _ = sink.close().await;
                                break;
                            }
                        }
                        Err(_) => break,
                    }
                }
                msg = stream.next() => {
                    match msg {
                        Some(Ok(Message::Binary(data))) => {
                            let _ = shells_bg.write_raw_by_id(&sid_bg, &data);
                        }
                        Some(Ok(Message::Text(txt))) => {
                            if let Ok(val) = serde_json::from_str::<Value>(&txt) {
                                if val.get("type").and_then(Value::as_str) == Some("resize") {
                                    let c = val.get("cols").and_then(Value::as_u64).unwrap_or(80) as u16;
                                    let r = val.get("rows").and_then(Value::as_u64).unwrap_or(24) as u16;
                                    let _ = shells_bg.resize_by_id(&sid_bg, r, c);
                                } else if let Some(input) = val.get("data").and_then(Value::as_str) {
                                    let _ = shells_bg.write_raw_by_id(&sid_bg, input.as_bytes());
                                }
                            }
                        }
                        Some(Ok(Message::Ping(p))) => {
                            let _ = sink.send(Message::Pong(p)).await;
                        }
                        Some(Ok(Message::Close(_))) | None => break,
                        _ => {}
                    }
                }
            }
        }
    });

    ExecutorResult::ok(
        &cmd.id,
        json!({
            "stream_id": stream_id,
            "shell_id": shell_id,
            "connected": true,
            "backend": "pty",
            "mode": "pty",
            "cols": cols,
            "rows": rows,
        }),
    )
}

pub async fn handle_ui_terminals_op(
    cmd: &ExecutorCommand,
    shells: &ShellManager,
    workdir: &Path,
) -> ExecutorResult {
    if cmd.op == "terminal.attach" {
        let Some(profile) = crate::profile::active_profile() else {
            return ExecutorResult::err(&cmd.id, "terminal_error", "executor profile not active");
        };
        return handle_terminal_attach(cmd, shells, &profile).await;
    }
    let session_scoped = cmd.session_id.is_some()
        || cmd.args.get("session_id").and_then(Value::as_str).is_some();
    match cmd.op.as_str() {
        "ui.terminals.list" => {
            if session_scoped {
                let mut patched = cmd.clone();
                if patched.session_id.is_none() {
                    patched.session_id = patched
                        .args
                        .get("session_id")
                        .and_then(Value::as_str)
                        .map(str::to_string);
                }
                handle_shell_list(&patched, shells).await
            } else {
                ExecutorResult::ok(&cmd.id, json!({ "shells": shells.inventory() }))
            }
        }
        "ui.terminals.start" => {
            let mut patched = cmd.clone();
            if patched.session_id.is_none() {
                patched.session_id = Some(
                    patched
                        .args
                        .get("session_id")
                        .and_then(Value::as_str)
                        .unwrap_or("ui")
                        .to_string(),
                );
            }
            {
                let obj = &mut patched.args;
                if obj.get("shell_id").and_then(Value::as_str).is_none() {
                    let existing: std::collections::HashSet<String> = shells
                        .inventory()
                        .into_iter()
                        .map(|row| row.shell_id)
                        .collect();
                    let id = match obj
                        .get("name")
                        .and_then(Value::as_str)
                        .map(str::trim)
                        .filter(|s| !s.is_empty())
                    {
                        Some(name) if !existing.contains(name) => name.to_string(),
                        Some(name) => {
                            let seq = UI_TERM_SEQ.fetch_add(1, Ordering::Relaxed);
                            format!("{name}-{seq}")
                        }
                        None => {
                            let seq = UI_TERM_SEQ.fetch_add(1, Ordering::Relaxed);
                            format!("ui-term-{seq}")
                        }
                    };
                    obj.insert("shell_id".to_string(), json!(id));
                }
                if obj.get("command").and_then(Value::as_str).is_none() {
                    obj.insert("command".to_string(), json!(default_interactive_shell()));
                }
            }
            handle_shell_start(&patched, shells, workdir).await
        }
        "ui.terminals.read" | "ui.terminals.kill" => {
            let mut patched = cmd.clone();
            if patched.session_id.is_none() {
                patched.session_id = Some(
                    patched
                        .args
                        .get("session_id")
                        .and_then(Value::as_str)
                        .unwrap_or("ui")
                        .to_string(),
                );
            }
            if cmd.op == "ui.terminals.read" {
                handle_shell_read_output(&patched, shells).await
            } else {
                handle_shell_kill(&patched, shells).await
            }
        }
        other => ExecutorResult::err(
            &cmd.id,
            "unsupported_operation",
            format!("unsupported ui.terminals op: {other}"),
        ),
    }
}
