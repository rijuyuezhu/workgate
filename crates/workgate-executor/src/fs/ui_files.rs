//! L1 WebUI Files surface (`ui.files.*` — all 12 operations, field-aligned with Python Control).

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

const UI_FILE_DIRECTORY_MAX_ENTRIES: usize = 500;
const UI_FILE_BINARY_PREVIEW_BYTES: usize = 256;
const UI_FILE_PREVIEW_MAX_BYTES: usize = 65_536;

fn mtime_secs(meta: &fs::Metadata) -> f64 {
    meta.modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn hex_encode(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        use std::fmt::Write;
        let _ = write!(out, "{b:02x}");
    }
    out
}

fn media_type_for(path: &Path) -> &'static str {
    match path
        .extension()
        .and_then(|s| s.to_str())
        .map(|s| s.to_ascii_lowercase())
        .as_deref()
    {
        Some("png") => "image/png",
        Some("jpg" | "jpeg") => "image/jpeg",
        Some("gif") => "image/gif",
        Some("webp") => "image/webp",
        Some("svg") => "image/svg+xml",
        Some("json") => "application/json",
        Some("md") => "text/markdown",
        Some("html" | "htm") => "text/html",
        Some("css") => "text/css",
        Some("js" | "mjs") => "text/javascript",
        Some("py" | "rs" | "ts" | "tsx" | "txt" | "toml" | "yaml" | "yml" | "sh") => "text/plain",
        _ => "application/octet-stream",
    }
}

fn copy_symlink(src: &Path, dst: &Path) -> std::io::Result<()> {
    let link_target = fs::read_link(src)?;
    #[cfg(unix)]
    {
        std::os::unix::fs::symlink(link_target, dst)
    }
    #[cfg(not(unix))]
    {
        fs::copy(src, dst).map(|_| ())
    }
}

fn copy_dir_recursive(src: &Path, dst: &Path) -> std::io::Result<()> {
    fs::create_dir(dst)?;
    for entry in fs::read_dir(src)? {
        let entry = entry?;
        let target = dst.join(entry.file_name());
        let ft = entry.file_type()?;
        if ft.is_symlink() {
            copy_symlink(&entry.path(), &target)?;
        } else if ft.is_dir() {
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

fn rel_display(path: &Path, workdir: &Path) -> String {
    let p = match (path.parent().and_then(|d| fs::canonicalize(d).ok()), path.file_name()) {
        (Some(parent), Some(name)) => parent.join(name),
        _ => fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf()),
    };
    let w = fs::canonicalize(workdir).unwrap_or_else(|_| workdir.to_path_buf());
    if p == w {
        return ".".to_string();
    }
    match p.strip_prefix(&w) {
        Ok(rel) => rel.to_string_lossy().replace('\\', "/"),
        Err(_) => p.to_string_lossy().to_string(),
    }
}

fn build_list_payload(dir: &Path, workdir: &Path) -> Result<Value, String> {
    let dir = fs::canonicalize(dir).unwrap_or_else(|_| dir.to_path_buf());
    let rd = fs::read_dir(&dir).map_err(|e| format!("list failed: {e}"))?;
    let mut entries = Vec::new();
    for item in rd.flatten() {
        let p = item.path();
        let meta = match item.metadata() {
            Ok(m) => m,
            Err(_) => continue,
        };
        let is_dir = meta.is_dir();
        let name = item.file_name().to_string_lossy().to_string();
        entries.push(json!({
            "name": name,
            "path": rel_display(&p, workdir),
            "type": if is_dir { "directory" } else { "file" },
            "kind": if is_dir { "dir" } else { "file" },
            "hidden": name.starts_with('.'),
            "size": meta.len(),
            "mtime": mtime_secs(&meta),
        }));
    }
    entries.sort_by(|a, b| {
        let ka = a["kind"].as_str().unwrap_or("");
        let kb = b["kind"].as_str().unwrap_or("");
        ka.cmp(kb).then_with(|| a["name"].as_str().cmp(&b["name"].as_str()))
    });
    let total = entries.len();
    let is_truncated = total > UI_FILE_DIRECTORY_MAX_ENTRIES;
    entries.truncate(UI_FILE_DIRECTORY_MAX_ENTRIES);
    let parent = dir.parent().unwrap_or(&dir);
    Ok(json!({
        "path": rel_display(&dir, workdir),
        "parent": rel_display(parent, workdir),
        "count": entries.len(),
        "limit_count": UI_FILE_DIRECTORY_MAX_ENTRIES,
        "is_truncated": is_truncated,
        "entries": entries,
        "mutations": {
            "write": true,
            "delete": true,
            "copy": true,
            "move": true,
            "rename": true,
            "mkdir": true,
        },
    }))
}

fn op_list(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let raw = cmd.args.get("path").and_then(Value::as_str).unwrap_or(".");
    let dir = resolve_path(workdir, raw);
    match build_list_payload(&dir, workdir) {
        Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
        Err(msg) => ExecutorResult::err(&cmd.id, "io_error", msg),
    }
}

fn op_preview(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let raw = match req_path(cmd, "path") {
        Ok(p) => p,
        Err(e) => return e,
    };
    let path = resolve_path(workdir, raw);
    if path.is_dir() {
        return match build_list_payload(&path, workdir) {
            Ok(mut obj) => {
                if let Some(m) = obj.as_object_mut() {
                    m.insert("kind".into(), json!("directory"));
                }
                ExecutorResult::ok(&cmd.id, obj)
            }
            Err(msg) => ExecutorResult::err(&cmd.id, "io_error", msg),
        };
    }
    let meta = match fs::metadata(&path) {
        Ok(m) => m,
        Err(e) => return ExecutorResult::err(&cmd.id, "io_error", format!("stat failed: {e}")),
    };
    let max_read_bytes: u64 = std::env::var("WORKGATE_MAX_FILE_READ_BYTES")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(5 * 1024 * 1024);
    let media_type = media_type_for(&path);
    if media_type.starts_with("image/") && media_type != "image/svg+xml" {
        if meta.len() > max_read_bytes {
            return ExecutorResult::ok(&cmd.id, json!({
                "kind": "image", "path": rel_display(&path, workdir), "bytes": meta.len(),
                "media_type": media_type, "inline": false,
                "message": format!("Image exceeds inline preview limit ({max_read_bytes} bytes)"),
            }));
        }
        let bytes = fs::read(&path).unwrap_or_default();
        return ExecutorResult::ok(&cmd.id, json!({
            "kind": "image", "path": rel_display(&path, workdir), "bytes": meta.len(),
            "media_type": media_type, "inline": true, "data_base64": BASE64.encode(&bytes),
        }));
    }
    let bytes = fs::read(&path).unwrap_or_default();
    let sha = SnapshotStore::sha256_hex(&bytes);
    if let Ok(text) = std::str::from_utf8(&bytes) {
        let preview_truncated = bytes.len() > UI_FILE_PREVIEW_MAX_BYTES;
        let preview = if preview_truncated { text.chars().take(UI_FILE_PREVIEW_MAX_BYTES).collect() } else { text.to_string() };
        ExecutorResult::ok(&cmd.id, json!({
            "kind": "text", "path": rel_display(&path, workdir), "bytes": meta.len(), "size": meta.len(),
            "mtime": mtime_secs(&meta), "sha256": sha, "file_sha256": sha, "media_type": media_type,
            "is_text": true, "preview_truncated": preview_truncated, "content": preview,
        }))
    } else {
        let n = bytes.len().min(UI_FILE_BINARY_PREVIEW_BYTES);
        ExecutorResult::ok(&cmd.id, json!({
            "kind": "binary", "path": rel_display(&path, workdir), "bytes": meta.len(),
            "media_type": media_type, "preview_encoding": "hex", "preview_bytes": n, "preview": hex_encode(&bytes[..n]),
        }))
    }
}

fn op_content(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let raw = match req_path(cmd, "path") { Ok(p) => p, Err(e) => return e };
    let path = resolve_path(workdir, raw);
    let meta = match fs::metadata(&path) {
        Ok(m) => m,
        Err(e) => return ExecutorResult::err_typed(&cmd.id, "FileNotFoundError", format!("read failed: {e}")),
    };
    if !meta.is_file() {
        return ExecutorResult::err_typed(&cmd.id, "ValueError", "Only regular text files can be opened in the text editor");
    }
    let max_read_bytes: u64 = std::env::var("WORKGATE_MAX_FILE_READ_BYTES")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(5 * 1024 * 1024);
    if meta.len() > max_read_bytes {
        return ExecutorResult::err_typed(&cmd.id, "ValueError", format!("File exceeds editor read limit ({max_read_bytes} bytes)"));
    }
    let bytes = match fs::read(&path) {
        Ok(b) => b,
        Err(e) => return ExecutorResult::err(&cmd.id, "io_error", format!("read failed: {e}")),
    };
    if bytes.contains(&0) {
        return ExecutorResult::err_typed(&cmd.id, "ValueError", "Binary files cannot be opened in the text editor");
    }
    let sha = SnapshotStore::sha256_hex(&bytes);
    let text = match String::from_utf8(bytes) {
        Ok(t) => t,
        Err(_) => return ExecutorResult::err_typed(&cmd.id, "ValueError", "Binary files cannot be opened in the text editor"),
    };
    ExecutorResult::ok(&cmd.id, json!({
        "kind": "text", "path": rel_display(&path, workdir), "content": text, "truncated": false, "file_sha256": sha, "sha256": sha,
    }))
}

fn op_write(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let raw = match req_path(cmd, "path") { Ok(p) => p, Err(e) => return e };
    let Some(content) = cmd.args.get("content").and_then(Value::as_str) else {
        return ExecutorResult::err(&cmd.id, "invalid_args", "ui.files.write requires 'content'");
    };
    let overwrite = cmd.args.get("overwrite").and_then(Value::as_bool).unwrap_or(true);
    let expected_sha = cmd.args.get("expected_sha256").and_then(Value::as_str);
    let path = resolve_path(workdir, raw);
    let existed = path.exists();
    if existed {
        if !overwrite { return ExecutorResult::err_typed(&cmd.id, "FileExistsError", "target file already exists"); }
        if let Some(exp) = expected_sha {
            let cur = fs::read(&path).unwrap_or_default();
            if SnapshotStore::sha256_hex(&cur) != exp {
                return ExecutorResult::err(&cmd.id, "conflict", "File changed on disk; reload before saving");
            }
        }
    }
    if !path.parent().is_some_and(Path::is_dir) {
        return ExecutorResult::err_typed(&cmd.id, "FileNotFoundError", "parent directory does not exist");
    }
    if let Err(e) = fs::write(&path, content.as_bytes()) {
        return ExecutorResult::err(&cmd.id, "io_error", format!("write failed: {e}"));
    }
    let sha = SnapshotStore::sha256_hex(content.as_bytes());
    ExecutorResult::ok(&cmd.id, json!({
        "action": "write", "path": rel_display(&path, workdir), "created": !existed, "bytes": content.len(), "size": content.len(), "file_sha256": sha, "sha256": sha,
    }))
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
    let mtime_ns = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos() as u64)
        .unwrap_or(0);
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "path": path.to_string_lossy(),
            "name": path.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default(),
            "size": size,
            "identity": [0, 0, size, mtime_ns, mtime_ns],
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
            "bytes": n,
            "length": n,
            "eof": n < length,
            "sha256": SnapshotStore::sha256_hex(&buf),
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
        Err(e) => return ExecutorResult::err_typed(&cmd.id, "ValueError", format!("Invalid base64: {e}")),
    };
    if bytes.len() > 2_000_000 { return ExecutorResult::err_typed(&cmd.id, "ValueError", "Upload exceeds maximum size"); }
    let path = resolve_path(workdir, raw);
    let overwrite = cmd.args.get("overwrite").and_then(Value::as_bool).unwrap_or(false);
    if path.exists() && !overwrite { return ExecutorResult::err_typed(&cmd.id, "FileExistsError", "destination already exists"); }
    if !path.parent().is_some_and(Path::is_dir) { return ExecutorResult::err_typed(&cmd.id, "FileNotFoundError", "parent directory does not exist"); }
    if let Err(e) = fs::write(&path, &bytes) {
        return ExecutorResult::err(&cmd.id, "io_error", format!("upload write failed: {e}"));
    }
    ExecutorResult::ok(
        &cmd.id,
        json!({
            "action": "upload",
            "path": rel_display(&path, workdir),
            "bytes": bytes.len(),
            "size": bytes.len(),
            "sha256": SnapshotStore::sha256_hex(&bytes),
        }),
    )
}

fn op_mkdir(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let raw = match req_path(cmd, "path") { Ok(p) => p, Err(e) => return e };
    let path = resolve_path(workdir, raw);
    if path.parent().is_none() { return ExecutorResult::err_typed(&cmd.id, "ValueError", "cannot mutate filesystem root"); }
    if path.exists() { return ExecutorResult::err_typed(&cmd.id, "FileExistsError", "directory already exists"); }
    if !path.parent().is_some_and(Path::is_dir) { return ExecutorResult::err_typed(&cmd.id, "FileNotFoundError", "parent directory does not exist"); }
    match fs::create_dir(&path) {
        Ok(()) => ExecutorResult::ok(&cmd.id, json!({ "action": "mkdir", "path": rel_display(&path, workdir), "created": true })),
        Err(e) => ExecutorResult::err(&cmd.id, "io_error", format!("mkdir failed: {e}")),
    }
}

fn op_delete(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let raw = match req_path(cmd, "path") { Ok(p) => p, Err(e) => return e };
    let recursive = cmd.args.get("recursive").and_then(Value::as_bool).unwrap_or(false);
    let path = resolve_path(workdir, raw);
    if path.parent().is_none() { return ExecutorResult::err_typed(&cmd.id, "ValueError", "cannot mutate filesystem root"); }
    let meta = match fs::symlink_metadata(&path) {
        Ok(m) => m,
        Err(e) => return ExecutorResult::err_typed(&cmd.id, "FileNotFoundError", format!("delete failed: {e}")),
    };
    let rel = rel_display(&path, workdir);
    let is_dir = meta.file_type().is_dir();
    let target = if is_dir { fs::canonicalize(&path).unwrap_or_else(|_| path.clone()) } else { path.clone() };
    let res = if is_dir {
        if recursive { fs::remove_dir_all(&target) } else { fs::remove_dir(&target) }
    } else {
        fs::remove_file(&path)
    };
    match res {
        Ok(()) => ExecutorResult::ok(&cmd.id, json!({ "action": "delete", "path": rel, "deleted": if meta.file_type().is_symlink() { "link" } else if is_dir { "directory" } else { "file" } })),
        Err(e) => ExecutorResult::err(&cmd.id, "io_error", format!("delete failed: {e}")),
    }
}

fn check_dest(cmd: &ExecutorCommand, src: &Path, dst: &Path) -> Option<ExecutorResult> {
    if src.parent().is_none() || dst.parent().is_none() {
        return Some(ExecutorResult::err_typed(&cmd.id, "ValueError", "cannot mutate filesystem root"));
    }
    let src_c = fs::canonicalize(src).unwrap_or_else(|_| src.to_path_buf());
    let dst_c = fs::canonicalize(dst).unwrap_or_else(|_| dst.to_path_buf());
    if src == dst || src_c == dst_c {
        return Some(ExecutorResult::err_typed(&cmd.id, "ValueError", "Destination must be different from source"));
    }
    if fs::symlink_metadata(dst).is_ok() {
        return Some(ExecutorResult::err_typed(&cmd.id, "FileExistsError", "destination already exists"));
    }
    if !dst.parent().is_some_and(Path::is_dir) {
        return Some(ExecutorResult::err_typed(&cmd.id, "NotADirectoryError", "destination parent does not exist"));
    }
    let dst_parent_c = dst.parent().and_then(|p| fs::canonicalize(p).ok());
    if let Some(dp) = dst_parent_c {
        if dp == src_c || dp.starts_with(&src_c) {
            return Some(ExecutorResult::err_typed(&cmd.id, "ValueError", "cannot copy or move a directory inside itself"));
        }
    }
    None
}

fn op_copy(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let src_raw = match req_path(cmd, "path") { Ok(p) => p, Err(e) => return e };
    let dst_raw = match req_path(cmd, "destination") { Ok(p) => p, Err(e) => return e };
    let src = resolve_path(workdir, src_raw);
    let dst = resolve_path(workdir, dst_raw);
    if let Some(err) = check_dest(cmd, &src, &dst) { return err; }
    let meta = match fs::symlink_metadata(&src) {
        Ok(m) => m,
        Err(e) => return ExecutorResult::err_typed(&cmd.id, "FileNotFoundError", format!("copy failed: {e}")),
    };
    let kind = if meta.file_type().is_dir() { "directory" } else { "file" };
    let res = if meta.file_type().is_dir() {
        copy_dir_recursive(&src, &dst)
    } else if meta.file_type().is_symlink() {
        copy_symlink(&src, &dst)
    } else {
        fs::copy(&src, &dst).map(|_| ())
    };
    match res {
        Ok(()) => ExecutorResult::ok(&cmd.id, json!({ "action": "copy", "source": rel_display(&src, workdir), "destination": rel_display(&dst, workdir), "type": kind })),
        Err(e) => ExecutorResult::err(&cmd.id, "io_error", format!("copy failed: {e}")),
    }
}

fn op_move(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let src_raw = match req_path(cmd, "path") { Ok(p) => p, Err(e) => return e };
    let dst_raw = match req_path(cmd, "destination") { Ok(p) => p, Err(e) => return e };
    let src = resolve_path(workdir, src_raw);
    let dst = resolve_path(workdir, dst_raw);
    if let Some(err) = check_dest(cmd, &src, &dst) { return err; }
    let src_rel = rel_display(&src, workdir);
    let kind = if fs::symlink_metadata(&src).map(|m| m.file_type().is_dir()).unwrap_or(false) { "directory" } else { "file" };
    match fs::rename(&src, &dst) {
        Ok(()) => ExecutorResult::ok(&cmd.id, json!({ "action": "move", "source": src_rel, "destination": rel_display(&dst, workdir), "type": kind })),
        Err(e) => ExecutorResult::err(&cmd.id, "io_error", format!("move failed: {e}")),
    }
}

fn op_rename(cmd: &ExecutorCommand, workdir: &Path) -> ExecutorResult {
    let raw = match req_path(cmd, "path") { Ok(p) => p, Err(e) => return e };
    let new_name = match req_path(cmd, "name") { Ok(n) => n.trim(), Err(e) => return e };
    if new_name.is_empty() || new_name == "." || new_name == ".." || new_name.contains('/') || new_name.contains('\\') {
        return ExecutorResult::err_typed(&cmd.id, "ValueError", "Rename target must be one file name");
    }
    let src = resolve_path(workdir, raw);
    let Some(parent) = src.parent() else { return ExecutorResult::err_typed(&cmd.id, "ValueError", "cannot rename root path"); };
    let dst = parent.join(new_name);
    if let Some(err) = check_dest(cmd, &src, &dst) { return err; }
    let src_rel = rel_display(&src, workdir);
    let kind = if fs::symlink_metadata(&src).map(|m| m.file_type().is_dir()).unwrap_or(false) { "directory" } else { "file" };
    match fs::rename(&src, &dst) {
        Ok(()) => ExecutorResult::ok(&cmd.id, json!({ "action": "rename", "source": src_rel, "destination": rel_display(&dst, workdir), "type": kind })),
        Err(e) => ExecutorResult::err(&cmd.id, "io_error", format!("rename failed: {e}")),
    }
}
