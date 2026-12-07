//! L1 durable disk-backed result outbox for reliable Control ACK delivery.

use std::fs;
use std::path::PathBuf;

use crate::protocol::ExecutorResult;

const MAX_OUTBOX_FILES: usize = 256;

#[derive(Debug, Clone)]
pub struct ResultOutbox {
    dir: PathBuf,
}

impl ResultOutbox {
    pub fn new(dir: PathBuf) -> Self {
        let _ = fs::create_dir_all(&dir);
        Self { dir }
    }

    pub fn default_dir() -> PathBuf {
        if let Ok(base) = std::env::var("WORKGATE_RUST_STATE_DIR") {
            if !base.trim().is_empty() {
                return PathBuf::from(base).join("outbox");
            }
        }
        let home = std::env::var_os("HOME")
            .or_else(|| std::env::var_os("USERPROFILE"))
            .map(PathBuf::from)
            .unwrap_or_else(std::env::temp_dir);
        home.join(".local/state/workgate/rust-outbox")
    }

    fn entry_path(&self, command_id: &str) -> PathBuf {
        let safe: String = command_id
            .chars()
            .map(|c| if c.is_ascii_alphanumeric() || c == '_' || c == '-' { c } else { '_' })
            .collect();
        self.dir.join(format!("{safe}.json"))
    }

    pub fn enqueue(&self, result: &ExecutorResult) -> Result<(), String> {
        let _ = fs::create_dir_all(&self.dir);
        self.prune_if_needed();
        let target = self.entry_path(&result.id);
        let tmp = target.with_extension("json.tmp");
        let bytes = serde_json::to_vec(result)
            .map_err(|e| format!("failed to serialize outbox result: {e}"))?;
        fs::write(&tmp, &bytes).map_err(|e| format!("outbox write failed: {e}"))?;
        fs::rename(&tmp, &target).map_err(|e| format!("outbox rename failed: {e}"))?;
        Ok(())
    }

    pub fn ack(&self, command_id: &str) {
        let _ = fs::remove_file(self.entry_path(command_id));
    }

    pub fn pending(&self) -> Vec<ExecutorResult> {
        let Ok(entries) = fs::read_dir(&self.dir) else {
            return Vec::new();
        };
        let mut files: Vec<PathBuf> = entries
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.extension().and_then(|s| s.to_str()) == Some("json"))
            .collect();
        files.sort();
        let mut out = Vec::new();
        for p in files {
            if let Ok(raw) = fs::read(&p) {
                if let Ok(res) = serde_json::from_slice::<ExecutorResult>(&raw) {
                    out.push(res);
                }
            }
        }
        out
    }

    fn prune_if_needed(&self) {
        let Ok(entries) = fs::read_dir(&self.dir) else {
            return;
        };
        let mut files: Vec<PathBuf> = entries
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.extension().and_then(|s| s.to_str()) == Some("json"))
            .collect();
        if files.len() < MAX_OUTBOX_FILES {
            return;
        }
        files.sort();
        let drop_count = files.len() + 1 - MAX_OUTBOX_FILES;
        for p in files.into_iter().take(drop_count) {
            let _ = fs::remove_file(p);
        }
    }
}
