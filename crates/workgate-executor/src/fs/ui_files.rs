//! L1 WebUI Files surface (`ui.files.*` — all 12 operations).

use std::fs;
use std::io::{Read, Seek, SeekFrom};
use std::path::Path;
use std::time::UNIX_EPOCH;

use base64::engine::general_purpose::STANDARD as BASE64;
use base64::Engine;
use serde_json::{json, Value};

use crate::fs::snapshot::SnapshotStore;
use crate::path::resolve_path;
use crate::protocol::{ExecutorCommand, ExecutorResult};

fn mtime_secs(meta: &fs::Metadata) -> f64 {
    meta.modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn copy_dir_recursive(src: &Path, dst: &Path) -> std::io::Result<()> {
    fs::create_dir_all(dst)?;
    for entry in fs::read_dir(src)? {
        let entry = entry?;
        let target = dst.join(entry.file_name());
        if entry.file_type()?.is_dir() {
            copy_dir_recursive(&entry.path(), &target)?;
        } else {
            fs::copy(entry.path(), target)?;
        }
    }
    Ok(())
}

pub async fn handle_ui_files_op(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    match cmd.op.as_str() {
        "ui.files.list" => op_list(cmd, workdir),
        "ui.files.preview" => op_preview(cmd, workdir),
        "ui.files.content" => op_content(cmd, workdir),
        "ui.files.write" => op_write(cmd, workdir),
        "ui.files.download.info" => op_download_info(cmd, workdir),
        "ui.files.download.chunk" => op_download_chunk(cmd, workdir),
        "ui.files.upload" => op_upload(cmd, workdir),
        "ui.files.mkdir" => op_mkdir(cmd, workdir),
        "ui.files.delete" => op_delete(cmd, workdir),
        "ui.files.copy" => op_copy(cmd, workdir),
        "ui.files.move" => op_move(cmd, workdir),
        "ui.files.rename" => op_rename(cmd, workdir),
        other => ExecutorResult::err(
            &cmd.id,
            "unsupported_operation",
            format!("unsupported ui.files op: {other}"),
        ),
    }
}

#[allow(clippy::result_large_err)]
fn req_path<'a>(cmd: &'a ExecutorCommand, key: &str) -> Result<&'a str, ExecutorResult> {
    cmd.args.get(key).and_then(Value::as_str).ok_or_else(|| {
        ExecutorResult::err(&cmd.id, "invalid_args", format!("{} requires '{key}'", cmd.op))
    })
}

fn op_list(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let raw = cmd.args.get("path").and_then(Value::as_str).unwrap_or(".");
    let dir = resolve_path(workdir, raw);
    let rd = match fs::read_dir(&dir) {
        Ok(r) => r,
        Err(e) => return ExecutorResult::err(&cmd.id, "io_error", format!("list failed: {e}")),
    };
    let mut entries = Vec::new();
    for item in rd.flatten() {
        let p = item.path();
        let meta = match item.metadata() {
            Ok(m) => m,
            Err(_) => continue,
        };
        entries.push(json!({
            "name": item.file_name().to_string_lossy(),
            "path": p.to_string_lossy(),
            "kind": if meta.is_dir() { "dir" } else { "file" },
            "size": meta.len(),
            "mtime": mtime_secs(&meta),
        }));
    }
    entries.sort_by(|a, b| {
        let ka = a["kind"].as_str().unwrap_or("");
        let kb = b["kind"].as_str().unwrap_or("");
        ka.cmp(kb).then_with(|| a["name"].as_str().cmp(&b["name"].as_str()))
    });
    ExecutorResult::ok(
        &cmd.id,
        json!({ "path": dir.to_string_lossy(), "entries": entries }),
    )
}

fn op_preview(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let raw = match req_path(cmd, "path") {
        Ok(p) => p,
        Err(e) => return e,
    };
    let path = resolve_path(workdir, raw);
    let meta = match fs::metadata(&path) {
        Ok(m) => m,
        Err(e) => return ExecutorResult::err(&cmd.id, "io_error", format!("stat failed: {e}")),
    };
    let bytes = fs::read(&path).unwrap_or_default();
    let sha = SnapshotStore::sha256_hex(&bytes);
    let is_text = std::str::from_utf8(&bytes).is_ok();
    let preview = if is_text {
        String::from_utf8_lossy(&bytes[..bytes.len().min(32_768)]).into_owned()
    } else {
        String::new()
    };
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "path": path.to_string_lossy(),
            "size": meta.len(),
            "mtime": mtime_secs(&meta),
            "sha256": sha,
            "is_text": is_text,
            "content": preview,
        }),
    )
}

fn op_content(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let raw = match req_path(cmd, "path") {
        Ok(p) => p,
        Err(e) => return e,
    };
    let path = resolve_path(workdir, raw);
    let bytes = match fs::read(&path) {
        Ok(b) => b,
        Err(e) => return ExecutorResult::err(&cmd.id, "io_error", format!("read failed: {e}")),
    };
    let sha = SnapshotStore::sha256_hex(&bytes);
    let text = match String::from_utf8(bytes) {
        Ok(t) => t,
        Err(_) => return ExecutorResult::err(&cmd.id, "binary_file", "file is not valid UTF-8"),
    };
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "path": path.to_string_lossy(),
            "content": text,
            "sha256": sha,
        }),
    )
}

fn op_write(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let raw = match req_path(cmd, "path") {
        Ok(p) => p,
        Err(e) => return e,
    };
    let Some(content) = cmd.args.get("content").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "ui.files.write requires 'content'");
    };
    let overwrite = cmd.args.get("overwrite").and_then(Value::as_bool).unwrap_or(true);
    let expected_sha = cmd.args.get("expected_sha256").and_then(Value::as_str);
    let path = resolve_path(workdir, raw);
    if path.exists() {
        if !overwrite {
            return ExecutorResult::err(&cmd.id, "already_exists", "target file already exists");
        }
        if let Some(exp) = expected_sha {
            let cur = fs::read(&path).unwrap_or_default();
            let actual = SnapshotStore::sha256_hex(&cur);
            if actual != exp {
                return ExecutorResult::err(&cmd.id, "conflict", "expected_sha256 mismatch");
            }
        }
    }
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    if let Err(e) = fs::write(&path, content.as_bytes()) {
        return ExecutorResult::err(&cmd.id, "io_error", format!("write failed: {e}"));
    }
    let sha = SnapshotStore::sha256_hex(content.as_bytes());
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "action": "write",
            "path": path.to_string_lossy(),
            "size": content.len(),
            "sha256": sha,
        }),
    )
}

fn op_download_info(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let raw = match req_path(cmd, "path") {
        Ok(p) => p,
        Err(e) => return e,
    };
    let path = resolve_path(workdir, raw);
    let meta = match fs::metadata(&path) {
        Ok(m) => m,
        Err(e) => return ExecutorResult::err(&cmd.id, "io_error", format!("stat failed: {e}")),
    };
    let size = meta.len();
    let mtime = mtime_secs(&meta) as u64;
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "path": path.to_string_lossy(),
            "name": path.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default(),
            "size": size,
            "identity": [size, mtime],
        }),
    )
}

fn op_download_chunk(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let raw = match req_path(cmd, "path") {
        Ok(p) => p,
        Err(e) => return e,
    };
    let offset = cmd.args.get("offset").and_then(Value::as_u64).unwrap_or(0);
    let length = cmd.args.get("length").and_then(Value::as_u64).unwrap_or(65_536).min(4 * 1024 * 1024) as usize;
    let path = resolve_path(workdir, raw);
    let mut file = match fs::File::open(&path) {
        Ok(f) => f,
        Err(e) => return ExecutorResult::err(&cmd.id, "io_error", format!("open failed: {e}")),
    };
    if let Err(e) = file.seek(SeekFrom::Start(offset)) {
        return ExecutorResult::err(&cmd.id, "io_error", format!("seek failed: {e}"));
    }
    let mut buf = vec![0u8; length];
    let n = match file.read(&mut buf) {
        Ok(n) => n,
        Err(e) => return ExecutorResult::err(&cmd.id, "io_error", format!("read failed: {e}")),
    };
    buf.truncate(n);
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "offset": offset,
            "length": n,
            "eof": n < length,
            "data_base64": BASE64.encode(&buf),
        }),
    )
}

fn op_upload(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let raw = match req_path(cmd, "path") {
        Ok(p) => p,
        Err(e) => return e,
    };
    let Some(b64) = cmd.args.get("data_base64").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "ui.files.upload requires 'data_base64'");
    };
    let bytes = match BASE64.decode(b64) {
        Ok(b) => b,
        Err(e) => return ExecutorResult::err(&cmd.id, "invalid_args", format!("invalid base64: {e}")),
    };
    let path = resolve_path(workdir, raw);
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    if let Err(e) = fs::write(&path, &bytes) {
        return ExecutorResult::err(&cmd.id, "io_error", format!("upload write failed: {e}"));
    }
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "action": "upload",
            "path": path.to_string_lossy(),
            "size": bytes.len(),
            "sha256": SnapshotStore::sha256_hex(&bytes),
        }),
    )
}

fn op_mkdir(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let raw = match req_path(cmd, "path") {
        Ok(p) => p,
        Err(e) => return e,
    };
    let path = resolve_path(workdir, raw);
    match fs::create_dir_all(&path) {
        Ok(()) => ExecutorResult::ok(&cmd.id, json!({ "action": "mkdir", "path": path.to_string_lossy() })),
        Err(e) => ExecutorResult::err(&cmd.id, "io_error", format!("mkdir failed: {e}")),
    }
}

fn op_delete(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let raw = match req_path(cmd, "path") {
        Ok(p) => p,
        Err(e) => return e,
    };
    let recursive = cmd.args.get("recursive").and_then(Value::as_bool).unwrap_or(false);
    let path = resolve_path(workdir, raw);
    let res = if path.is_dir() {
        if recursive {
            fs::remove_dir_all(&path)
        } else {
            fs::remove_dir(&path)
        }
    } else {
        fs::remove_file(&path)
    };
    match res {
        Ok(()) => ExecutorResult::ok(&cmd.id, json!({ "action": "delete", "path": path.to_string_lossy() })),
        Err(e) => ExecutorResult::err(&cmd.id, "io_error", format!("delete failed: {e}")),
    }
}

fn op_copy(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let src_raw = match req_path(cmd, "path") {
        Ok(p) => p,
        Err(e) => return e,
    };
    let dst_raw = match req_path(cmd, "destination") {
        Ok(p) => p,
        Err(e) => return e,
    };
    let src = resolve_path(workdir, src_raw);
    let dst = resolve_path(workdir, dst_raw);
    let res = if src.is_dir() {
        copy_dir_recursive(&src, &dst)
    } else {
        if let Some(parent) = dst.parent() {
            let _ = fs::create_dir_all(parent);
        }
        fs::copy(&src, &dst).map(|_| ())
    };
    match res {
        Ok(()) => ExecutorResult::ok(&cmd.id, json!({ "action": "copy", "path": dst.to_string_lossy() })),
        Err(e) => ExecutorResult::err(&cmd.id, "io_error", format!("copy failed: {e}")),
    }
}

fn op_move(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let src_raw = match req_path(cmd, "path") {
        Ok(p) => p,
        Err(e) => return e,
    };
    let dst_raw = match req_path(cmd, "destination") {
        Ok(p) => p,
        Err(e) => return e,
    };
    let src = resolve_path(workdir, src_raw);
    let dst = resolve_path(workdir, dst_raw);
    if let Some(parent) = dst.parent() {
        let _ = fs::create_dir_all(parent);
    }
    match fs::rename(&src, &dst) {
        Ok(()) => ExecutorResult::ok(&cmd.id, json!({ "action": "move", "path": dst.to_string_lossy() })),
        Err(e) => ExecutorResult::err(&cmd.id, "io_error", format!("move failed: {e}")),
    }
}

fn op_rename(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let raw = match req_path(cmd, "path") {
        Ok(p) => p,
        Err(e) => return e,
    };
    let new_name = match req_path(cmd, "name") {
        Ok(n) => n.trim(),
        Err(e) => return e,
    };
    if new_name.is_empty() || new_name.contains('/') || new_name.contains('\\') {
        return ExecutorResult::err(&cmd.id, "invalid_args", "invalid rename target name");
    }
    let src = resolve_path(workdir, raw);
    let Some(parent) = src.parent() else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "cannot rename root path");
    };
    let dst = parent.join(new_name);
    match fs::rename(&src, &dst) {
        Ok(()) => ExecutorResult::ok(&cmd.id, json!({ "action": "rename", "path": dst.to_string_lossy() })),
        Err(e) => ExecutorResult::err(&cmd.id, "io_error", format!("rename failed: {e}")),
    }
}
