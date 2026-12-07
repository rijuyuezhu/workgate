//! L1 RPC handlers for `gui_list`, `gui_state`, and `gui_action`.

use base64::engine::general_purpose::STANDARD as BASE64;
use base64::Engine;
use serde_json::{json, Value};

use crate::gui::platform::{
    capture_screenshot_png, collect_elements, dispatch_gui_action, list_windows,
};
use crate::gui::types::GuiStateStore;
use crate::protocol::{ExecutorCommand, ExecutorResult};

pub async fn handle_gui_list(cmd: &ExecutorCommand) -> ExecutorResult {
    match list_windows() {
        Ok(windows) => ExecutorResult::ok(&cmd.id, json!({ "windows": windows })),
        Err(msg) => ExecutorResult::err(&cmd.id, "gui_error", msg),
    }
}

pub async fn handle_gui_state(
    cmd: &ExecutorCommand,
    store: &GuiStateStore,
) -> ExecutorResult {
    let Some(window_id) = cmd.args.get("window_id").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "gui_state requires window_id",
        );
    };
    let windows = list_windows().unwrap_or_default();
    let matched = windows.into_iter().find(|w| w.window_id == window_id);
    let bounds = matched.as_ref().and_then(|w| w.bounds.clone());
    let app_name = matched.as_ref().map(|w| w.app.as_str()).unwrap_or("");
    let include_elements = cmd
        .args
        .get("include_elements")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let max_elements = cmd
        .args
        .get("max_elements")
        .and_then(Value::as_u64)
        .unwrap_or(300) as usize;
    let elements = if include_elements {
        collect_elements(window_id, app_name, max_elements)
    } else {
        Vec::new()
    };
    let state_id = store.mint(window_id, bounds.clone(), elements.clone());
    let want_shot = cmd
        .args
        .get("screenshot")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let screenshot_b64 = if want_shot {
        capture_screenshot_png().map(|b| BASE64.encode(b))
    } else {
        None
    };

    ExecutorResult::ok(
        &cmd.id,
        json!({
            "state_id": state_id,
            "window_id": window_id,
            "title": matched.as_ref().map(|w| w.title.as_str()).unwrap_or(""),
            "app": matched.as_ref().map(|w| w.app.as_str()).unwrap_or(""),
            "bounds": bounds,
            "elements": elements,
            "screenshot_b64": screenshot_b64,
        }),
    )
}

pub async fn handle_gui_action(
    cmd: &ExecutorCommand,
    store: &GuiStateStore,
) -> ExecutorResult {
    let Some(window_id) = cmd.args.get("window_id").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "gui_action requires window_id",
        );
    };
    let Some(state_id) = cmd.args.get("state_id").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "gui_action requires state_id",
        );
    };
    let Some(actions) = cmd.args.get("actions").and_then(Value::as_array) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "gui_action requires actions array",
        );
    };
    let observed = match store.consume(state_id, window_id) {
        Ok(obs) => obs,
        Err(msg) => return ExecutorResult::err(&cmd.id, "stale_gui_state", msg),
    };
    let mut applied = 0usize;
    for action in actions {
        if let Err(msg) = dispatch_gui_action(action, &observed.elements) {
            return ExecutorResult::err(&cmd.id, "gui_action_failed", msg);
        }
        applied += 1;
    }
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "window_id": window_id,
            "state_id": state_id,
            "actions_applied": applied,
        }),
    )
}
