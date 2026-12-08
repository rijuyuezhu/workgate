//! Native chunked file-transfer primitives with SHA-256 verification.

use std::collections::HashMap;
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use base64::engine::general_purpose::STANDARD as BASE64;
use base64::Engine;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

const DEFAULT_CHUNK_BYTES: usize = 1024 * 1024;
const MAX_CHUNK_BYTES: usize = 4 * 1024 * 1024;

struct PendingWrite {
    destination: PathBuf,
    temp_path: PathBuf,
    overwrite: bool,
}

#[derive(Clone, Default)]
pub struct TransferManager {
    writes: Arc<Mutex<HashMap<String, PendingWrite>>>,
}

fn sha256_file_hex(path: &Path) -> Result<String, String> {
    let mut file = File::open(path)
        .map_err(|err| format!("failed to open {} for hashing: {err}", path.display()))?;
    let mut hasher = Sha256::new();
    let mut buf = [0u8; 64 * 1024];
    loop {
        let n = file
            .read(&mut buf)
            .map_err(|err| format!("failed to hash {}: {err}", path.display()))?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    let digest = hasher.finalize();
    let mut hex = String::with_capacity(digest.len() * 2);
    for b in digest {
        use std::fmt::Write as _;
        let _ = write!(hex, "{b:02x}");
    }
    Ok(hex)
}

fn sanitize_id(id: &str) -> String {
    id.chars()
        .map(|c| if c.is_ascii_alphanumeric() || c == '-' || c == '_' { c } else { '_' })
        .collect()
}

impl TransferManager {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn stat(&self, path: &Path) -> Result<Value, String> {
        let meta = match fs::symlink_metadata(path) {
            Ok(m) => m,
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
                return Ok(json!({
                    "exists": false,
                    "path": path.to_string_lossy(),
                }));
            }
            Err(err) => {
                return Err(format!("failed to stat {}: {err}", path.display()));
            }
        };
        let ft = meta.file_type();
        let kind = if ft.is_symlink() {
            "symlink"
        } else if ft.is_dir() {
            "dir"
        } else {
            "file"
        };
        let sha256 = if kind == "file" {
            Some(sha256_file_hex(path)?)
        } else {
            None
        };
        let entry_type = kind;
        let modified = meta
            .modified()
            .ok()
            .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
            .map(|d| d.as_secs_f64())
            .unwrap_or(0.0);
        Ok(json!({
            "exists": true,
            "path": path.to_string_lossy(),
            "kind": kind,
            "type": entry_type,
            "size": meta.len(),
            "modified": modified,
            "sha256": sha256,
        }))
    }

    pub fn read_chunk(
        &self,
        path: &Path,
        offset: u64,
        length: Option<usize>,
    ) -> Result<Value, String> {
        let chunk_len = length
            .unwrap_or(DEFAULT_CHUNK_BYTES)
            .clamp(1, MAX_CHUNK_BYTES);
        let mut file = File::open(path)
            .map_err(|err| format!("failed to open {}: {err}", path.display()))?;
        let total_size = file
            .metadata()
            .map_err(|err| format!("failed to stat {}: {err}", path.display()))?
            .len();
        file.seek(SeekFrom::Start(offset))
            .map_err(|err| format!("failed to seek {}: {err}", path.display()))?;
        let mut buf = vec![0u8; chunk_len];
        let n = file
            .read(&mut buf)
            .map_err(|err| format!("failed to read {}: {err}", path.display()))?;
        buf.truncate(n);
        let eof = offset.saturating_add(n as u64) >= total_size;
        let digest = Sha256::digest(&buf);
        let mut chunk_sha256 = String::with_capacity(digest.len() * 2);
        for b in digest {
            use std::fmt::Write as _;
            let _ = write!(chunk_sha256, "{b:02x}");
        }
        Ok(json!({
            "path": path.to_string_lossy(),
            "offset": offset,
            "bytes": n,
            "bytes_read": n,
            "size": total_size,
            "total_size": total_size,
            "eof": eof,
            "sha256": chunk_sha256,
            "data_b64": BASE64.encode(&buf),
        }))
    }

    pub fn begin_write(
        &self,
        transfer_id: String,
        destination: PathBuf,
        overwrite: bool,
    ) -> Result<Value, String> {
        if !overwrite && destination.exists() {
            return Err(format!(
                "destination already exists: {}",
                destination.display()
            ));
        }
        let parent = destination
            .parent()
            .ok_or_else(|| "destination has no parent directory".to_string())?;
        fs::create_dir_all(parent)
            .map_err(|err| format!("failed to create parent dir: {err}"))?;

        let safe_id = sanitize_id(&transfer_id);
        let file_name = destination
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_else(|| "transfer".to_string());
        let temp_path = parent.join(format!(".{file_name}.{safe_id}.wgpart"));

        OpenOptions::new()
            .create(true)
            .truncate(true)
            .write(true)
            .open(&temp_path)
            .map_err(|err| {
                format!("failed to create staging file {}: {err}", temp_path.display())
            })?;

        self.writes
            .lock()
            .map_err(|_| "transfer lock poisoned".to_string())?
            .insert(
                transfer_id.clone(),
                PendingWrite {
                    destination: destination.clone(),
                    temp_path: temp_path.clone(),
                    overwrite,
                },
            );

        Ok(json!({
            "transfer_id": transfer_id,
            "path": destination.to_string_lossy(),
            "destination": destination.to_string_lossy(),
            "temp_path": temp_path.to_string_lossy(),
        }))
    }

    pub fn write_chunk(
        &self,
        transfer_id: &str,
        offset: u64,
        data_b64: &str,
    ) -> Result<Value, String> {
        let temp_path = {
            let guard = self
                .writes
                .lock()
                .map_err(|_| "transfer lock poisoned".to_string())?;
            guard
                .get(transfer_id)
                .map(|p| p.temp_path.clone())
                .ok_or_else(|| format!("unknown transfer_id: {transfer_id}"))?
        };
        let bytes = BASE64
            .decode(data_b64)
            .map_err(|err| format!("invalid base64 chunk: {err}"))?;
        let mut file = OpenOptions::new()
            .write(true)
            .open(&temp_path)
            .map_err(|err| {
                format!("failed to open staging file {}: {err}", temp_path.display())
            })?;
        file.seek(SeekFrom::Start(offset))
            .map_err(|err| format!("failed to seek staging file: {err}"))?;
        file.write_all(&bytes)
            .map_err(|err| format!("failed to write chunk: {err}"))?;
        let mut hasher = Sha256::new();
        hasher.update(&bytes);
        let chunk_sha = format!("{:x}", hasher.finalize());
        Ok(json!({
            "transfer_id": transfer_id,
            "offset": offset,
            "bytes": bytes.len(),
            "bytes_written": bytes.len(),
            "sha256": chunk_sha,
        }))
    }

    pub fn finish_write(
        &self,
        transfer_id: &str,
        expected_sha256: Option<&str>,
    ) -> Result<Value, String> {
        let pending = self
            .writes
            .lock()
            .map_err(|_| "transfer lock poisoned".to_string())?
            .remove(transfer_id)
            .ok_or_else(|| format!("unknown transfer_id: {transfer_id}"))?;

        let actual_sha256 = sha256_file_hex(&pending.temp_path)?;
        if let Some(expected) = expected_sha256 {
            if !actual_sha256.eq_ignore_ascii_case(expected) {
                let _ = fs::remove_file(&pending.temp_path);
                return Err(format!(
                    "sha256 mismatch: expected {expected}, got {actual_sha256}"
                ));
            }
        }
        if !pending.overwrite && pending.destination.exists() {
            let _ = fs::remove_file(&pending.temp_path);
            return Err(format!(
                "destination already exists: {}",
                pending.destination.display()
            ));
        }
        let size = fs::metadata(&pending.temp_path)
            .map_err(|err| format!("failed to stat staging file: {err}"))?
            .len();
        fs::rename(&pending.temp_path, &pending.destination).map_err(|err| {
            let _ = fs::remove_file(&pending.temp_path);
            format!(
                "failed to commit transfer to {}: {err}",
                pending.destination.display()
            )
        })?;

        Ok(json!({
            "transfer_id": transfer_id,
            "completed": true,
            "path": pending.destination.to_string_lossy(),
            "bytes": size,
            "size": size,
            "sha256": actual_sha256,
        }))
    }

    pub fn abort_write(&self, transfer_id: &str) -> Result<Value, String> {
        let removed = self
            .writes
            .lock()
            .map_err(|_| "transfer lock poisoned".to_string())?
            .remove(transfer_id);
        let aborted = if let Some(pending) = removed {
            let _ = fs::remove_file(&pending.temp_path);
            true
        } else {
            false
        };
        Ok(json!({
            "transfer_id": transfer_id,
            "aborted": aborted,
        }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[test]
    fn chunked_transfer_round_trip_with_sha256_verification() {
        let dir = tempdir().expect("tempdir");
        let mgr = TransferManager::new();
        let src = dir.path().join("src.bin");
        let dst = dir.path().join("dst.bin");
        fs::write(&src, b"hello-chunked-transfer").expect("write src");

        let st = mgr.stat(&src).expect("stat");
        assert_eq!(st["exists"], true);
        assert_eq!(st["kind"], "file");
        let expected_sha = st["sha256"].as_str().expect("sha256").to_string();

        let c1 = mgr.read_chunk(&src, 0, Some(6)).expect("read chunk 1");
        assert_eq!(c1["bytes_read"], 6);
        assert_eq!(c1["eof"], false);

        let c2 = mgr.read_chunk(&src, 6, Some(64)).expect("read chunk 2");
        assert_eq!(c2["eof"], true);

        mgr.begin_write("tx_1".into(), dst.clone(), false)
            .expect("begin write");
        mgr.write_chunk("tx_1", 0, c1["data_b64"].as_str().unwrap())
            .expect("write c1");
        mgr.write_chunk("tx_1", 6, c2["data_b64"].as_str().unwrap())
            .expect("write c2");
        let done = mgr
            .finish_write("tx_1", Some(&expected_sha))
            .expect("finish write");
        assert_eq!(done["sha256"], expected_sha);
        assert_eq!(fs::read(&dst).unwrap(), b"hello-chunked-transfer");
    }
}
