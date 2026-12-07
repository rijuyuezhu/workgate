//! L1 desktop stream attachment handler (`gui.stream.attach`).

use std::sync::atomic::{AtomicU64, Ordering};

use base64::engine::general_purpose::STANDARD as BASE64;
use base64::Engine;
use serde_json::{json, Value};

use crate::gui::platform::capture_screenshot_png;
use crate::protocol::{ExecutorCommand, ExecutorResult};

static STREAM_SEQ: AtomicU64 = AtomicU64::new(1);

pub async fn handle_gui_stream_attach(cmd: &ExecutorCommand) -> ExecutorResult {
    let window_id = cmd
        .args
        .get("window_id")
        .and_then(Value::as_str)
        .unwrap_or("desktop");
    let seq = STREAM_SEQ.fetch_add(1, Ordering::Relaxed);
    let stream_id = format!("gstream_{}_{seq}", std::process::id());
    let include_frame = cmd
        .args
        .get("include_frame")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let frame_b64 = if include_frame {
        capture_screenshot_png().map(|b| BASE64.encode(b))
    } else {
        None
    };
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "attached": true,
            "stream_id": stream_id,
            "window_id": window_id,
            "format": "png",
            "frame_b64": frame_b64,
        }),
    )
}
