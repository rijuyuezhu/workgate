//! L1 image inspection handler (`view_image`).

use std::path::Path;

use base64::engine::general_purpose::STANDARD as BASE64;
use base64::Engine;
use serde_json::{json, Value};
use tokio::fs;

use crate::fs::snapshot::display_rel_path;
use crate::path::resolve_path;
use crate::protocol::{ExecutorCommand, ExecutorResult};

const MAX_IMAGE_BYTES: usize = 20 * 1024 * 1024;

pub fn detect_image_mime(bytes: &[u8]) -> Option<&'static str> {
    if bytes.len() >= 8 && bytes[..8] == [0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A] {
        Some("image/png")
    } else if bytes.len() >= 3 && bytes[..3] == [0xFF, 0xD8, 0xFF] {
        Some("image/jpeg")
    } else if bytes.len() >= 6 && (&bytes[..6] == b"GIF87a" || &bytes[..6] == b"GIF89a") {
        Some("image/gif")
    } else if bytes.len() >= 12 && &bytes[..4] == b"RIFF" && &bytes[8..12] == b"WEBP" {
        Some("image/webp")
    } else {
        None
    }
}

pub async fn handle_view_image(
    cmd: &ExecutorCommand,
    workdir: &Path,
) -> ExecutorResult {
    let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "view_image requires path");
    };
    let full = resolve_path(workdir, raw_path);
    let bytes = match fs::read(&full).await {
        Ok(b) => b,
        Err(err) => {
            return ExecutorResult::err(
                &cmd.id,
                "io_error",
                format!("failed to read image {}: {err}", full.display()),
            )
        }
    };
    if bytes.len() > MAX_IMAGE_BYTES {
        return ExecutorResult::err(
            &cmd.id,
            "image_too_large",
            format!("image exceeds {MAX_IMAGE_BYTES} bytes limit"),
        );
    }
    let Some(mime_type) = detect_image_mime(&bytes) else {
        return ExecutorResult::err(
            &cmd.id,
            "unsupported_image_format",
            "file is not a supported PNG, JPEG, GIF, or WebP image",
        );
    };
    let display = display_rel_path(workdir, &full);
    let b64 = BASE64.encode(&bytes);
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "content": [{
                "type": "image",
                "data": b64,
                "mimeType": mime_type,
            }],
            "structuredContent": {
                "session_id": cmd.session_id.clone().unwrap_or_default(),
                "path": display,
                "mime_type": mime_type,
                "bytes": bytes.len(),
            },
            "isError": false,
        }),
    )
}
