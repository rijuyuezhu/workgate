use base64::engine::general_purpose::STANDARD as BASE64;
use base64::Engine;
use serde_json::{json, Value};
use tempfile::tempdir;
use workgate_executor::dispatch::Dispatcher;
use workgate_executor::protocol::ExecutorCommand;

fn cmd(op: &str, args: Value) -> ExecutorCommand {
    ExecutorCommand {
        id: "cmd_ui".to_string(),
        op: op.to_string(),
        session_id: None,
        args: args.as_object().cloned().unwrap_or_default(),
    }
}

#[tokio::test]
async fn ui_files_full_12_op_lifecycle() {
    let dir = tempdir().expect("tempdir");
    let dispatcher = Dispatcher::new(dir.path().to_path_buf());

    // 1. mkdir
    assert!(dispatcher.execute(&cmd("ui.files.mkdir", json!({"path": "sub"}))).await.ok);

    // 2. write + 3. content + 4. preview + 5. list
    let wr = dispatcher
        .execute(&cmd("ui.files.write", json!({"path": "sub/a.txt", "content": "hello-ui"})))
        .await;
    assert!(wr.ok, "write failed: {:?}", wr.error);
    let sha = wr.result.unwrap()["sha256"].as_str().unwrap().to_string();

    // Conflict check on stale sha
    let bad = dispatcher
        .execute(&cmd(
            "ui.files.write",
            json!({"path": "sub/a.txt", "content": "x", "expected_sha256": "0".repeat(64)}),
        ))
        .await;
    assert!(!bad.ok);
    assert_eq!(bad.error.unwrap().code, "conflict");

    // Valid optimistic update
    assert!(dispatcher
        .execute(&cmd(
            "ui.files.write",
            json!({"path": "sub/a.txt", "content": "hello-v2", "expected_sha256": sha}),
        ))
        .await
        .ok);

    let cont = dispatcher.execute(&cmd("ui.files.content", json!({"path": "sub/a.txt"}))).await;
    assert_eq!(cont.result.unwrap()["content"], "hello-v2");

    let prev = dispatcher.execute(&cmd("ui.files.preview", json!({"path": "sub/a.txt"}))).await;
    assert_eq!(prev.result.unwrap()["is_text"], true);

    let listed = dispatcher.execute(&cmd("ui.files.list", json!({"path": "sub"}))).await;
    assert_eq!(listed.result.unwrap()["entries"].as_array().unwrap().len(), 1);

    // 6. download.info + 7. download.chunk + 8. upload
    let dinfo = dispatcher.execute(&cmd("ui.files.download.info", json!({"path": "sub/a.txt"}))).await;
    assert_eq!(dinfo.result.unwrap()["size"], 8);

    let dchunk = dispatcher
        .execute(&cmd("ui.files.download.chunk", json!({"path": "sub/a.txt", "offset": 0, "length": 64})))
        .await;
    let b64 = dchunk.result.unwrap()["data_base64"].as_str().unwrap().to_string();
    assert_eq!(BASE64.decode(&b64).unwrap(), b"hello-v2");

    let up = dispatcher
        .execute(&cmd("ui.files.upload", json!({"path": "sub/up.bin", "data_base64": b64})))
        .await;
    assert!(up.ok);

    // 9. copy + 10. rename + 11. move + 12. delete
    assert!(dispatcher
        .execute(&cmd("ui.files.copy", json!({"path": "sub/up.bin", "destination": "sub/copy.bin"})))
        .await
        .ok);
    assert!(dispatcher
        .execute(&cmd("ui.files.rename", json!({"path": "sub/copy.bin", "name": "renamed.bin"})))
        .await
        .ok);
    assert!(dispatcher
        .execute(&cmd("ui.files.move", json!({"path": "sub/renamed.bin", "destination": "moved.bin"})))
        .await
        .ok);
    assert!(dir.path().join("moved.bin").is_file());
    assert!(dispatcher
        .execute(&cmd("ui.files.delete", json!({"path": "moved.bin"})))
        .await
        .ok);
    assert!(!dir.path().join("moved.bin").exists());
}

#[tokio::test]
async fn ui_terminals_session_helpers_config_apply_and_telemetry() {
    let dir = tempdir().expect("tempdir");
    let dispatcher = Dispatcher::new(dir.path().to_path_buf());

    let orient = dispatcher.execute(&cmd("session.orientation", json!({}))).await;
    assert!(orient.ok);
    assert_eq!(
        orient.result.unwrap()["environment"]["runtime"]["os"],
        std::env::consts::OS
    );

    let res_wd = dispatcher
        .execute(&cmd("session.resolve_workdir", json!({"workdir": "."})))
        .await;
    assert!(res_wd.ok);
    assert_eq!(res_wd.result.unwrap()["exists"], true);

    let terms = dispatcher.execute(&cmd("ui.terminals.list", json!({}))).await;
    assert!(terms.ok);

    let cfg_path = dir.path().join("exec.json");
    let applied = dispatcher
        .execute(&cmd("ui.config.apply", json!({"config_path": cfg_path.to_string_lossy()})))
        .await;
    assert!(applied.ok);
    assert_eq!(applied.result.unwrap()["applied"], true);

    let diag = dispatcher.execute(&cmd("ui.executor_diagnostics", json!({}))).await;
    assert!(diag.ok);
    assert!(diag.result.unwrap()["telemetry"]["cpu_count"].as_u64().unwrap() >= 1);

    let auth = dispatcher.execute(&cmd("ui.mcp.auth", json!({"server": "demo"}))).await;
    assert!(auth.ok);
    assert_eq!(auth.result.unwrap()["authenticated"], true);
}
