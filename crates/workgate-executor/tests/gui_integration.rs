use serde_json::{json, Value};
use tempfile::tempdir;
use workgate_executor::dispatch::Dispatcher;
use workgate_executor::protocol::ExecutorCommand;

fn cmd(op: &str, args: Value) -> ExecutorCommand {
    ExecutorCommand {
        id: "cmd_gui".to_string(),
        op: op.to_string(),
        session_id: None,
        args: args.as_object().cloned().unwrap_or_default(),
    }
}

#[tokio::test]
async fn gui_state_single_use_enforcement_and_wait_action() {
    let dir = tempdir().expect("tempdir");
    let dispatcher = Dispatcher::new(dir.path().to_path_buf());

    // gui_list succeeds even on headless CI
    let listed = dispatcher.execute(&cmd("gui_list", json!({}))).await;
    assert!(listed.ok);
    assert!(listed.result.as_ref().unwrap()["windows"].is_array());

    // Mint a fresh single-use state_id (screenshot=false for headless CI)
    let state = dispatcher
        .execute(&cmd(
            "gui_state",
            json!({"window_id": "test:win1", "screenshot": false}),
        ))
        .await;
    assert!(state.ok);
    let sid = state.result.as_ref().unwrap()["state_id"]
        .as_str()
        .unwrap()
        .to_string();
    assert_eq!(sid.len(), 32);

    // First gui_action consumes state_id and succeeds
    let first = dispatcher
        .execute(&cmd(
            "gui_action",
            json!({
                "window_id": "test:win1",
                "state_id": sid,
                "actions": [{"type": "wait", "ms": 5}],
            }),
        ))
        .await;
    assert!(first.ok, "first gui_action failed: {:?}", first.error);

    // Replaying the same state_id MUST fail closed
    let replay = dispatcher
        .execute(&cmd(
            "gui_action",
            json!({
                "window_id": "test:win1",
                "state_id": sid,
                "actions": [{"type": "wait", "ms": 5}],
            }),
        ))
        .await;
    assert!(!replay.ok);
    assert_eq!(replay.error.unwrap().code, "stale_gui_state");
}

#[test]
fn gui_element_parsing_and_element_id_coord_resolution() {
    let raw = "ControlType.Button\tSubmit\t100\t200\t80\t40\nControlType.Edit\tName\t10\t20\t200\t30\n";
    let elems = workgate_executor::gui::platform::parse_tab_elements(raw, 10);
    assert_eq!(elems.len(), 2);
    assert_eq!(elems[0].element_id, "el_1");
    assert_eq!(elems[0].name, "Submit");

    let coords = workgate_executor::gui::platform::resolve_action_coords(
        &json!({"type": "click", "element_id": "el_1"}),
        &elems,
    )
    .expect("resolve el_1");
    assert_eq!(coords, (140, 220));

    let missing = workgate_executor::gui::platform::resolve_action_coords(
        &json!({"type": "click", "element_id": "el_999"}),
        &elems,
    );
    assert!(missing.is_err());
}
