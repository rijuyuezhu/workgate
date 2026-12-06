//! Native Rust command dispatcher for Workgate executor protocol v1.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use globset::Glob;
use regex::RegexBuilder;
use serde_json::{json, Value};
use walkdir::WalkDir;
use tokio::fs;
use tokio::process::Command;
use tokio::sync::RwLock;
use tokio::time::timeout;

use crate::jobs::{JobManager, StartAttemptSpec};
use crate::protocol::{
    ExecutorCommand, ExecutorResult, JobInventorySummary,
    SessionInventorySummary, ShellInventorySummary, JOB_CANCEL_ATTEMPT_OP,
    JOB_LIST_ATTEMPTS_OP, JOB_LOOKUP_ATTEMPT_OP, JOB_RETRY_RESERVED_OP,
    JOB_START_RESERVED_OP, SESSION_CHANGE_WORKDIR_OP, SESSION_CREATE_OP,
    SESSION_LOOKUP_OP, SESSION_TERMINATE_OP, SHELL_LOOKUP_RESERVED_OP,
    SHELL_START_RESERVED_OP,
};
use crate::pty::{ShellManager, StartShellSpec};
use crate::transfer::TransferManager;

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
    jobs: JobManager,
    shells: ShellManager,
    transfers: TransferManager,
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
            jobs: JobManager::new(),
            shells: ShellManager::new(),
            transfers: TransferManager::new(),
        }
    }

    pub fn default_workdir(&self) -> &Path {
        &self.default_workdir
    }

    pub async fn session_inventory(&self) -> Vec<SessionInventorySummary> {
        let entries: Vec<SessionEntry> =
            self.sessions.read().await.values().cloned().collect();
        let mut items = Vec::with_capacity(entries.len());
        for entry in entries {
            let has_active_jobs = self
                .jobs
                .has_active_jobs_for_session(&entry.session_id)
                .await;
            let has_persistent_shells = self
                .shells
                .has_active_shells_for_session(&entry.session_id);
            items.push(SessionInventorySummary {
                session_id: entry.session_id,
                workdir: entry.workdir.to_string_lossy().into_owned(),
                last_active_at: Some(entry.last_active_at),
                has_persistent_shells,
                has_active_jobs,
            });
        }
        items.sort_by(|a, b| a.session_id.cmp(&b.session_id));
        items
    }

    pub async fn job_inventory(&self) -> Vec<JobInventorySummary> {
        self.jobs.inventory().await
    }

    pub fn shell_inventory(&self) -> Vec<ShellInventorySummary> {
        self.shells.inventory()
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
            JOB_START_RESERVED_OP => self.handle_job_start(cmd).await,
            JOB_RETRY_RESERVED_OP => self.handle_job_retry(cmd).await,
            JOB_LOOKUP_ATTEMPT_OP => self.handle_job_lookup(cmd).await,
            JOB_LIST_ATTEMPTS_OP => self.handle_job_list_attempts(cmd).await,
            JOB_CANCEL_ATTEMPT_OP => self.handle_job_cancel(cmd).await,
            SHELL_START_RESERVED_OP => self.handle_shell_start(cmd).await,
            SHELL_LOOKUP_RESERVED_OP => self.handle_shell_lookup(cmd).await,
            "list_persistent_shells" => self.handle_shell_list(cmd).await,
            "send_persistent_shell_input" => {
                self.handle_shell_send_input(cmd).await
            }
            "read_persistent_shell_output" => {
                self.handle_shell_read_output(cmd).await
            }
            "resize_persistent_shell" => self.handle_shell_resize(cmd).await,
            "kill_persistent_shell" => self.handle_shell_kill(cmd).await,
            "bash" => self.handle_bash(cmd).await,
            "read" => self.handle_read(cmd).await,
            "write_file" => self.handle_write_file(cmd).await,
            "list_files" => self.handle_list_files(cmd).await,
            "delete_file_or_dir" => self.handle_delete_file_or_dir(cmd).await,
            "edit_lines" => self.handle_edit_lines(cmd).await,
            "glob_search" => self.handle_glob_search(cmd).await,
            "search" => self.handle_search(cmd).await,
            "tree_view" => self.handle_tree_view(cmd).await,
            "secret_scan" => self.handle_secret_scan(cmd).await,
            "apply_patch" => self.handle_apply_patch(cmd).await,
            "transfer.stat" => self.handle_transfer_stat(cmd).await,
            "transfer.read_chunk" => self.handle_transfer_read_chunk(cmd).await,
            "transfer.begin_write" => {
                self.handle_transfer_begin_write(cmd).await
            }
            "transfer.write_chunk" => {
                self.handle_transfer_write_chunk(cmd).await
            }
            "transfer.finish_write" => {
                self.handle_transfer_finish_write(cmd).await
            }
            "transfer.abort_write" => {
                self.handle_transfer_abort_write(cmd).await
            }
            other => ExecutorResult::err(
                &cmd.id,
                "unsupported_operation",
                format!(
                    "operation '{other}' is not implemented in rust-native executor"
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

    async fn handle_delete_file_or_dir(
        &self,
        cmd: &ExecutorCommand,
    ) -> ExecutorResult {
        let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "delete_file_or_dir requires string 'path'",
            );
        };
        let recursive = cmd
            .args
            .get("recursive")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let base = self.session_workdir(cmd.session_id.as_deref()).await;
        let path = resolve_path(&base, raw_path);
        let meta = match fs::symlink_metadata(&path).await {
            Ok(m) => m,
            Err(err) => {
                return ExecutorResult::err(
                    &cmd.id,
                    "io_error",
                    format!("failed to stat {}: {err}", path.display()),
                );
            }
        };
        let res = if meta.is_dir() && !meta.file_type().is_symlink() {
            if recursive {
                fs::remove_dir_all(&path).await
            } else {
                fs::remove_dir(&path).await
            }
        } else {
            fs::remove_file(&path).await
        };
        match res {
            Ok(()) => ExecutorResult::ok(
                &cmd.id,
                json!({
                    "path": path.to_string_lossy(),
                    "deleted": true,
                }),
            ),
            Err(err) => ExecutorResult::err(
                &cmd.id,
                "io_error",
                format!("failed to delete {}: {err}", path.display()),
            ),
        }
    }

    async fn handle_edit_lines(&self, cmd: &ExecutorCommand) -> ExecutorResult {
        let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "edit_lines requires string 'path'",
            );
        };
        let Some(start_line) =
            cmd.args.get("start_line").and_then(Value::as_u64)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "edit_lines requires positive integer 'start_line'",
            );
        };
        let Some(end_line) = cmd.args.get("end_line").and_then(Value::as_u64)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "edit_lines requires positive integer 'end_line'",
            );
        };
        let Some(replacement) =
            cmd.args.get("replacement").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "edit_lines requires string 'replacement'",
            );
        };
        if start_line == 0 || end_line < start_line {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "edit_lines requires 1 <= start_line <= end_line",
            );
        }

        let base = self.session_workdir(cmd.session_id.as_deref()).await;
        let path = resolve_path(&base, raw_path);
        let content = match fs::read_to_string(&path).await {
            Ok(c) => c,
            Err(err) => {
                return ExecutorResult::err(
                    &cmd.id,
                    "io_error",
                    format!("failed to read {}: {err}", path.display()),
                );
            }
        };
        let had_trailing_nl = content.ends_with('\n');
        let mut lines: Vec<&str> = content.lines().collect();
        let start_idx = (start_line - 1) as usize;
        let end_idx = end_line as usize;
        if end_idx > lines.len() {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_range",
                format!(
                    "end_line {end_line} exceeds file line count {}",
                    lines.len()
                ),
            );
        }
        let rep_lines: Vec<&str> = if replacement.is_empty() {
            Vec::new()
        } else {
            replacement.lines().collect()
        };
        lines.splice(start_idx..end_idx, rep_lines);
        let mut updated = lines.join("\n");
        if had_trailing_nl && !updated.is_empty() {
            updated.push('\n');
        }
        match fs::write(&path, updated.as_bytes()).await {
            Ok(()) => ExecutorResult::ok(
                &cmd.id,
                json!({
                    "path": path.to_string_lossy(),
                    "lines": lines.len(),
                }),
            ),
            Err(err) => ExecutorResult::err(
                &cmd.id,
                "io_error",
                format!("failed to write {}: {err}", path.display()),
            ),
        }
    }

    async fn handle_glob_search(&self, cmd: &ExecutorCommand) -> ExecutorResult {
        let Some(pattern) = cmd.args.get("pattern").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "glob_search requires string 'pattern'",
            );
        };
        let matcher = match Glob::new(pattern) {
            Ok(g) => g.compile_matcher(),
            Err(err) => {
                return ExecutorResult::err(
                    &cmd.id,
                    "invalid_pattern",
                    format!("invalid glob pattern: {err}"),
                );
            }
        };
        let max_results = cmd
            .args
            .get("max_results")
            .and_then(Value::as_u64)
            .unwrap_or(500) as usize;
        let base = self.session_workdir(cmd.session_id.as_deref()).await;
        let root = match cmd.args.get("cwd").and_then(Value::as_str) {
            Some(c) if !c.is_empty() && c != "." => resolve_path(&base, c),
            _ => base,
        };

        let mut matches = Vec::new();
        let mut truncated = false;
        for entry in WalkDir::new(&root).into_iter().filter_map(Result::ok) {
            if entry.depth() == 0 {
                continue;
            }
            let Ok(rel) = entry.path().strip_prefix(&root) else {
                continue;
            };
            let rel_str = rel.to_string_lossy();
            let file_name = entry.file_name().to_string_lossy();
            if matcher.is_match(rel_str.as_ref())
                || matcher.is_match(file_name.as_ref())
            {
                if matches.len() >= max_results {
                    truncated = true;
                    break;
                }
                matches.push(rel_str.into_owned());
            }
        }
        matches.sort();
        ExecutorResult::ok(
            &cmd.id,
            json!({
                "paths": matches,
                "truncated": truncated,
            }),
        )
    }

    async fn handle_search(&self, cmd: &ExecutorCommand) -> ExecutorResult {
        let Some(pattern) = cmd.args.get("pattern").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "search requires string 'pattern'",
            );
        };
        let use_regex = cmd
            .args
            .get("regex")
            .and_then(Value::as_bool)
            .unwrap_or(true);
        let case_sensitive = cmd
            .args
            .get("case_sensitive")
            .and_then(Value::as_bool)
            .unwrap_or(true);
        let max_results = cmd
            .args
            .get("max_results")
            .and_then(Value::as_u64)
            .unwrap_or(200) as usize;
        let compiled_pattern = if use_regex {
            pattern.to_string()
        } else {
            regex::escape(pattern)
        };
        let re = match RegexBuilder::new(&compiled_pattern)
            .case_insensitive(!case_sensitive)
            .build()
        {
            Ok(r) => r,
            Err(err) => {
                return ExecutorResult::err(
                    &cmd.id,
                    "invalid_pattern",
                    format!("invalid search pattern: {err}"),
                );
            }
        };

        let base = self.session_workdir(cmd.session_id.as_deref()).await;
        let mut matches = Vec::new();
        let mut truncated = false;
        for entry in WalkDir::new(&base).into_iter().filter_map(Result::ok) {
            if !entry.file_type().is_file() {
                continue;
            }
            let Ok(text) = std::fs::read_to_string(entry.path()) else {
                continue;
            };
            let rel = entry
                .path()
                .strip_prefix(&base)
                .unwrap_or(entry.path())
                .to_string_lossy()
                .into_owned();
            for (idx, line) in text.lines().enumerate() {
                if re.is_match(line) {
                    if matches.len() >= max_results {
                        truncated = true;
                        break;
                    }
                    matches.push(json!({
                        "path": rel,
                        "line": idx + 1,
                        "text": line,
                    }));
                }
            }
            if truncated {
                break;
            }
        }
        ExecutorResult::ok(
            &cmd.id,
            json!({
                "matches": matches,
                "truncated": truncated,
            }),
        )
    }

    async fn handle_tree_view(&self, cmd: &ExecutorCommand) -> ExecutorResult {
        let depth = cmd
            .args
            .get("depth")
            .and_then(Value::as_u64)
            .unwrap_or(3) as usize;
        let max_entries = cmd
            .args
            .get("max_entries")
            .and_then(Value::as_u64)
            .unwrap_or(500) as usize;
        let base = self.session_workdir(cmd.session_id.as_deref()).await;
        let root = match cmd.args.get("cwd").and_then(Value::as_str) {
            Some(c) if !c.is_empty() && c != "." => resolve_path(&base, c),
            _ => base,
        };

        let mut entries = Vec::new();
        let mut truncated = false;
        for entry in WalkDir::new(&root)
            .max_depth(depth)
            .sort_by_file_name()
            .into_iter()
            .filter_map(Result::ok)
        {
            if entry.depth() == 0 {
                continue;
            }
            if entries.len() >= max_entries {
                truncated = true;
                break;
            }
            let rel = entry
                .path()
                .strip_prefix(&root)
                .unwrap_or(entry.path())
                .to_string_lossy()
                .into_owned();
            let kind = if entry.file_type().is_dir() {
                "dir"
            } else if entry.file_type().is_symlink() {
                "symlink"
            } else {
                "file"
            };
            entries.push(json!({
                "path": rel,
                "kind": kind,
                "depth": entry.depth(),
            }));
        }
        ExecutorResult::ok(
            &cmd.id,
            json!({
                "root": root.to_string_lossy(),
                "entries": entries,
                "truncated": truncated,
            }),
        )
    }

    async fn handle_job_start(&self, cmd: &ExecutorCommand) -> ExecutorResult {
        let Some(session_id) = cmd.session_id.as_deref() else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "job.start_reserved requires session_id",
            );
        };
        let Some(job_id) = cmd.args.get("job_id").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "job.start_reserved requires string 'job_id'",
            );
        };
        let Some(command_str) = cmd.args.get("command").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "job.start_reserved requires string 'command'",
            );
        };
        let base = self.session_workdir(Some(session_id)).await;
        let cwd = match cmd.args.get("cwd").and_then(Value::as_str) {
            Some(c) if !c.is_empty() && c != "." => resolve_path(&base, c),
            _ => base,
        };
        let name = cmd
            .args
            .get("name")
            .and_then(Value::as_str)
            .map(str::to_string);
        let mut env = HashMap::new();
        if let Some(env_obj) = cmd.args.get("env").and_then(Value::as_object) {
            for (k, v) in env_obj {
                if let Some(vs) = v.as_str() {
                    env.insert(k.clone(), vs.to_string());
                }
            }
        }
        match self
            .jobs
            .start_attempt(StartAttemptSpec {
                job_id: job_id.to_string(),
                session_id: session_id.to_string(),
                attempt: 1,
                command: command_str.to_string(),
                cwd,
                name,
                env,
            })
            .await
        {
            Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
            Err(msg) => ExecutorResult::err(&cmd.id, "job_error", msg),
        }
    }

    async fn handle_job_lookup(&self, cmd: &ExecutorCommand) -> ExecutorResult {
        let Some(session_id) = cmd.session_id.as_deref() else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "job.lookup_attempt requires session_id",
            );
        };
        let Some(job_id) = cmd.args.get("job_id").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "job.lookup_attempt requires string 'job_id'",
            );
        };
        let attempt = cmd
            .args
            .get("attempt")
            .and_then(Value::as_u64)
            .unwrap_or(1);
        let lines = cmd
            .args
            .get("lines")
            .and_then(Value::as_u64)
            .unwrap_or(200) as usize;
        match self
            .jobs
            .lookup_attempt(session_id, job_id, attempt, lines)
            .await
        {
            Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
            Err(msg) => ExecutorResult::err(&cmd.id, "job_not_found", msg),
        }
    }

    async fn handle_job_list_attempts(
        &self,
        cmd: &ExecutorCommand,
    ) -> ExecutorResult {
        let Some(session_id) = cmd.session_id.as_deref() else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "job.list_attempts requires session_id",
            );
        };
        let Some(raw_attempts) =
            cmd.args.get("attempts").and_then(Value::as_array)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "job.list_attempts requires array 'attempts'",
            );
        };
        let mut targets = Vec::with_capacity(raw_attempts.len());
        for item in raw_attempts {
            if let (Some(jid), Some(att)) = (
                item.get("job_id").and_then(Value::as_str),
                item.get("attempt").and_then(Value::as_u64),
            ) {
                targets.push((jid.to_string(), att));
            }
        }
        let payload = self.jobs.list_attempts(session_id, &targets).await;
        ExecutorResult::ok(&cmd.id, payload)
    }

    async fn handle_job_cancel(&self, cmd: &ExecutorCommand) -> ExecutorResult {
        let Some(session_id) = cmd.session_id.as_deref() else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "job.cancel_attempt requires session_id",
            );
        };
        let Some(job_id) = cmd.args.get("job_id").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "job.cancel_attempt requires string 'job_id'",
            );
        };
        let attempt = cmd
            .args
            .get("attempt")
            .and_then(Value::as_u64)
            .unwrap_or(1);
        match self.jobs.cancel_attempt(session_id, job_id, attempt).await {
            Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
            Err(msg) => ExecutorResult::err(&cmd.id, "job_not_found", msg),
        }
    }

    async fn handle_job_retry(&self, cmd: &ExecutorCommand) -> ExecutorResult {
        let Some(session_id) = cmd.session_id.as_deref() else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "job.retry_reserved requires session_id",
            );
        };
        let Some(job_id) = cmd.args.get("job_id").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "job.retry_reserved requires string 'job_id'",
            );
        };
        let Some(attempt) = cmd.args.get("attempt").and_then(Value::as_u64)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "job.retry_reserved requires integer 'attempt'",
            );
        };
        match self.jobs.retry_attempt(session_id, job_id, attempt).await {
            Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
            Err(msg) => ExecutorResult::err(&cmd.id, "job_error", msg),
        }
    }

    async fn handle_shell_start(&self, cmd: &ExecutorCommand) -> ExecutorResult {
        let Some(session_id) = cmd.session_id.as_deref() else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "shell.start_reserved requires session_id",
            );
        };
        let Some(shell_id) = cmd.args.get("shell_id").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "shell.start_reserved requires string 'shell_id'",
            );
        };
        let Some(command_str) = cmd.args.get("command").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "shell.start_reserved requires string 'command'",
            );
        };
        let base = self.session_workdir(Some(session_id)).await;
        let cwd = match cmd.args.get("cwd").and_then(Value::as_str) {
            Some(c) if !c.is_empty() && c != "." => resolve_path(&base, c),
            _ => base,
        };
        let rows = cmd.args.get("rows").and_then(Value::as_u64).map(|r| r as u16);
        let cols = cmd.args.get("cols").and_then(Value::as_u64).map(|c| c as u16);
        let mut env = HashMap::new();
        if let Some(env_obj) = cmd.args.get("env").and_then(Value::as_object) {
            for (k, v) in env_obj {
                if let Some(vs) = v.as_str() {
                    env.insert(k.clone(), vs.to_string());
                }
            }
        }
        match self.shells.start_shell(StartShellSpec {
            shell_id: shell_id.to_string(),
            session_id: session_id.to_string(),
            command: command_str.to_string(),
            cwd,
            rows,
            cols,
            env,
        }) {
            Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
            Err(msg) => ExecutorResult::err(&cmd.id, "shell_error", msg),
        }
    }

    async fn handle_shell_lookup(
        &self,
        cmd: &ExecutorCommand,
    ) -> ExecutorResult {
        let Some(session_id) = cmd.session_id.as_deref() else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "shell.lookup_reserved requires session_id",
            );
        };
        let Some(shell_id) = cmd.args.get("shell_id").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "shell.lookup_reserved requires string 'shell_id'",
            );
        };
        let payload = self.shells.lookup_shell(session_id, shell_id);
        ExecutorResult::ok(&cmd.id, payload)
    }

    async fn handle_shell_list(&self, cmd: &ExecutorCommand) -> ExecutorResult {
        let Some(session_id) = cmd.session_id.as_deref() else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "list_persistent_shells requires session_id",
            );
        };
        let payload = self.shells.list_shells(session_id);
        ExecutorResult::ok(&cmd.id, payload)
    }

    async fn handle_shell_send_input(
        &self,
        cmd: &ExecutorCommand,
    ) -> ExecutorResult {
        let Some(session_id) = cmd.session_id.as_deref() else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "send_persistent_shell_input requires session_id",
            );
        };
        let Some(shell_id) = cmd.args.get("shell_id").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "send_persistent_shell_input requires string 'shell_id'",
            );
        };
        let Some(input_text) =
            cmd.args.get("input_text").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "send_persistent_shell_input requires string 'input_text'",
            );
        };
        let enter = cmd
            .args
            .get("enter")
            .and_then(Value::as_bool)
            .unwrap_or(true);
        match self
            .shells
            .send_input(session_id, shell_id, input_text, enter)
        {
            Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
            Err(msg) => ExecutorResult::err(&cmd.id, "shell_error", msg),
        }
    }

    async fn handle_shell_read_output(
        &self,
        cmd: &ExecutorCommand,
    ) -> ExecutorResult {
        let Some(session_id) = cmd.session_id.as_deref() else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "read_persistent_shell_output requires session_id",
            );
        };
        let Some(shell_id) = cmd.args.get("shell_id").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "read_persistent_shell_output requires string 'shell_id'",
            );
        };
        let lines = cmd
            .args
            .get("lines")
            .and_then(Value::as_u64)
            .unwrap_or(200) as usize;
        match self.shells.read_output(session_id, shell_id, lines) {
            Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
            Err(msg) => ExecutorResult::err(&cmd.id, "shell_error", msg),
        }
    }

    async fn handle_shell_resize(
        &self,
        cmd: &ExecutorCommand,
    ) -> ExecutorResult {
        let Some(session_id) = cmd.session_id.as_deref() else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "resize_persistent_shell requires session_id",
            );
        };
        let Some(shell_id) = cmd.args.get("shell_id").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "resize_persistent_shell requires string 'shell_id'",
            );
        };
        let Some(rows) = cmd.args.get("rows").and_then(Value::as_u64) else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "resize_persistent_shell requires integer 'rows'",
            );
        };
        let Some(cols) = cmd.args.get("cols").and_then(Value::as_u64) else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "resize_persistent_shell requires integer 'cols'",
            );
        };
        match self
            .shells
            .resize_shell(session_id, shell_id, rows as u16, cols as u16)
        {
            Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
            Err(msg) => ExecutorResult::err(&cmd.id, "shell_error", msg),
        }
    }

    async fn handle_shell_kill(&self, cmd: &ExecutorCommand) -> ExecutorResult {
        let Some(session_id) = cmd.session_id.as_deref() else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "kill_persistent_shell requires session_id",
            );
        };
        let Some(shell_id) = cmd.args.get("shell_id").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "kill_persistent_shell requires string 'shell_id'",
            );
        };
        match self.shells.kill_shell(session_id, shell_id) {
            Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
            Err(msg) => ExecutorResult::err(&cmd.id, "shell_error", msg),
        }
    }

    async fn handle_secret_scan(&self, cmd: &ExecutorCommand) -> ExecutorResult {
        let max_results = cmd
            .args
            .get("max_results")
            .and_then(Value::as_u64)
            .unwrap_or(200) as usize;
        let glob_matcher = match cmd.args.get("glob").and_then(Value::as_str) {
            Some(pat) if !pat.is_empty() => match Glob::new(pat) {
                Ok(g) => Some(g.compile_matcher()),
                Err(err) => {
                    return ExecutorResult::err(
                        &cmd.id,
                        "invalid_pattern",
                        format!("invalid glob pattern: {err}"),
                    );
                }
            },
            _ => None,
        };
        let base = self.session_workdir(cmd.session_id.as_deref()).await;
        let root = match cmd.args.get("cwd").and_then(Value::as_str) {
            Some(c) if !c.is_empty() && c != "." => resolve_path(&base, c),
            _ => base,
        };

        let rules: [(&str, &str); 6] = [
            ("aws_access_key", r"AKIA[0-9A-Z]{16}"),
            ("github_token", r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}"),
            ("github_pat", r"github_pat_[A-Za-z0-9_]{20,}"),
            ("private_key_header", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
            ("slack_token", r"xox[baprs]-[A-Za-z0-9-]{10,}"),
            ("openai_key", r"sk-[A-Za-z0-9]{20,}"),
        ];
        let compiled: Vec<(&str, regex::Regex)> = rules
            .iter()
            .filter_map(|(name, pat)| {
                RegexBuilder::new(pat).build().ok().map(|re| (*name, re))
            })
            .collect();

        let mut findings = Vec::new();
        let mut truncated = false;
        for entry in WalkDir::new(&root)
            .sort_by_file_name()
            .into_iter()
            .filter_map(Result::ok)
        {
            if !entry.file_type().is_file() {
                continue;
            }
            let rel = entry
                .path()
                .strip_prefix(&root)
                .unwrap_or(entry.path())
                .to_string_lossy()
                .into_owned();
            if rel.starts_with(".git/") || rel.contains("/.git/") {
                continue;
            }
            if let Some(ref matcher) = glob_matcher {
                let name = entry.file_name().to_string_lossy();
                if !matcher.is_match(rel.as_str())
                    && !matcher.is_match(name.as_ref())
                {
                    continue;
                }
            }
            let Ok(text) = std::fs::read_to_string(entry.path()) else {
                continue;
            };
            for (idx, line) in text.lines().enumerate() {
                for (rule_name, re) in &compiled {
                    if let Some(m) = re.find(line) {
                        if findings.len() >= max_results {
                            truncated = true;
                            break;
                        }
                        let matched = m.as_str();
                        let prefix: String = matched.chars().take(4).collect();
                        findings.push(json!({
                            "rule": rule_name,
                            "path": rel,
                            "line": idx + 1,
                            "redacted_preview": format!("{prefix}****"),
                        }));
                    }
                }
                if truncated {
                    break;
                }
            }
            if truncated {
                break;
            }
        }
        ExecutorResult::ok(
            &cmd.id,
            json!({
                "findings": findings,
                "truncated": truncated,
            }),
        )
    }

    async fn handle_apply_patch(&self, cmd: &ExecutorCommand) -> ExecutorResult {
        let Some(patch) = cmd.args.get("patch").and_then(Value::as_str) else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "apply_patch requires string 'patch'",
            );
        };
        for line in patch.lines() {
            if let Some(target) =
                line.strip_prefix("+++ ").or_else(|| line.strip_prefix("--- "))
            {
                let trimmed = target.trim();
                if trimmed == "/dev/null" {
                    continue;
                }
                let clean = trimmed
                    .strip_prefix("a/")
                    .or_else(|| trimmed.strip_prefix("b/"))
                    .unwrap_or(trimmed);
                if clean.starts_with('/') || clean.split('/').any(|p| p == "..")
                {
                    return ExecutorResult::err(
                        &cmd.id,
                        "invalid_patch_path",
                        format!("patch path escapes cwd: {clean}"),
                    );
                }
            }
        }
        let base = self.session_workdir(cmd.session_id.as_deref()).await;
        let cwd = match cmd.args.get("cwd").and_then(Value::as_str) {
            Some(c) if !c.is_empty() && c != "." => resolve_path(&base, c),
            _ => base,
        };
        for check_only in [true, false] {
            let mut proc = Command::new("git");
            proc.arg("apply");
            if check_only {
                proc.arg("--check");
            }
            proc.arg("-")
                .current_dir(&cwd)
                .stdin(std::process::Stdio::piped())
                .stdout(std::process::Stdio::piped())
                .stderr(std::process::Stdio::piped());
            let mut child = match proc.spawn() {
                Ok(c) => c,
                Err(err) => {
                    return ExecutorResult::err(
                        &cmd.id,
                        "apply_patch_failed",
                        format!("failed to spawn git apply: {err}"),
                    );
                }
            };
            if let Some(mut stdin) = child.stdin.take() {
                use tokio::io::AsyncWriteExt;
                let _ = stdin.write_all(patch.as_bytes()).await;
            }
            match child.wait_with_output().await {
                Ok(out) if out.status.success() => {}
                Ok(out) => {
                    let stderr = String::from_utf8_lossy(&out.stderr);
                    return ExecutorResult::err(
                        &cmd.id,
                        "apply_patch_failed",
                        format!("git apply failed: {}", stderr.trim()),
                    );
                }
                Err(err) => {
                    return ExecutorResult::err(
                        &cmd.id,
                        "apply_patch_failed",
                        format!("git apply wait failed: {err}"),
                    );
                }
            }
        }
        ExecutorResult::ok(&cmd.id, json!({ "applied": true }))
    }

    async fn handle_transfer_stat(
        &self,
        cmd: &ExecutorCommand,
    ) -> ExecutorResult {
        let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "transfer.stat requires string 'path'",
            );
        };
        let base = self.session_workdir(cmd.session_id.as_deref()).await;
        let path = resolve_path(&base, raw_path);
        match self.transfers.stat(&path) {
            Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
            Err(msg) => ExecutorResult::err(&cmd.id, "transfer_error", msg),
        }
    }

    async fn handle_transfer_read_chunk(
        &self,
        cmd: &ExecutorCommand,
    ) -> ExecutorResult {
        let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "transfer.read_chunk requires string 'path'",
            );
        };
        let offset = cmd.args.get("offset").and_then(Value::as_u64).unwrap_or(0);
        let length = cmd
            .args
            .get("length")
            .and_then(Value::as_u64)
            .map(|n| n as usize);
        let base = self.session_workdir(cmd.session_id.as_deref()).await;
        let path = resolve_path(&base, raw_path);
        match self.transfers.read_chunk(&path, offset, length) {
            Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
            Err(msg) => ExecutorResult::err(&cmd.id, "transfer_error", msg),
        }
    }

    async fn handle_transfer_begin_write(
        &self,
        cmd: &ExecutorCommand,
    ) -> ExecutorResult {
        let Some(transfer_id) =
            cmd.args.get("transfer_id").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "transfer.begin_write requires string 'transfer_id'",
            );
        };
        let Some(raw_path) = cmd.args.get("path").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "transfer.begin_write requires string 'path'",
            );
        };
        let overwrite = cmd
            .args
            .get("overwrite")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let base = self.session_workdir(cmd.session_id.as_deref()).await;
        let dest = resolve_path(&base, raw_path);
        match self
            .transfers
            .begin_write(transfer_id.to_string(), dest, overwrite)
        {
            Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
            Err(msg) => ExecutorResult::err(&cmd.id, "transfer_error", msg),
        }
    }

    async fn handle_transfer_write_chunk(
        &self,
        cmd: &ExecutorCommand,
    ) -> ExecutorResult {
        let Some(transfer_id) =
            cmd.args.get("transfer_id").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "transfer.write_chunk requires string 'transfer_id'",
            );
        };
        let offset = cmd.args.get("offset").and_then(Value::as_u64).unwrap_or(0);
        let Some(data_b64) = cmd.args.get("data_b64").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "transfer.write_chunk requires string 'data_b64'",
            );
        };
        match self.transfers.write_chunk(transfer_id, offset, data_b64) {
            Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
            Err(msg) => ExecutorResult::err(&cmd.id, "transfer_error", msg),
        }
    }

    async fn handle_transfer_finish_write(
        &self,
        cmd: &ExecutorCommand,
    ) -> ExecutorResult {
        let Some(transfer_id) =
            cmd.args.get("transfer_id").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "transfer.finish_write requires string 'transfer_id'",
            );
        };
        let expected_sha256 =
            cmd.args.get("expected_sha256").and_then(Value::as_str);
        match self.transfers.finish_write(transfer_id, expected_sha256) {
            Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
            Err(msg) => ExecutorResult::err(&cmd.id, "transfer_error", msg),
        }
    }

    async fn handle_transfer_abort_write(
        &self,
        cmd: &ExecutorCommand,
    ) -> ExecutorResult {
        let Some(transfer_id) =
            cmd.args.get("transfer_id").and_then(Value::as_str)
        else {
            return ExecutorResult::err(
                &cmd.id,
                "invalid_args",
                "transfer.abort_write requires string 'transfer_id'",
            );
        };
        match self.transfers.abort_write(transfer_id) {
            Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
            Err(msg) => ExecutorResult::err(&cmd.id, "transfer_error", msg),
        }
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
