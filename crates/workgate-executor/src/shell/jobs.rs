//! Native async tracked background-job manager for Workgate Rust executor.

use std::collections::HashMap;
use std::fs::OpenOptions;
use std::path::PathBuf;
use std::process::Stdio;
use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{json, Value};
use tokio::process::Command;
use tokio::sync::{oneshot, RwLock};

use super::job_store::{
    job_artifact_paths, read_tail_lines, recover_persisted_attempt,
    write_job_meta, PersistedJobMeta,
};
use crate::protocol::JobInventorySummary;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum JobStatus {
    Running,
    Succeeded,
    Failed,
    Stopped,
}

impl JobStatus {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Running => "running",
            Self::Succeeded => "succeeded",
            Self::Failed => "failed",
            Self::Stopped => "stopped",
        }
    }

    pub fn is_active(self) -> bool {
        matches!(self, Self::Running)
    }
}

struct JobAttempt {
    job_id: String,
    session_id: String,
    attempt: u64,
    name: Option<String>,
    command: String,
    cwd: PathBuf,
    env: HashMap<String, String>,
    pid: Option<u32>,
    log_path: PathBuf,
    meta_path: PathBuf,
    status: JobStatus,
    exit_code: Option<i32>,
    started_at: f64,
    finished_at: Option<f64>,
    cancel_tx: Option<oneshot::Sender<()>>,
}

type AttemptHandle = Arc<RwLock<JobAttempt>>;
type AttemptMap = HashMap<(String, u64), AttemptHandle>;

pub struct StartAttemptSpec {
    pub job_id: String,
    pub session_id: String,
    pub attempt: u64,
    pub command: String,
    pub cwd: PathBuf,
    pub name: Option<String>,
    pub env: HashMap<String, String>,
}

type RetryKeyMap = HashMap<(String, u64), Option<String>>;

#[derive(Clone, Default)]
pub struct JobManager {
    attempts: Arc<RwLock<AttemptMap>>,
    retry_keys: Arc<RwLock<RetryKeyMap>>,
}

fn now_unix_s() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

impl JobManager {
    pub fn new() -> Self {
        Self::default()
    }

    pub async fn set_retry_key(&self, job_id: &str, attempt: u64, retry_key: Option<String>) {
        self.retry_keys
            .write()
            .await
            .insert((job_id.to_string(), attempt), retry_key);
    }

    pub async fn attempt_state(
        &self,
        session_id: &str,
        job_id: &str,
        attempt: u64,
        retry_key: Option<&str>,
    ) -> &'static str {
        let mut max_att: u64 = 0;
        {
            let guard = self.attempts.read().await;
            for ((jid, att), entry) in guard.iter() {
                if jid == job_id && entry.read().await.session_id == session_id {
                    max_att = max_att.max(*att);
                }
            }
        }
        if max_att == 0 {
            return "unknown";
        }
        if max_att > attempt {
            return "superseded";
        }
        if max_att == attempt {
            let stored = self
                .retry_keys
                .read()
                .await
                .get(&(job_id.to_string(), attempt))
                .cloned()
                .flatten();
            if stored.as_deref() == retry_key {
                "matching"
            } else {
                "superseded"
            }
        } else {
            "unknown"
        }
    }

    pub async fn latest_attempt(&self, session_id: &str, job_id: &str) -> u64 {
        let mut max_att: u64 = 1;
        let guard = self.attempts.read().await;
        for ((jid, att), entry) in guard.iter() {
            if jid == job_id && entry.read().await.session_id == session_id {
                max_att = max_att.max(*att);
            }
        }
        max_att
    }

    pub async fn has_active_jobs_for_session(&self, session_id: &str) -> bool {
        let entries: Vec<Arc<RwLock<JobAttempt>>> =
            self.attempts.read().await.values().cloned().collect();
        for entry in entries {
            let guard = entry.read().await;
            if guard.session_id == session_id && guard.status.is_active() {
                return true;
            }
        }
        false
    }

    pub async fn inventory(&self) -> Vec<JobInventorySummary> {
        let entries: Vec<Arc<RwLock<JobAttempt>>> =
            self.attempts.read().await.values().cloned().collect();
        let mut latest_by_job: HashMap<String, (u64, JobInventorySummary)> =
            HashMap::new();
        for entry in entries {
            let guard = entry.read().await;
            let replace = latest_by_job
                .get(&guard.job_id)
                .map(|(att, _)| guard.attempt >= *att)
                .unwrap_or(true);
            if replace {
                latest_by_job.insert(
                    guard.job_id.clone(),
                    (
                        guard.attempt,
                        JobInventorySummary {
                            job_id: guard.job_id.clone(),
                            session_id: guard.session_id.clone(),
                            status: guard.status.as_str().to_string(),
                        },
                    ),
                );
            }
        }
        let mut items: Vec<JobInventorySummary> =
            latest_by_job.into_values().map(|(_, s)| s).collect();
        items.sort_by(|a, b| a.job_id.cmp(&b.job_id));
        items
    }

    pub async fn start_attempt(
        &self,
        spec: StartAttemptSpec,
    ) -> Result<Value, String> {
        let StartAttemptSpec {
            job_id,
            session_id,
            attempt,
            command,
            cwd,
            name,
            env,
        } = spec;
        let key = (job_id.clone(), attempt);
        {
            let guard = self.attempts.read().await;
            if guard.contains_key(&key) {
                return Err(format!(
                    "job attempt already exists: {job_id}#{attempt}"
                ));
            }
        }

        let mut proc = if cfg!(windows) {
            let mut c = Command::new("cmd");
            c.args(["/C", &command]);
            c
        } else {
            let mut c = Command::new("bash");
            c.args(["-lc", &command]);
            c
        };
        let (log_path, meta_path) = job_artifact_paths(&job_id, attempt);
        let out_file = OpenOptions::new()
            .create(true)
            .write(true)
            .truncate(true)
            .open(&log_path)
            .map_err(|err| format!("failed to open job log file: {err}"))?;
        let err_file = out_file
            .try_clone()
            .map_err(|err| format!("failed to clone job log handle: {err}"))?;

        proc.current_dir(&cwd)
            .stdout(Stdio::from(out_file))
            .stderr(Stdio::from(err_file))
            .kill_on_drop(false);
        #[cfg(unix)]
        {
            proc.process_group(0);
        }
        for (k, v) in &env {
            proc.env(k, v);
        }

        let mut child = proc
            .spawn()
            .map_err(|err| format!("failed to spawn background job: {err}"))?;
        let child_pid = child.id();
        let (cancel_tx, mut cancel_rx) = oneshot::channel::<()>();

        let started_at = now_unix_s();
        write_job_meta(
            &meta_path,
            &PersistedJobMeta {
                job_id: job_id.clone(),
                session_id: session_id.clone(),
                attempt,
                name: name.clone(),
                pid: child_pid,
                status: JobStatus::Running.as_str().to_string(),
                exit_code: None,
                started_at,
                finished_at: None,
            },
        );
        let record = Arc::new(RwLock::new(JobAttempt {
            job_id: job_id.clone(),
            session_id: session_id.clone(),
            attempt,
            name: name.clone(),
            command,
            cwd,
            env,
            pid: child_pid,
            log_path,
            meta_path,
            status: JobStatus::Running,
            exit_code: None,
            started_at,
            finished_at: None,
            cancel_tx: Some(cancel_tx),
        }));

        self.attempts
            .write()
            .await
            .insert(key, Arc::clone(&record));

        // Track child completion or cancellation.
        let rec = Arc::clone(&record);
        tokio::spawn(async move {
            let mut was_cancelled = false;
            let status_res = tokio::select! {
                res = child.wait() => Some(res),
                _ = &mut cancel_rx => {
                    was_cancelled = true;
                    let _ = child.kill().await;
                    let _ = child.wait().await;
                    None
                }
            };
            let mut guard = rec.write().await;
            guard.cancel_tx = None;
            guard.finished_at = Some(now_unix_s());
            if was_cancelled {
                guard.status = JobStatus::Stopped;
            } else if let Some(Ok(exit)) = status_res {
                let code = exit.code().unwrap_or(-1);
                guard.exit_code = Some(code);
                guard.status = if code == 0 {
                    JobStatus::Succeeded
                } else {
                    JobStatus::Failed
                };
            } else {
                guard.status = JobStatus::Failed;
            }
            write_job_meta(
                &guard.meta_path,
                &PersistedJobMeta {
                    job_id: guard.job_id.clone(),
                    session_id: guard.session_id.clone(),
                    attempt: guard.attempt,
                    name: guard.name.clone(),
                    pid: guard.pid,
                    status: guard.status.as_str().to_string(),
                    exit_code: guard.exit_code,
                    started_at: guard.started_at,
                    finished_at: guard.finished_at,
                },
            );
        });

        Ok(json!({
            "job_id": job_id,
            "session_id": session_id,
            "attempt": attempt,
            "attempts": attempt,
            "kind": "shell",
            "status": JobStatus::Running.as_str(),
            "name": name.unwrap_or_default(),
            "created_at": started_at,
            "updated_at": started_at,
            "started_at": started_at,
        }))
    }

    pub async fn lookup_attempt(
        &self,
        session_id: &str,
        job_id: &str,
        attempt: u64,
        lines: usize,
    ) -> Result<Value, String> {
        if let Some(entry) = self
            .attempts
            .read()
            .await
            .get(&(job_id.to_string(), attempt))
            .cloned()
        {
            let guard = entry.read().await;
            if guard.session_id != session_id {
                return Err(format!(
                    "job {job_id} does not belong to session {session_id}"
                ));
            }
            return Ok(json!({
                "job_id": guard.job_id,
                "session_id": guard.session_id,
                "attempt": guard.attempt,
                "attempts": guard.attempt,
                "name": guard.name.as_deref().unwrap_or(""),
                "command": guard.command,
                "cwd": guard.cwd.to_string_lossy(),
                "status": guard.status.as_str(),
                "exit_code": guard.exit_code,
                "created_at": guard.started_at,
                "updated_at": guard.finished_at.unwrap_or(guard.started_at),
                "started_at": guard.started_at,
                "finished_at": guard.finished_at,
                "output": read_tail_lines(&guard.log_path, lines),
            }));
        }
        recover_persisted_attempt(session_id, job_id, attempt, lines)
    }

    pub async fn list_attempts(
        &self,
        session_id: &str,
        targets: &[(String, u64)],
    ) -> Value {
        let guard = self.attempts.read().await;
        let mut results = Vec::with_capacity(targets.len());
        for (job_id, attempt) in targets {
            if let Some(entry) = guard.get(&(job_id.clone(), *attempt)) {
                let rec = entry.read().await;
                if rec.session_id == session_id {
                    results.push(json!({
                        "present": true,
                        "job_id": rec.job_id,
                        "session_id": rec.session_id,
                        "attempt": rec.attempt,
                        "name": rec.name,
                        "status": rec.status.as_str(),
                        "exit_code": rec.exit_code,
                        "started_at": rec.started_at,
                        "finished_at": rec.finished_at,
                    }));
                    continue;
                }
            }
            results.push(json!({
                "present": false,
                "job_id": job_id,
                "attempt": attempt,
            }));
        }
        json!({ "attempts": results })
    }

    pub async fn cancel_attempt(
        &self,
        session_id: &str,
        job_id: &str,
        attempt: u64,
    ) -> Result<Value, String> {
        let entry = self
            .attempts
            .read()
            .await
            .get(&(job_id.to_string(), attempt))
            .cloned()
            .ok_or_else(|| format!("job attempt not found: {job_id}#{attempt}"))?;
        let mut guard = entry.write().await;
        if guard.session_id != session_id {
            return Err(format!(
                "job {job_id} does not belong to session {session_id}"
            ));
        }
        let cancelled = if let Some(tx) = guard.cancel_tx.take() {
            let _ = tx.send(());
            guard.status = JobStatus::Stopped;
            true
        } else {
            false
        };
        Ok(json!({
            "job_id": guard.job_id,
            "session_id": guard.session_id,
            "attempt": guard.attempt,
            "status": guard.status.as_str(),
            "cancelled": cancelled,
        }))
    }

    pub async fn retry_attempt(
        &self,
        session_id: &str,
        job_id: &str,
        attempt: u64,
    ) -> Result<Value, String> {
        if attempt < 2 {
            return Err("retry requires attempt >= 2".to_string());
        }
        let prev = self
            .attempts
            .read()
            .await
            .get(&(job_id.to_string(), attempt - 1))
            .cloned()
            .ok_or_else(|| {
                format!(
                    "previous job attempt not found: {job_id}#{}",
                    attempt - 1
                )
            })?;
        let (command, cwd, name, env) = {
            let guard = prev.read().await;
            if guard.session_id != session_id {
                return Err(format!(
                    "job {job_id} does not belong to session {session_id}"
                ));
            }
            if guard.status.is_active() {
                return Err(format!("job {job_id} is still active"));
            }
            (
                guard.command.clone(),
                guard.cwd.clone(),
                guard.name.clone(),
                guard.env.clone(),
            )
        };
        self.start_attempt(StartAttemptSpec {
            job_id: job_id.to_string(),
            session_id: session_id.to_string(),
            attempt,
            command,
            cwd,
            name,
            env,
        })
        .await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;
    use tempfile::tempdir;

    #[tokio::test]
    async fn background_job_start_poll_retry_and_cancel() {
        let dir = tempdir().expect("tempdir");
        let mgr = JobManager::new();
        let sid = "sess_1234567890123456789012";

        let started = mgr
            .start_attempt(StartAttemptSpec {
                job_id: "job_1".into(),
                session_id: sid.into(),
                attempt: 1,
                command: "echo alpha && echo beta".into(),
                cwd: dir.path().to_path_buf(),
                name: Some("demo".into()),
                env: HashMap::new(),
            })
            .await
            .expect("start job");
        assert_eq!(started["status"], "running");

        // Wait briefly for quick echo command to complete.
        let mut final_lookup = Value::Null;
        for _ in 0..200 {
            final_lookup = mgr
                .lookup_attempt(sid, "job_1", 1, 50)
                .await
                .expect("lookup");
            if final_lookup["status"] != "running" {
                break;
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
        assert_eq!(final_lookup["status"], "succeeded");
        assert_eq!(final_lookup["exit_code"], 0);
        let output = final_lookup["output"].as_str().unwrap_or("");
        assert!(output.contains("alpha") && output.contains("beta"));

        // Retry creates attempt 2 cleanly.
        let retried = mgr
            .retry_attempt(sid, "job_1", 2)
            .await
            .expect("retry job");
        assert_eq!(retried["attempt"], 2);

        // Start a long sleep job and cancel it.
        mgr.start_attempt(StartAttemptSpec {
            job_id: "job_sleep".into(),
            session_id: sid.into(),
            attempt: 1,
            command: "sleep 30".into(),
            cwd: dir.path().to_path_buf(),
            name: None,
            env: HashMap::new(),
        })
        .await
        .expect("start sleep");
        assert!(mgr.has_active_jobs_for_session(sid).await);
        let cancelled = mgr
            .cancel_attempt(sid, "job_sleep", 1)
            .await
            .expect("cancel");
        assert_eq!(cancelled["cancelled"], true);
        assert_eq!(cancelled["status"], "stopped");
    }
}
