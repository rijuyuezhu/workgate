use futures_util::StreamExt;
use serde_json::{json, Value};
use tempfile::tempdir;
use tokio::net::TcpListener;
use workgate_executor::dispatch::Dispatcher;
use workgate_executor::protocol::ExecutorCommand;
use workgate_executor::session::SessionStore;

fn cmd(op: &str, sid: Option<&str>, args: Value) -> ExecutorCommand {
    ExecutorCommand {
        id: "cmd_d".to_string(),
        op: op.to_string(),
        session_id: sid.map(ToOwned::to_owned),
        args: args.as_object().cloned().unwrap_or_default(),
    }
}

#[tokio::test]
async fn session_store_persists_and_recovers_across_restarts() {
    let dir = tempdir().expect("dir");
    let sub = dir.path().join("project_a");
    std::fs::create_dir_all(&sub).unwrap();
    let state_file = dir.path().join("sessions.json");

    // Instance 1: create and change workdir
    {
        let store1 = SessionStore::with_state_file(dir.path().to_path_buf(), state_file.clone());
        let created = store1
            .handle_session_create(&cmd("session.create", Some("sess_persist_1"), json!({})))
            .await;
        assert!(created.ok);
        let moved = store1
            .handle_session_change_workdir(&cmd(
                "session.change_workdir",
                Some("sess_persist_1"),
                json!({"workdir": "project_a"}),
            ))
            .await;
        assert!(moved.ok);
    }

    // Instance 2: simulate restart by opening a fresh SessionStore on the same state_file
    let store2 = SessionStore::with_state_file(dir.path().to_path_buf(), state_file.clone());
    let looked = store2
        .handle_session_lookup(&cmd("session.lookup", Some("sess_persist_1"), json!({})))
        .await;
    assert!(looked.ok);
    let val = looked.result.unwrap();
    assert_eq!(val["session_id"], "sess_persist_1");
    assert!(val["workdir"].as_str().unwrap().ends_with("project_a"));

    // Terminate removes it from disk
    let term = store2
        .handle_session_terminate(&cmd("session.terminate", Some("sess_persist_1"), json!({})), &workgate_executor::shell::ShellManager::new())
        .await;
    assert!(term.ok);

    let store3 = SessionStore::with_state_file(dir.path().to_path_buf(), state_file);
    let after = store3
        .handle_session_lookup(&cmd("session.lookup", Some("sess_persist_1"), json!({})))
        .await;
    assert!(after.result.unwrap().is_null());
}

#[tokio::test]
async fn gui_stream_attach_streams_continuous_frames_over_websocket() {
    let dir = tempdir().expect("dir");
    let dispatcher = Dispatcher::new(dir.path().to_path_buf());

    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let port = listener.local_addr().unwrap().port();

    let server_task = tokio::spawn(async move {
        let (stream, _) = listener.accept().await.expect("accept");
        let mut ws = tokio_tungstenite::accept_async(stream).await.expect("ws accept");
        let mut received = Vec::new();
        while let Some(Ok(msg)) = ws.next().await {
            if msg.is_text() {
                let v: Value = serde_json::from_str(msg.to_text().unwrap()).unwrap();
                received.push(v);
                if received.len() >= 2 {
                    break;
                }
            }
        }
        received
    });

    let res = dispatcher
        .execute(&cmd(
            "gui.stream.attach",
            None,
            json!({
                "window_id": "desktop",
                "ws_url": format!("ws://127.0.0.1:{port}/stream"),
                "fps": 10,
                "max_frames": 2,
            }),
        ))
        .await;
    assert!(res.ok, "gui.stream.attach ws failed: {:?}", res.error);
    let val = res.result.unwrap();
    assert_eq!(val["mode"], "websocket");
    let stream_id = val["stream_id"].as_str().unwrap().to_string();

    let frames = tokio::time::timeout(std::time::Duration::from_secs(20), server_task)
        .await
        .expect("ws frames timeout")
        .expect("server join");
    assert_eq!(frames.len(), 2);
    assert_eq!(frames[0]["type"], "frame");
    assert_eq!(frames[0]["stream_id"], stream_id);
    assert_eq!(frames[0]["seq"], 0);
    assert_eq!(frames[1]["seq"], 1);
}
