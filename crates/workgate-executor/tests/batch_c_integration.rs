use serde_json::{json, Value};
use tempfile::tempdir;
use workgate_executor::dispatch::Dispatcher;
use workgate_executor::protocol::ExecutorCommand;

fn cmd(op: &str, args: Value) -> ExecutorCommand {
    ExecutorCommand {
        id: "cmd_c".to_string(),
        op: op.to_string(),
        session_id: None,
        args: args.as_object().cloned().unwrap_or_default(),
    }
}

#[tokio::test]
async fn peer_probe_and_direct_tcp_transfer_roundtrip() {
    let src_dir = tempdir().expect("src_dir");
    let dst_dir = tempdir().expect("dst_dir");
    let sender = Dispatcher::new(src_dir.path().to_path_buf());
    let receiver = Dispatcher::new(dst_dir.path().to_path_buf());

    // 1. Peer probe handshake
    let prep = receiver
        .execute(&cmd("peer.probe_prepare", json!({"bind_host": "127.0.0.1"})))
        .await;
    assert!(prep.ok, "probe_prepare failed: {:?}", prep.error);
    let pval = prep.result.unwrap();
    let port = pval["port"].as_u64().unwrap();
    let token = pval["token"].as_str().unwrap().to_string();

    let conn = sender
        .execute(&cmd(
            "peer.probe_connect",
            json!({"host": "127.0.0.1", "port": port, "token": token}),
        ))
        .await;
    assert!(conn.ok, "probe_connect failed: {:?}", conn.error);
    assert_eq!(conn.result.unwrap()["connected"], true);

    // 2. Authenticated P2P file transfer
    let payload = b"direct-peer-transfer-payload-xyz";
    std::fs::write(src_dir.path().join("send.bin"), payload).unwrap();

    let tprep = receiver
        .execute(&cmd(
            "transfer.peer_prepare",
            json!({"path": "recv.bin", "bind_host": "127.0.0.1"}),
        ))
        .await;
    assert!(tprep.ok, "peer_prepare failed: {:?}", tprep.error);
    let tv = tprep.result.unwrap();
    let tid = tv["transfer_id"].as_str().unwrap().to_string();
    let tport = tv["port"].as_u64().unwrap();
    let ttok = tv["token"].as_str().unwrap().to_string();

    let tsend = sender
        .execute(&cmd(
            "transfer.peer_send",
            json!({
                "host": "127.0.0.1",
                "port": tport,
                "token": ttok,
                "path": "send.bin",
            }),
        ))
        .await;
    assert!(tsend.ok, "peer_send failed: {:?}", tsend.error);
    let sent_sha = tsend.result.unwrap()["sha256"].as_str().unwrap().to_string();

    // Poll receiver status until completed
    let mut final_status = String::new();
    let mut recv_sha = String::new();
    for _ in 0..40 {
        let st = receiver
            .execute(&cmd("transfer.peer_status", json!({"transfer_id": tid})))
            .await;
        assert!(st.ok);
        let sv = st.result.unwrap();
        final_status = sv["status"].as_str().unwrap_or("").to_string();
        if final_status == "completed" {
            recv_sha = sv["sha256"].as_str().unwrap_or("").to_string();
            break;
        }
        tokio::time::sleep(std::time::Duration::from_millis(25)).await;
    }
    assert_eq!(final_status, "completed");
    assert_eq!(recv_sha, sent_sha);
    assert_eq!(std::fs::read(dst_dir.path().join("recv.bin")).unwrap(), payload);
}

#[tokio::test]
async fn gui_stream_attach_returns_stream_descriptor() {
    let dir = tempdir().expect("dir");
    let dispatcher = Dispatcher::new(dir.path().to_path_buf());
    let res = dispatcher
        .execute(&cmd(
            "gui.stream.attach",
            json!({"window_id": "desktop", "include_frame": false}),
        ))
        .await;
    assert!(res.ok, "gui.stream.attach failed: {:?}", res.error);
    let val = res.result.unwrap();
    assert_eq!(val["attached"], true);
    assert_eq!(val["format"], "png");
    assert!(val["stream_id"].as_str().unwrap().starts_with("gstream_"));
}
