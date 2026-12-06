use base64::engine::general_purpose::STANDARD as BASE64;
use base64::Engine;
use serde_json::{json, Value};
use tempfile::tempdir;
use workgate_executor::dispatch::Dispatcher;
use workgate_executor::protocol::{
    ExecutorCommand, SESSION_CREATE_OP, SHELL_START_RESERVED_OP,
};

fn cmd(op: &str, session_id: Option<&str>, args: Value) -> ExecutorCommand {
    ExecutorCommand {
        id: "cmd_test".to_string(),
        op: op.to_string(),
        session_id: session_id.map(ToOwned::to_owned),
        args: args.as_object().cloned().unwrap_or_default(),
    }
}

#[tokio::test]
async fn hashline_core_tools_and_transfers_round_trip() {
    let dir = tempdir().expect("tempdir");
    let dispatcher = Dispatcher::new(dir.path().to_path_buf());
    let sid = "sess_roundtrip_123456789012";

    assert!(dispatcher
        .execute(&cmd(SESSION_CREATE_OP, Some(sid), json!({"workdir": "."})))
        .await
        .ok);

    assert!(dispatcher
        .execute(&cmd(
            "write_file",
            Some(sid),
            json!({"path": "sub/hello.txt", "content": "alpha\nbeta\ngamma\n"}),
        ))
        .await
        .ok);

    let read_res = dispatcher
        .execute(&cmd("read", Some(sid), json!({"path": "sub/hello.txt"})))
        .await;
    assert!(read_res.ok);
    let snap = read_res.result.as_ref().unwrap()["snapshot_id"]
        .as_str()
        .unwrap()
        .to_string();

    let edit_input = format!("[sub/hello.txt#{snap}]\n2:beta\n+BETA_UPDATED\n");
    assert!(dispatcher
        .execute(&cmd("hashline_edit", Some(sid), json!({"input": edit_input})))
        .await
        .ok);
    assert!(!dispatcher
        .execute(&cmd("hashline_edit", Some(sid), json!({"input": edit_input})))
        .await
        .ok);

    // transfer_copy_file + pack/unpack + temp path
    assert!(dispatcher
        .execute(&cmd(
            "transfer_copy_file",
            Some(sid),
            json!({"src_path": "sub/hello.txt", "dst_path": "copy.txt"}),
        ))
        .await
        .ok);

    let packed = dispatcher
        .execute(&cmd("transfer_pack_dir", Some(sid), json!({"path": "sub"})))
        .await;
    assert!(packed.ok, "pack failed: {:?}", packed.error);
    let archive_path = packed.result.as_ref().unwrap()["archive_path"]
        .as_str()
        .unwrap()
        .to_string();

    let unpacked = dispatcher
        .execute(&cmd(
            "transfer_unpack_archive",
            Some(sid),
            json!({"archive_path": archive_path, "dst_path": "restored"}),
        ))
        .await;
    assert!(unpacked.ok, "unpack failed: {:?}", unpacked.error);
    assert!(dir.path().join("restored/hello.txt").is_file());

    assert!(dispatcher
        .execute(&cmd(
            "transfer_delete_temp_path",
            Some(sid),
            json!({"path": archive_path}),
        ))
        .await
        .ok);
}

#[tokio::test]
async fn terminal_bridge_round_trip() {
    let dir = tempdir().expect("tempdir");
    let dispatcher = Dispatcher::new(dir.path().to_path_buf());
    let sid = "sess_bridge_123456789012";
    assert!(dispatcher
        .execute(&cmd(SESSION_CREATE_OP, Some(sid), json!({"workdir": "."})))
        .await
        .ok);

    let started = dispatcher
        .execute(&cmd(
            SHELL_START_RESERVED_OP,
            Some(sid),
            json!({"shell_id": "sh_bridge_1", "command": "sh"}),
        ))
        .await;
    assert!(started.ok, "shell start failed: {:?}", started.error);

    let opened = dispatcher
        .execute(&cmd(
            "open_terminal_bridge",
            Some(sid),
            json!({"shell_id": "sh_bridge_1", "cols": 100, "rows": 30}),
        ))
        .await;
    assert!(opened.ok, "open bridge failed: {:?}", opened.error);
    let bridge_id = opened.result.as_ref().unwrap()["bridge_id"]
        .as_str()
        .unwrap()
        .to_string();

    let wrote = dispatcher
        .execute(&cmd(
            "write_terminal_bridge",
            Some(sid),
            json!({"bridge_id": bridge_id, "data_b64": BASE64.encode(b"echo BRIDGE_OK\n")}),
        ))
        .await;
    assert!(wrote.ok);

    let resized = dispatcher
        .execute(&cmd(
            "resize_terminal_bridge",
            Some(sid),
            json!({"bridge_id": bridge_id, "cols": 120, "rows": 40}),
        ))
        .await;
    assert!(resized.ok);

    let read = dispatcher
        .execute(&cmd(
            "read_terminal_bridge",
            Some(sid),
            json!({"bridge_id": bridge_id, "wait_ms": 100}),
        ))
        .await;
    assert!(read.ok);

    let closed = dispatcher
        .execute(&cmd(
            "close_terminal_bridge",
            Some(sid),
            json!({"bridge_id": bridge_id}),
        ))
        .await;
    assert!(closed.ok);

    let _ = dispatcher
        .execute(&cmd(
            "kill_persistent_shell",
            Some(sid),
            json!({"shell_id": "sh_bridge_1"}),
        ))
        .await;
}

#[tokio::test]
async fn unsupported_operation_returns_structured_error() {
    let dir = tempdir().expect("tempdir");
    let dispatcher = Dispatcher::new(dir.path().to_path_buf());
    let res = dispatcher
        .execute(&cmd("gui.magic", None, json!({})))
        .await;
    assert!(!res.ok);
    assert_eq!(res.error.unwrap().code, "unsupported_operation");
}
