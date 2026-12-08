//! Cross-platform native interactive PTY persistent-shell manager.

use std::collections::{HashMap, VecDeque};
use std::io::{Read, Write};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

use portable_pty::{native_pty_system, Child, CommandBuilder, MasterPty, PtySize};
use serde_json::{json, Value};

use crate::protocol::ShellInventorySummary;

const DEFAULT_PTY_ROWS: u16 = 24;
const DEFAULT_PTY_COLS: u16 = 80;
const MAX_PTY_BUFFER_BYTES: usize = 256 * 1024;

pub struct StartShellSpec {
    pub shell_id: String,
    pub session_id: String,
    pub command: String,
    pub cwd: PathBuf,
    pub rows: Option<u16>,
    pub cols: Option<u16>,
    pub env: HashMap<String, String>,
}

struct PtyShell {
    shell_id: String,
    session_id: String,
    rows: u16,
    cols: u16,
    started_at: f64,
    master: Box<dyn MasterPty + Send>,
    writer: Box<dyn Write + Send>,
    child: Box<dyn Child + Send + Sync>,
    output: Arc<Mutex<VecDeque<u8>>>,
}

impl PtyShell {
    fn is_alive(&mut self) -> bool {
        matches!(self.child.try_wait(), Ok(None))
    }

    fn read_tail_lines(&self, max_lines: usize) -> String {
        let bytes: Vec<u8> = match self.output.lock() {
            Ok(buf) => buf.iter().copied().collect(),
            Err(_) => Vec::new(),
        };
        let text = String::from_utf8_lossy(&bytes);
        let lines: Vec<&str> = text.lines().collect();
        let start = lines.len().saturating_sub(max_lines);
        lines[start..].join("\n")
    }
}

type ShellHandle = Arc<Mutex<PtyShell>>;
type ShellMap = HashMap<String, ShellHandle>;

#[derive(Clone, Default)]
pub struct ShellManager {
    shells: Arc<Mutex<ShellMap>>,
}

fn now_unix_s() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

impl ShellManager {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn has_active_shells_for_session(&self, session_id: &str) -> bool {
        let handles: Vec<ShellHandle> = match self.shells.lock() {
            Ok(guard) => guard.values().cloned().collect(),
            Err(_) => return false,
        };
        for handle in handles {
            if let Ok(mut shell) = handle.lock() {
                if shell.session_id == session_id && shell.is_alive() {
                    return true;
                }
            }
        }
        false
    }

    pub fn inventory(&self) -> Vec<ShellInventorySummary> {
        let handles: Vec<ShellHandle> = match self.shells.lock() {
            Ok(guard) => guard.values().cloned().collect(),
            Err(_) => return Vec::new(),
        };
        let mut items = Vec::new();
        for handle in handles {
            if let Ok(shell) = handle.lock() {
                items.push(ShellInventorySummary {
                    shell_id: shell.shell_id.clone(),
                    session_id: shell.session_id.clone(),
                });
            }
        }
        items.sort_by(|a, b| a.shell_id.cmp(&b.shell_id));
        items
    }

    pub fn start_shell(&self, spec: StartShellSpec) -> Result<Value, String> {
        let StartShellSpec {
            shell_id,
            session_id,
            command,
            cwd,
            rows,
            cols,
            env,
        } = spec;

        {
            let guard = self
                .shells
                .lock()
                .map_err(|_| "shell registry lock poisoned".to_string())?;
            if guard.contains_key(&shell_id) {
                return Err(format!("shell already exists: {shell_id}"));
            }
        }

        if self
            .shells
            .lock()
            .map_err(|_| "shell registry lock poisoned".to_string())?
            .contains_key(&shell_id)
        {
            return Err(format!("persistent shell already exists: {shell_id}"));
        }
        let rows = rows.unwrap_or(DEFAULT_PTY_ROWS).clamp(3, 500);
        let cols = cols.unwrap_or(DEFAULT_PTY_COLS).clamp(20, 1600);
        let pty_system = native_pty_system();
        let pair = pty_system
            .openpty(PtySize {
                rows,
                cols,
                pixel_width: 0,
                pixel_height: 0,
            })
            .map_err(|err| format!("failed to open PTY: {err}"))?;

        let mut cmd = if cfg!(windows) {
            let mut c = CommandBuilder::new("cmd");
            c.args(["/C", &command]);
            c
        } else {
            let mut c = CommandBuilder::new("bash");
            c.args(["-lc", &command]);
            c
        };
        cmd.cwd(&cwd);
        for (k, v) in env {
            cmd.env(k, v);
        }

        let child = pair
            .slave
            .spawn_command(cmd)
            .map_err(|err| format!("failed to spawn PTY command: {err}"))?;
        drop(pair.slave);

        let mut reader = pair
            .master
            .try_clone_reader()
            .map_err(|err| format!("failed to clone PTY reader: {err}"))?;
        #[allow(unused_mut)] let mut writer = pair
            .master
            .take_writer()
            .map_err(|err| format!("failed to take PTY writer: {err}"))?;
        #[cfg(windows)]
        { let _ = writer.write_all(b"\x1b[1;1R").and_then(|_| writer.flush()); }

        let output = Arc::new(Mutex::new(VecDeque::<u8>::new()));
        let reader_buf = Arc::clone(&output);
        std::thread::spawn(move || {
            let mut chunk = [0u8; 4096];
            loop {
                match reader.read(&mut chunk) {
                    Ok(0) => break,
                    Ok(n) => {
                        if let Ok(mut buf) = reader_buf.lock() {
                            for &b in &chunk[..n] {
                                if buf.len() >= MAX_PTY_BUFFER_BYTES {
                                    buf.pop_front();
                                }
                                buf.push_back(b);
                            }
                        }
                    }
                    Err(_) => break,
                }
            }
        });

        let started_at = now_unix_s();
        let shell = PtyShell {
            shell_id: shell_id.clone(),
            session_id: session_id.clone(),
            rows,
            cols,
            started_at,
            master: pair.master,
            writer,
            child,
            output,
        };

        self.shells
            .lock()
            .map_err(|_| "shell registry lock poisoned".to_string())?
            .insert(shell_id.clone(), Arc::new(Mutex::new(shell)));

        Ok(json!({
            "shell_id": shell_id,
            "session_id": session_id,
            "rows": rows,
            "cols": cols,
            "started_at": started_at,
        }))
    }

    pub fn has_shell(&self, shell_id: &str) -> bool {
        self.shells
            .lock()
            .map(|guard| guard.contains_key(shell_id))
            .unwrap_or(false)
    }

    pub fn lookup_shell(&self, session_id: &str, shell_id: &str) -> Value {
        let present = self
            .shells
            .lock()
            .ok()
            .and_then(|guard| guard.get(shell_id).cloned())
            .and_then(|handle| handle.lock().ok().map(|s| s.session_id == session_id))
            .unwrap_or(false);
        json!({
            "shell_id": shell_id,
            "session_id": session_id,
            "present": present,
        })
    }

    pub fn list_shells(&self, session_id: &str) -> Value {
        let handles: Vec<ShellHandle> = self
            .shells
            .lock()
            .map(|guard| guard.values().cloned().collect())
            .unwrap_or_default();
        let mut items = Vec::new();
        for handle in handles {
            if let Ok(mut shell) = handle.lock() {
                if shell.session_id == session_id {
                    let alive = shell.is_alive();
                    items.push(json!({
                        "shell_id": shell.shell_id,
                        "session_id": shell.session_id,
                        "alive": alive,
                        "rows": shell.rows,
                        "cols": shell.cols,
                        "started_at": shell.started_at,
                    }));
                }
            }
        }
        items.sort_by(|a, b| a["shell_id"].as_str().cmp(&b["shell_id"].as_str()));
        json!({ "shells": items })
    }

    fn get_owned(
        &self,
        session_id: &str,
        shell_id: &str,
    ) -> Result<ShellHandle, String> {
        let handle = self
            .shells
            .lock()
            .map_err(|_| "shell registry lock poisoned".to_string())?
            .get(shell_id)
            .cloned()
            .ok_or_else(|| format!("persistent shell not found: {shell_id}"))?;
        let owner_ok = handle
            .lock()
            .map(|s| s.session_id == session_id)
            .unwrap_or(false);
        if !owner_ok {
            return Err(format!(
                "shell {shell_id} does not belong to session {session_id}"
            ));
        }
        Ok(handle)
    }

    pub fn send_input(
        &self,
        session_id: &str,
        shell_id: &str,
        input_text: &str,
        enter: bool,
    ) -> Result<Value, String> {
        let handle = self.get_owned(session_id, shell_id)?;
        let mut shell = handle
            .lock()
            .map_err(|_| "shell lock poisoned".to_string())?;
        shell
            .writer
            .write_all(input_text.as_bytes())
            .map_err(|err| format!("failed to write PTY input: {err}"))?;
        if enter {
            shell
                .writer
                .write_all(b"\r")
                .map_err(|err| format!("failed to write PTY newline: {err}"))?;
        }
        shell
            .writer
            .flush()
            .map_err(|err| format!("failed to flush PTY input: {err}"))?;
        let written = input_text.len() + usize::from(enter);
        Ok(json!({
            "shell_id": shell.shell_id,
            "session_id": shell.session_id,
            "sent_bytes": written,
            "bytes_written": written,
            "enter": enter,
        }))
    }

    pub fn read_output(
        &self,
        session_id: &str,
        shell_id: &str,
        lines: usize,
    ) -> Result<Value, String> {
        let handle = self.get_owned(session_id, shell_id)?;
        let mut shell = handle
            .lock()
            .map_err(|_| "shell lock poisoned".to_string())?;
        let alive = shell.is_alive();
        let output = shell.read_tail_lines(lines);
        Ok(json!({
            "shell_id": shell.shell_id,
            "session_id": shell.session_id,
            "alive": alive,
            "output": output,
        }))
    }

    pub fn resize_shell(
        &self,
        session_id: &str,
        shell_id: &str,
        rows: u16,
        cols: u16,
    ) -> Result<Value, String> {
        let rows = rows.clamp(3, 500);
        let cols = cols.clamp(20, 1600);
        let handle = self.get_owned(session_id, shell_id)?;
        let mut shell = handle
            .lock()
            .map_err(|_| "shell lock poisoned".to_string())?;
        shell
            .master
            .resize(PtySize {
                rows,
                cols,
                pixel_width: 0,
                pixel_height: 0,
            })
            .map_err(|err| format!("failed to resize PTY: {err}"))?;
        shell.rows = rows;
        shell.cols = cols;
        Ok(json!({
            "shell_id": shell.shell_id,
            "session_id": shell.session_id,
            "rows": rows,
            "cols": cols,
            "resized": true,
            "backend": "pty",
        }))
    }


    pub fn write_raw_by_id(&self, shell_id: &str, data: &[u8]) -> Result<usize, String> {
        let handle = self
            .shells
            .lock()
            .ok()
            .and_then(|g| g.get(shell_id).cloned())
            .ok_or_else(|| format!("unknown shell_id: {shell_id}"))?;
        let mut shell = handle
            .lock()
            .map_err(|_| "shell lock poisoned".to_string())?;
        shell
            .writer
            .write_all(data)
            .map_err(|err| format!("failed to write PTY bytes: {err}"))?;
        shell
            .writer
            .flush()
            .map_err(|err| format!("failed to flush PTY bytes: {err}"))?;
        Ok(data.len())
    }

    pub fn read_raw_since(
        &self,
        shell_id: &str,
        cursor: usize,
        max_bytes: usize,
    ) -> Result<(Vec<u8>, usize, bool), String> {
        let handle = self
            .shells
            .lock()
            .ok()
            .and_then(|g| g.get(shell_id).cloned())
            .ok_or_else(|| format!("unknown shell_id: {shell_id}"))?;
        let mut shell = handle
            .lock()
            .map_err(|_| "shell lock poisoned".to_string())?;
        let alive = shell.is_alive();
        let buf = shell
            .output
            .lock()
            .map_err(|_| "output lock poisoned".to_string())?;
        let start = cursor.min(buf.len());
        let end = (start + max_bytes).min(buf.len());
        let slice: Vec<u8> = buf.range(start..end).copied().collect();
        Ok((slice, end, alive))
    }

    pub fn resize_by_id(
        &self,
        shell_id: &str,
        rows: u16,
        cols: u16,
    ) -> Result<(u16, u16), String> {
        let rows = rows.clamp(3, 500);
        let cols = cols.clamp(20, 1600);
        let handle = self
            .shells
            .lock()
            .ok()
            .and_then(|g| g.get(shell_id).cloned())
            .ok_or_else(|| format!("unknown shell_id: {shell_id}"))?;
        let mut shell = handle
            .lock()
            .map_err(|_| "shell lock poisoned".to_string())?;
        shell
            .master
            .resize(PtySize {
                rows,
                cols,
                pixel_width: 0,
                pixel_height: 0,
            })
            .map_err(|err| format!("failed to resize PTY: {err}"))?;
        shell.rows = rows;
        shell.cols = cols;
        Ok((rows, cols))
    }

    pub fn kill_shell(
        &self,
        session_id: &str,
        shell_id: &str,
    ) -> Result<Value, String> {
        let handle = self.get_owned(session_id, shell_id)?;
        if let Ok(mut shell) = handle.lock() {
            let _ = shell.child.kill();
            let _ = shell.child.wait();
        }
        if let Ok(mut guard) = self.shells.lock() {
            guard.remove(shell_id);
        }
        Ok(json!({
            "shell_id": shell_id,
            "session_id": session_id,
            "killed": true,
        }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;
    use tempfile::tempdir;

    #[test]
    fn pty_shell_start_input_output_resize_and_kill() {
        let dir = tempdir().expect("tempdir");
        let mgr = ShellManager::new();
        let sid = "sess_1234567890123456789012";
        let shid = "sh_test_pty_1";

        let cmd = if cfg!(windows) {
            "cmd".to_string()
        } else {
            "cat".to_string()
        };
        mgr.start_shell(StartShellSpec {
            shell_id: shid.into(),
            session_id: sid.into(),
            command: cmd,
            cwd: dir.path().to_path_buf(),
            rows: Some(24),
            cols: Some(80),
            env: HashMap::new(),
        })
        .expect("start pty");

        assert!(mgr.has_active_shells_for_session(sid));
        assert_eq!(mgr.lookup_shell(sid, shid)["present"], true);

        mgr.send_input(sid, shid, if cfg!(windows) { "echo pty-hello-world" } else { "pty-hello-world" }, true)
            .expect("send input");

        let mut captured = String::new();
        for _ in 0..160 {
            let out = mgr.read_output(sid, shid, 50).expect("read output");
            captured = out["output"].as_str().unwrap_or("").to_string();
            if captured.contains("pty-hello-world") {
                break;
            }
            std::thread::sleep(Duration::from_millis(25));
        }
        assert!(
            captured.contains("pty-hello-world"),
            "expected pty output to contain marker, got: {captured:?}"
        );

        let resized = mgr.resize_shell(sid, shid, 40, 120).expect("resize");
        assert_eq!(resized["rows"], 40);
        assert_eq!(resized["cols"], 120);

        let killed = mgr.kill_shell(sid, shid).expect("kill");
        assert_eq!(killed["killed"], true);
        assert_eq!(mgr.lookup_shell(sid, shid)["present"], false);
    }
}
