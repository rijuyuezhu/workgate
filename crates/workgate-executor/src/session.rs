//! L2 execution session state store and lifecycle handlers.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::fs;
use tokio::sync::RwLock;

use crate::path::{now_unix_s, resolve_path};
use crate::protocol::{
    ExecutorCommand, ExecutorResult, SessionInventorySummary,
};
use crate::shell::{JobManager, ShellManager};

#[derive(Debug, Clone, Serialize, Deserialize)]
struct SessionEntry {
    session_id: String,
    workdir: PathBuf,
    last_active_at: f64,
}

#[derive(Clone)]
pub struct SessionStore {
    default_workdir: PathBuf,
    state_file: Option<PathBuf>,
    sessions: Arc<RwLock<HashMap<String, SessionEntry>>>,
}

impl SessionStore {
    pub fn new(default_workdir: PathBuf) -> Self {
        let state_file = std::env::var("WORKGATE_RUST_STATE_DIR")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .map(|dir| PathBuf::from(dir).join("sessions.json"));
        Self::with_optional_state_file(default_workdir, state_file)
    }

    pub fn with_state_file(default_workdir: PathBuf, state_file: PathBuf) -> Self {
        Self::with_optional_state_file(default_workdir, Some(state_file))
    }

    fn with_optional_state_file(
        default_workdir: PathBuf,
        state_file: Option<PathBuf>,
    ) -> Self {
        let initial = state_file
            .as_ref()
            .and_then(|p| std::fs::read(p).ok())
            .and_then(|raw| serde_json::from_slice::<HashMap<String, SessionEntry>>(&raw).ok())
            .unwrap_or_default();
        Self {
            default_workdir,
            state_file,
            sessions: Arc::new(RwLock::new(initial)),
        }
    }

    async fn persist(&self) {
        let Some(path) = self.state_file.as_ref() else {
            return;
        };
        let snapshot = self.sessions.read().await.clone();
        if let Ok(bytes) = serde_json::to_vec_pretty(&snapshot) {
            if let Some(parent) = path.parent() {
                let _ = std::fs::create_dir_all(parent);
            }
            let tmp = path.with_extension("json.tmp");
            if std::fs::write(&tmp, &bytes).is_ok() {
                let _ = std::fs::rename(&tmp, path);
            }
        }
    }

    pub fn default_workdir(&self) -> &Path {
        &self.default_workdir
    }

    pub async fn inventory(
        &self,
        jobs: &JobManager,
        shells: &ShellManager,
    ) -> Vec<SessionInventorySummary> {
        let entries: Vec<SessionEntry> =
            self.sessions.read().await.values().cloned().collect();
        let mut items = Vec::with_capacity(entries.len());
        for entry in entries {
            let has_active_jobs =
                jobs.has_active_jobs_for_session(&entry.session_id).await;
            let has_persistent_shells =
                shells.has_active_shells_for_session(&entry.session_id);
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

    pub async fn workdir_for(&self, session_id: Option<&str>) -> PathBuf {
        if let Some(sid) = session_id {
            let mut guard = self.sessions.write().await;
            if let Some(entry) = guard.get_mut(sid) {
                entry.last_active_at = now_unix_s();
                return entry.workdir.clone();
            }
        }
        self.default_workdir.clone()
    }

    pub async fn handle_session_create(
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
        self.persist().await;

        ExecutorResult::ok(
            &cmd.id,
            json!({
                "session_id": session_id,
                "workdir": canonical.to_string_lossy(),
                "last_active_at": now,
            }),
        )
    }

    pub async fn handle_session_lookup(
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

    pub async fn handle_session_change_workdir(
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
        let last_active = entry.last_active_at;
        drop(guard);
        self.persist().await;

        ExecutorResult::ok(
            &cmd.id,
            json!({
                "session_id": session_id,
                "workdir": canonical.to_string_lossy(),
                "last_active_at": last_active,
            }),
        )
    }

    pub async fn handle_session_terminate(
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
        if removed {
            self.persist().await;
        }
        ExecutorResult::ok(
            &cmd.id,
            json!({
                "session_id": session_id,
                "terminated": removed,
            }),
        )
    }

    pub async fn handle_session_resolve_workdir(
        &self,
        cmd: &ExecutorCommand,
    ) -> ExecutorResult {
        let raw = cmd.args.get("workdir").and_then(Value::as_str);
        let base = self.workdir_for(cmd.session_id.as_deref()).await;
        let resolved = match raw {
            Some(w) if !w.trim().is_empty() => crate::path::resolve_path(&base, w),
            _ => base,
        };
        let canonical = resolved.canonicalize().unwrap_or(resolved);
        ExecutorResult::ok(
            &cmd.id,
            json!({
                "workdir": canonical.to_string_lossy(),
                "exists": canonical.is_dir(),
            }),
        )
    }

    pub async fn handle_session_orientation(
        &self,
        cmd: &ExecutorCommand,
    ) -> ExecutorResult {
        let workdir = self.workdir_for(cmd.session_id.as_deref()).await;
        let is_git = workdir.join(".git").exists();
        ExecutorResult::ok(
            &cmd.id,
            json!({
                "session_id": cmd.session_id,
                "workdir": workdir.to_string_lossy(),
                "os": std::env::consts::OS,
                "arch": std::env::consts::ARCH,
                "is_git_repo": is_git,
            }),
        )
    }

    pub async fn handle_dashboard_snapshot(
        &self,
        cmd: &ExecutorCommand,
        jobs: &JobManager,
        shells: &ShellManager,
    ) -> ExecutorResult {
        let sessions = self.inventory(jobs, shells).await;
        let job_list = jobs.inventory().await;
        let shell_list = shells.inventory();
        ExecutorResult::ok(
            &cmd.id,
            json!({
                "platform": format!("{}-{}", std::env::consts::OS, std::env::consts::ARCH),
                "default_workdir": self.default_workdir.to_string_lossy(),
                "session_count": sessions.len(),
                "job_count": job_list.len(),
                "shell_count": shell_list.len(),
                "sessions": sessions,
                "jobs": job_list,
                "shells": shell_list,
                "telemetry": crate::ops::collect_host_telemetry(),
            }),
        )
    }
}
