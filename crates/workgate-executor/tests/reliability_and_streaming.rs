use serde_json::{json, Value};
use tempfile::tempdir;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;
use workgate_executor::dispatch::Dispatcher;
use workgate_executor::ops::{parse_tailscale_status_json, ResultOutbox};
use workgate_executor::protocol::{ExecutorCommand, ExecutorResult};

fn cmd(op: &str, args: Value) -> ExecutorCommand {
    ExecutorCommand {
        id: "cmd_rel".to_string(),
        op: op.to_string(),
        session_id: None,
        args: args.as_object().cloned().unwrap_or_default(),
    }
}

#[test]
fn result_outbox_persists_across_instances_and_acks_cleanly() {
    let dir = tempdir().expect("tempdir");
    let outbox1 = ResultOutbox::new(dir.path().to_path_buf());
    let res = ExecutorResult::ok("cmd_persist_1", json!({"value": 42}));
    outbox1.enqueue(&res).expect("enqueue");

    // Simulate process restart by opening a fresh ResultOutbox on the same dir
    let outbox2 = ResultOutbox::new(dir.path().to_path_buf());
    let pending = outbox2.pending();
    assert_eq!(pending.len(), 1);
    assert_eq!(pending[0].id, "cmd_persist_1");

    outbox2.ack("cmd_persist_1");
    assert!(outbox2.pending().is_empty());
}

#[test]
fn tailscale_overlay_parser_extracts_cgnat_ipv4_and_tailnet() {
    let raw = br#"{
        "BackendState": "Running",
        "CurrentTailnet": { "Name": "example.ts.net" },
        "Self": { "TailscaleIPs": ["fd7a:115c:a1e0::1", "100.101.202.33"] }
    }"#;
    let overlay = parse_tailscale_status_json(raw).expect("overlay");
    assert_eq!(overlay.provider, "tailscale");
    assert_eq!(overlay.tailnet_id, "example.ts.net");
    assert_eq!(overlay.ipv4, "100.101.202.33");

    let stopped = br#"{"BackendState": "Stopped"}"#;
    assert!(parse_tailscale_status_json(stopped).is_none());
}

#[tokio::test]
async fn transfer_http_download_verifies_sha256_and_writes_atomically() {
    let dir = tempdir().expect("tempdir");
    let dispatcher = Dispatcher::new(dir.path().to_path_buf());

    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let port = listener.local_addr().unwrap().port();
    let payload = b"streamed-file-payload-123";

    let server = tokio::spawn(async move {
        for _ in 0..2 {
            if let Ok((mut sock, _)) = listener.accept().await {
                let mut buf = [0u8; 1024];
                let _ = sock.read(&mut buf).await;
                let resp = format!(
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                    payload.len()
                );
                let _ = sock.write_all(resp.as_bytes()).await;
                let _ = sock.write_all(payload).await;
            }
        }
    });

    // 1. Valid download
    let ok = dispatcher
        .execute(&cmd(
            "transfer.http_download",
            json!({
                "url": format!("http://127.0.0.1:{port}/blob"),
                "path": "downloaded.bin",
            }),
        ))
        .await;
    assert!(ok.ok, "http_download failed: {:?}", ok.error);
    assert_eq!(std::fs::read(dir.path().join("downloaded.bin")).unwrap(), payload);

    // 2. Wrong SHA-256 fails closed without overwriting target
    let bad = dispatcher
        .execute(&cmd(
            "transfer.http_download",
            json!({
                "url": format!("http://127.0.0.1:{port}/blob"),
                "path": "bad.bin",
                "expected_sha256": "0".repeat(64),
            }),
        ))
        .await;
    assert!(!bad.ok);
    assert_eq!(bad.error.unwrap().code, "checksum_mismatch");
    assert!(!dir.path().join("bad.bin").exists());

    let _ = server.await;
}
