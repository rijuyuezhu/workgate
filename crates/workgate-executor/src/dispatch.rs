//! Native Rust command dispatcher for Workgate executor protocol v1.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde_json::{json, Value};
use tokio::fs;
use tokio::process::Command;
use tokio::sync::RwLock;
use tokio::time::timeout;

use crate::protocol::{
    ExecutorCommand, ExecutorResult, SessionInventorySummary,
    SESSION_CHANGE_WORKDIR_OP, SESSION_CREATE_OP, SESSION_LOOKUP_OP,
    SESSION_TERMINATE_OP,
};

const DEFAULT_BASH_TIMEOUT_S: u64 = 60;
const DEFAULT_MAX_OUTPUT_BYTES: usize = 256 * 1024;
const DEFAULT_MAX_READ_BYTES: usize = 2 * 1024 * 1024;

#[derive(Debug, Clone)]
struct SessionEntry {
    session_id: String,
    workdir: PathBuf,
    last_active_at: f64,
}

#[derive(Clone)]
pub struct Dispatcher {
    default_workdir: PathBuf,
    sessions: Arc<RwLock<HashMap<String, SessionEntry>>>,
}

fn now_unix_s() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn resolve_path(base: &Path, raw: &str) -> PathBuf {
    let p = Path::new(raw);
    if p.is_absolute() {
        p.to_path_buf()
    } else {
        base.join(p)
    }
}

fn truncate_utf8(bytes: &[u8], limit: usize) -> (String, bool) {
    if bytes.len() <= limit {
        return (String::from_utf8_lossy(bytes).into_owned(), false);
    }
    let slice = &bytes[..limit];
    (String::from_utf8_lossy(slice).into_owned(), true)
}

impl Dispatcher {
    pub fn new(default_workdir: PathBuf) -> Self {
        Self {
            default_workdir,
            sessions: Arc::new(RwLock::new(HashMap::new())),
        }
    }

    pub fn default_workdir(&self) -> &Path {
        &self.default_workdir
    }

    pub async fn session_inventory(&self) -> Vec<SessionInventorySummary> {
        let guard = self.sessions.read().await;
        let mut items: Vec<SessionInventorySummary> = guard
            .values()
            .map(|entry| SessionInventorySummary {
                session_id: entry.session_id.clone(),
                workdir: entry.workdir.to_string_lossy().into_owned(),
                last_active_at: Some(entry.last_active_at),
                has_persistent_shells: false,
                has_active_jobs: false,
            })
            .collect();
        items.sort_by(|a, b| a.session_id.cmp(&b.session_id));
        items
    }

    async fn session_workdir(&self, session_id: Option<&str>) -> PathBuf {
        if let Some(sid) = session_id {
            let mut guard = self.sessions.write().await;
            if let Some(entry) = guard.get_mut(sid) {
                entry.last_active_at = now_unix_s();
                return entry.workdir.clone();
            }
        }
        self.default_workdir.clone()
    }

    pub async fn execute(&self, cmd: &ExecutorCommand) -> ExecutorResult {
        match cmd.op.as_str() {
            SESSION_CREATE_OP => self.handle_session_create(cmd).await,
            SESSION_LOOKUP_OP => self.handle_session_lookup(cmd).await,
            SESSION_CHANGE_WORKDIR_OP => {
                self.handle_session_change_workdir(cmd).await
            }
            SESSION_TERMINATE_OP => self.handle_session_terminate(cmd).await,
            "bash" => self.handle_bash(cmd).await,
            "read" => self.handle_read(cmd).await,
            "write_file" => self.handle_write_file(cmd).await,
            "list_files" => self.handle_list_files(cmd).await,
            other => ExecutorResult::err(
                &cmd.id,
                "unsupported_operation",
                format!(
                    "operation '{other}' is not implemented in rust-native executor Phase 9A"
                ),
            ),
        }
    }

    async fn handle_session_create(
        &self,
        cmd: &ExecutorCommand,
    ) -> ExecutorResult {
        let Some(session_id) = cmd
            .session_id
            .as_deref()
            .or_else(|| cmd.args.get("session_id").and_then(Value::as_str))
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "session.create requires session_id",
            );
        };

        let requested = cmd
            .args
            .get("workdir")
            .and_then(Value::as_str)
            .unwrap_or(".");
        let workdir = resolve_path(&self.default_workdir, requested);
        let canonical = fs::canonicalize(&workdir).await.unwrap_or(workdir);
        if !canonical.is_dir() {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_workdir",
                format!("workdir is not a directory: {}", canonical.display()),
            );
        }

        let now = now_unix_s();
        let entry = SessionEntry {
            session_id: session_id.to_string(),
            workdir: canonical.clone(),
            last_active_at: now,
        };
        self.sessions
            .write()
            .await
            .insert(session_id.to_string(), entry);

        ExecutorResult::ok(
            &cmd.id,
            json!({
                "session_id": session_id,
                "workdir": canonical.to_string_lossy(),
                "last_active_at": now,
            }),
        )
    }

    async fn handle_session_lookup(
        &self,
        cmd: &ExecutorCommand,
    ) -> ExecutorResult {
        let Some(session_id) = cmd
            .session_id
            .as_deref()
            .or_else(|| cmd.args.get("session_id").and_then(Value::as_str))
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "session.lookup requires session_id",
            );
        };
        let guard = self.sessions.read().await;
        match guard.get(session_id) {
            Some(entry) => ExecutorResult::ok(
                &cmd.id,
                json!({
                    "present": true,
                    "session_id": entry.session_id,
                    "workdir": entry.workdir.to_string_lossy(),
                    "last_active_at": entry.last_active_at,
                }),
            ),
            None => ExecutorResult::ok(
                &cmd.id,
                json!({
                    "present": false,
                    "session_id": session_id,
                }),
            ),
        }
    }

    async fn handle_session_change_workdir(
        &self,
        cmd: &ExecutorCommand,
    ) -> ExecutorResult {
        let Some(session_id) = cmd
            .session_id
            .as_deref()
            .or_else(|| cmd.args.get("session_id").and_then(Value::as_str))
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "session.change_workdir requires session_id",
            );
        };
        let Some(new_dir) = cmd.args.get("workdir").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "session.change_workdir requires workdir",
            );
        };

        let resolved = resolve_path(&self.default_workdir, new_dir);
        let canonical = fs::canonicalize(&resolved).await.unwrap_or(resolved);
        if !canonical.is_dir() {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_workdir",
                format!("workdir is not a directory: {}", canonical.display()),
            );
        }

        let mut guard = self.sessions.write().await;
        let Some(entry) = guard.get_mut(session_id) else {
            return ExecutorResult::err(
                &cmd.id,
                "session_not_found",
                format!("unknown session_id: {session_id}"),
            );
        };
        entry.workdir = canonical.clone();
        entry.last_active_at = now_unix_s();

        ExecutorResult::ok(
            &cmd.id,
            json!({
                "session_id": session_id,
                "workdir": canonical.to_string_lossy(),
                "last_active_at": entry.last_active_at,
            }),
        )
    }

    async fn handle_session_terminate(
        &self,
        cmd: &ExecutorCommand,
    ) -> ExecutorResult {
        let Some(session_id) = cmd
            .session_id
            .as_deref()
            .or_else(|| cmd.args.get("session_id").and_then(Value::as_str))
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "session.terminate requires session_id",
            );
        };
        let removed = self.sessions.write().await.remove(session_id).is_some();
        ExecutorResult::ok(
            &cmd.id,
            json!({
                "session_id": session_id,
                "terminated": removed,
            }),
        )
    }

    async fn handle_bash(&self, cmd: &ExecutorCommand) -> ExecutorResult {
        let Some(command_str) = cmd.args.get("command").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "bash requires string 'command'",
            );
        };

        let base = self.session_workdir(cmd.session_id.as_deref()).await;
        let cwd = match cmd.args.get("cwd").and_then(Value::as_str) {
            Some(c) if !c.is_empty() && c != "." => resolve_path(&base, c),
            _ => base,
        };
        let timeout_s = cmd
            .args
            .get("timeout_s")
            .and_then(Value::as_u64)
            .unwrap_or(DEFAULT_BASH_TIMEOUT_S)
            .max(1);
        let max_output = cmd
            .args
            .get("max_output_bytes")
            .and_then(Value::as_u64)
            .map(|n| n as usize)
            .unwrap_or(DEFAULT_MAX_OUTPUT_BYTES);

        let mut proc = if cfg!(windows) {
            let mut c = Command::new("cmd");
            c.args(["/C", command_str]);
            c
        } else {
            let mut c = Command::new("bash");
            c.args(["-lc", command_str]);
            c
        };
        proc.current_dir(&cwd);
        if let Some(env_obj) = cmd.args.get("env").and_then(Value::as_object) {
            for (k, v) in env_obj {
                if let Some(vs) = v.as_str() {
                    proc.env(k, vs);
                }
            }
        }

        let fut = proc.output();
        match timeout(Duration::from_secs(timeout_s), fut).await {
            Ok(Ok(output)) => {
                let (stdout, stdout_truncated) =
                    truncate_utf8(&output.stdout, max_output);
                let (stderr, stderr_truncated) =
                    truncate_utf8(&output.stderr, max_output);
                ExecutorResult::ok(
                    &cmd.id,
                    json!({
                        "exit_code": output.status.code().unwrap_or(-1),
                        "stdout": stdout,
                        "stderr": stderr,
                        "truncated": stdout_truncated || stderr_truncated,
                        "timed_out": false,
                    }),
                )
            }
            Ok(Err(err)) => ExecutorResult::err(
                &cmd.id,
                "execution_failed",
                format!("failed to spawn command: {err}"),
            ),
            Err(_) => ExecutorResult::ok(
                &cmd.id,
                json!({
                    "exit_code": -1,
                    "stdout": "",
                    "stderr": format!("command timed out after {timeout_s}s"),
                    "truncated": false,
                    "timed_out": true,
                }),
            ),
        }
    }

    async fn handle_read(&self, cmd: &ExecutorCommand) -> ExecutorResult {
        let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "read requires string 'path'",
            );
        };
        let base = self.session_workdir(cmd.session_id.as_deref()).await;
        let path = resolve_path(&base, raw_path);
        match fs::read(&path).await {
            Ok(bytes) => {
                let (content, truncated) =
                    truncate_utf8(&bytes, DEFAULT_MAX_READ_BYTES);
                ExecutorResult::ok(
                    &cmd.id,
                    json!({
                        "path": path.to_string_lossy(),
                        "content": content,
                        "bytes": bytes.len(),
                        "truncated": truncated,
                    }),
                )
            }
            Err(err) => ExecutorResult::err(
                &cmd.id,
                "io_error",
                format!("failed to read {}: {err}", path.display()),
            ),
        }
    }

    async fn handle_write_file(&self, cmd: &ExecutorCommand) -> ExecutorResult {
        let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "write_file requires string 'path'",
            );
        };
        let Some(content) = cmd.args.get("content").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "write_file requires string 'content'",
            );
        };
        let overwrite = cmd
            .args
            .get("overwrite")
            .and_then(Value::as_bool)
            .unwrap_or(true);
        let base = self.session_workdir(cmd.session_id.as_deref()).await;
        let path = resolve_path(&base, raw_path);
        if !overwrite && path.exists() {
            return ExecutorResult::err(
                &cmd.id,
                "already_exists",
                format!("file already exists: {}", path.display()),
            );
        }
        if let Some(parent) = path.parent() {
            if let Err(err) = fs::create_dir_all(parent).await {
                return ExecutorResult::err(
                    &cmd.id,
                    "io_error",
                    format!("failed to create parent directory: {err}"),
                );
            }
        }
        match fs::write(&path, content.as_bytes()).await {
            Ok(()) => ExecutorResult::ok(
                &cmd.id,
                json!({
                    "path": path.to_string_lossy(),
                    "bytes": content.len(),
                }),
            ),
            Err(err) => ExecutorResult::err(
                &cmd.id,
                "io_error",
                format!("failed to write {}: {err}", path.display()),
            ),
        }
    }

    async fn handle_list_files(&self, cmd: &ExecutorCommand) -> ExecutorResult {
        let raw_path = cmd.args.get("path").and_then(Value::as_str).unwrap_or(".");
        let base = self.session_workdir(cmd.session_id.as_deref()).await;
        let path = resolve_path(&base, raw_path);
        let mut reader = match fs::read_dir(&path).await {
            Ok(r) => r,
            Err(err) => {
                return ExecutorResult::err(
                    &cmd.id,
                    "io_error",
                    format!("failed to list {}: {err}", path.display()),
                );
            }
        };
        let mut entries: Vec<Value> = Vec::new();
        while let Ok(Some(entry)) = reader.next_entry().await {
            let file_type = entry.file_type().await.ok();
            let kind = match file_type {
                Some(ft) if ft.is_dir() => "dir",
                Some(ft) if ft.is_symlink() => "symlink",
                _ => "file",
            };
            entries.push(json!({
                "name": entry.file_name().to_string_lossy(),
                "kind": kind,
            }));
        }
        entries.sort_by(|a, b| a["name"].as_str().cmp(&b["name"].as_str()));
        ExecutorResult::ok(
            &cmd.id,
            json!({
                "path": path.to_string_lossy(),
                "entries": entries,
            }),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Map;
    use tempfile::tempdir;

    fn cmd(
        op: &str,
        session_id: Option<&str>,
        args: Value,
    ) -> ExecutorCommand {
        let map = args
            .as_object()
            .cloned()
            .unwrap_or_else(Map::new);
        ExecutorCommand {
            id: "cmd_test123456789012345678".to_string(),
            op: op.to_string(),
            session_id: session_id.map(str::to_string),
            args: map,
        }
    }

    #[tokio::test]
    async fn session_lifecycle_and_file_ops_round_trip() {
        let dir = tempdir().expect("tempdir");
        let dispatcher = Dispatcher::new(dir.path().to_path_buf());
        let sid = "sess_1234567890123456789012";

        let created = dispatcher
            .execute(&cmd(SESSION_CREATE_OP, Some(sid), json!({"workdir": "."})))
            .await;
        assert!(created.ok, "{created:?}");
        assert_eq!(dispatcher.session_inventory().await.len(), 1);

        let written = dispatcher
            .execute(&cmd(
                "write_file",
                Some(sid),
                json!({"path": "hello.txt", "content": "rust-native"}),
            ))
            .await;
        assert!(written.ok, "{written:?}");

        let read = dispatcher
            .execute(&cmd("read", Some(sid), json!({"path": "hello.txt"})))
            .await;
        assert!(read.ok, "{read:?}");
        assert_eq!(read.result.unwrap()["content"], "rust-native");

        let listed = dispatcher
            .execute(&cmd("list_files", Some(sid), json!({})))
            .await;
        assert!(listed.ok, "{listed:?}");
        assert_eq!(listed.result.unwrap()["entries"][0]["name"], "hello.txt");

        let bash = dispatcher
            .execute(&cmd(
                "bash",
                Some(sid),
                json!({"command": "echo workgate-rust"}),
            ))
            .await;
        assert!(bash.ok, "{bash:?}");
        let bash_res = bash.result.unwrap();
        assert_eq!(bash_res["exit_code"], 0);
        assert!(bash_res["stdout"]
            .as_str()
            .unwrap()
            .contains("workgate-rust"));

        let terminated = dispatcher
            .execute(&cmd(SESSION_TERMINATE_OP, Some(sid), json!({})))
            .await;
        assert!(terminated.ok);
        assert!(dispatcher.session_inventory().await.is_empty());
    }

    #[tokio::test]
    async fn unsupported_operation_returns_structured_error() {
        let dir = tempdir().expect("tempdir");
        let dispatcher = Dispatcher::new(dir.path().to_path_buf());
        let res = dispatcher
            .execute(&cmd("gui.magic", None, json!({})))
            .await;
        assert!(!res.ok);
        assert!(res.result.is_none());
        assert_eq!(res.error.unwrap().code, "unsupported_operation");
    }
}
