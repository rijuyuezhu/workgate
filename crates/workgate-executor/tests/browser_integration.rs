use serde_json::{json, Value};
use tempfile::tempdir;
use workgate_executor::dispatch::Dispatcher;
use workgate_executor::protocol::{ExecutorCommand, SESSION_CREATE_OP};

fn cmd(op: &str, session_id: Option<&str>, args: Value) -> ExecutorCommand {
    ExecutorCommand {
        id: "cmd_br".to_string(),
        op: op.to_string(),
        session_id: session_id.map(ToOwned::to_owned),
        args: args.as_object().cloned().unwrap_or_default(),
    }
}

#[tokio::test]
async fn browser_session_validation_list_and_run_script() {
    let dir = tempdir().expect("tempdir");
    let dispatcher = Dispatcher::new(dir.path().to_path_buf());
    let sid = "sess_browser_123456789012";
    assert!(dispatcher
        .execute(&cmd(SESSION_CREATE_OP, Some(sid), json!({"workdir": "."})))
        .await
        .ok);

    // Reject file:// scheme
    let bad = dispatcher
        .execute(&cmd(
            "browser_session",
            Some(sid),
            json!({"action": "start", "url": "file:///etc/passwd"}),
        ))
        .await;
    assert!(!bad.ok);
    assert_eq!(bad.error.unwrap().code, "invalid_url");

    // Empty list succeeds
    let listed = dispatcher
        .execute(&cmd("browser_session", Some(sid), json!({"action": "list"})))
        .await;
    assert!(listed.ok);
    assert_eq!(listed.result.as_ref().unwrap()["sessions"], json!([]));

    // browser_run_script executes Python script cleanly
    let script_res = dispatcher
        .execute(&cmd(
            "browser_run_script",
            Some(sid),
            json!({"script": "print('browser-script-ok')"}),
        ))
        .await;
    assert!(script_res.ok, "script failed: {:?}", script_res.error);
    assert_eq!(
        script_res.result.as_ref().unwrap()["stdout"].as_str().unwrap().trim(),
        "browser-script-ok"
    );
}
