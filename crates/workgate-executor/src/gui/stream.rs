//! L1 outbound WebSocket desktop stream (`gui.stream.attach`).

use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use base64::engine::general_purpose::STANDARD as BASE64;
use base64::Engine;
use futures_util::SinkExt;
use serde_json::{json, Value};
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::Message;

use crate::gui::platform::capture_screenshot_png;
use crate::protocol::{ExecutorCommand, ExecutorResult};

static STREAM_SEQ: AtomicU64 = AtomicU64::new(1);

async fn run_ws_stream(
    ws_url: String,
    token: Option<String>,
    stream_id: String,
    window_id: String,
    fps: u64,
    max_frames: Option<u64>,
) {
    let Ok(mut req) = ws_url.into_client_request() else {
        return;
    };
    if let Some(tok) = token {
        if let Ok(val) = format!("Bearer {tok}").parse() {
            req.headers_mut().insert("Authorization", val);
        }
    }
    let Ok((mut ws, _)) = tokio_tungstenite::connect_async(req).await else {
        return;
    };
    let interval = Duration::from_millis((1000 / fps.clamp(1, 10)).max(100));
    let mut seq = 0u64;
    loop {
        if let Some(limit) = max_frames {
            if seq >= limit {
                break;
            }
        }
        let frame_b64 = tokio::task::spawn_blocking(capture_screenshot_png)
            .await
            .ok()
            .flatten()
            .map(|b| BASE64.encode(b));
        let msg = json!({
            "type": "frame",
            "stream_id": stream_id,
            "window_id": window_id,
            "seq": seq,
            "format": "png",
            "frame_b64": frame_b64,
        });
        if ws.send(Message::Text(msg.to_string().into())).await.is_err() {
            break;
        }
        seq += 1;
        tokio::time::sleep(interval).await;
    }
    let _ = ws.close(None).await;
}

pub async fn handle_gui_stream_attach(cmd: &ExecutorCommand) -> ExecutorResult {
    let window_id = cmd
        .args
        .get("window_id")
        .and_then(Value::as_str)
        .unwrap_or("desktop")
        .to_string();
    let seq = STREAM_SEQ.fetch_add(1, Ordering::Relaxed);
    let stream_id = cmd
        .args
        .get("stream_id")
        .and_then(Value::as_str)
        .filter(|s| !s.trim().is_empty())
        .map(ToOwned::to_owned)
        .unwrap_or_else(|| format!("gstream_{}_{seq}", std::process::id()));
    let fps = cmd.args.get("fps").and_then(Value::as_u64).unwrap_or(2).clamp(1, 10);
    let max_frames = cmd.args.get("max_frames").and_then(Value::as_u64);

    if let Some(ws_url) = cmd
        .args
        .get("stream_url")
        .or_else(|| cmd.args.get("ws_url"))
        .and_then(Value::as_str)
    {
        let token = cmd.args.get("token").and_then(Value::as_str).map(ToOwned::to_owned);
        let sid = stream_id.clone();
        let wid = window_id.clone();
        let url = ws_url.to_string();
        tokio::spawn(async move {
            run_ws_stream(url, token, sid, wid, fps, max_frames).await;
        });
        return ExecutorResult::ok(
            &cmd.id,
            json!({
                "attached": true,
                "connected": true,
                "mode": "websocket",
                "stream_id": stream_id,
                "window_id": window_id,
                "fps": fps,
                "format": "png",
            }),
        );
    }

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
            "connected": true,
            "mode": "snapshot",
            "stream_id": stream_id,
            "window_id": window_id,
            "format": "png",
            "frame_b64": frame_b64,
        }),
    )
}
