//! L1 tracked background job RPC handlers.

use std::collections::HashMap;
use std::path::Path;

use serde_json::{json, Value};

use crate::path::resolve_path;
use crate::protocol::{ExecutorCommand, ExecutorResult};
use crate::shell::jobs::{JobManager, StartAttemptSpec};

pub async fn handle_job_start(cmd: &ExecutorCommand, jobs: &JobManager, workdir: &Path) -> ExecutorResult {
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
    let command_str = if let Some(c) = cmd.args.get("command").and_then(Value::as_str) {
        c.to_string()
    } else if let Some(code) = cmd.args.get("code").and_then(Value::as_str) {
        let escaped = code.replace('\'', "'\"'\"'");
        format!("python3 -c '{escaped}'")
    } else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "job.start_reserved requires string 'command' or 'code'",
        );
    };
    let base = workdir.to_path_buf();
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
    let cwd_display = cwd.to_string_lossy().to_string();
    let cmd_for_out = command_str.clone();
    match jobs
        .start_attempt(StartAttemptSpec {
            job_id: job_id.to_string(),
            session_id: session_id.to_string(),
            attempt: 1,
            command: command_str,
            cwd,
            name,
            env,
        })
        .await
    {
        Ok(payload) => ExecutorResult::ok(
            &cmd.id,
            json!({
                "mode": "async",
                "command": cmd_for_out,
                "cwd": cwd_display,
                "result": payload,
            }),
        ),
        Err(msg) => ExecutorResult::err(&cmd.id, "job_error", msg),
    }
}

fn build_attempt_receipt(
    session_id: &str,
    job_id: &str,
    attempt: u64,
    payload: Option<&Value>,
    state: &str,
) -> Value {
    if state != "matching" {
        return json!({
            "session_id": session_id,
            "job_id": job_id,
            "attempt": attempt,
            "state": state,
            "job": Value::Null,
            "output": Value::Null,
        });
    }
    let p = payload.cloned().unwrap_or_else(|| json!({}));
    let name = p
        .get("name")
        .and_then(Value::as_str)
        .unwrap_or(job_id)
        .to_string();
    let status = p
        .get("status")
        .and_then(Value::as_str)
        .unwrap_or("running");
    let command = p.get("command").and_then(Value::as_str).unwrap_or("");
    let cwd = p.get("cwd").and_then(Value::as_str).unwrap_or(".");
    let started_at = p.get("started_at").and_then(Value::as_f64).unwrap_or(0.0);
    let finished_at = p.get("finished_at").cloned().unwrap_or(Value::Null);
    let updated_at = finished_at.as_f64().unwrap_or(started_at);
    let output = p.get("output").and_then(Value::as_str).map(str::to_string);
    json!({
        "session_id": session_id,
        "job_id": job_id,
        "attempt": attempt,
        "state": "matching",
        "job": {
            "job_id": job_id,
            "kind": "shell",
            "name": name,
            "status": status,
            "command": command,
            "cwd": cwd,
            "session_id": session_id,
            "created_at": started_at,
            "updated_at": updated_at,
            "last_started_at": started_at,
            "completed_at": finished_at,
            "attempts": attempt,
            "exit_code": p.get("exit_code").cloned().unwrap_or(Value::Null),
        },
        "output": output,
    })
}

pub async fn handle_job_lookup(cmd: &ExecutorCommand, jobs: &JobManager) -> ExecutorResult {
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
    match jobs.lookup_attempt(session_id, job_id, attempt, lines).await {
        Ok(payload) => ExecutorResult::ok(
            &cmd.id,
            build_attempt_receipt(session_id, job_id, attempt, Some(&payload), "matching"),
        ),
        Err(_) => ExecutorResult::ok(
            &cmd.id,
            build_attempt_receipt(session_id, job_id, attempt, None, "unknown"),
        ),
    }
}


pub async fn handle_job_list_attempts(cmd: &ExecutorCommand, jobs: &JobManager) -> ExecutorResult {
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
    let payload = jobs.list_attempts(session_id, &targets).await;
    ExecutorResult::ok(&cmd.id, payload)
}


pub async fn handle_job_cancel(cmd: &ExecutorCommand, jobs: &JobManager) -> ExecutorResult {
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
    match jobs.cancel_attempt(session_id, job_id, attempt).await {
        Ok(payload) => ExecutorResult::ok(&cmd.id, payload),
        Err(msg) => ExecutorResult::err(&cmd.id, "job_not_found", msg),
    }
}


pub async fn handle_job_retry(cmd: &ExecutorCommand, jobs: &JobManager) -> ExecutorResult {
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
    let Some(attempt) = cmd.args.get("attempt").and_then(Value::as_u64) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "job.retry_reserved requires integer 'attempt'",
        );
    };
    match jobs.retry_attempt(session_id, job_id, attempt).await {
        Ok(payload) => ExecutorResult::ok(
            &cmd.id,
            build_attempt_receipt(session_id, job_id, attempt, Some(&payload), "matching"),
        ),
        Err(_) => ExecutorResult::ok(
            &cmd.id,
            build_attempt_receipt(session_id, job_id, attempt, None, "rejected"),
        ),
    }
}
/// Unified `job` companion handler (`poll`, `cancel`, `retry`, or `list_jobs`).
pub async fn handle_job_unified(cmd: &ExecutorCommand, jobs: &JobManager) -> ExecutorResult {
    let sid = cmd.session_id.as_deref().unwrap_or("");
    if let Some(ids) = cmd.args.get("poll").and_then(Value::as_array) {
        let lines = cmd.args.get("lines").and_then(Value::as_u64).unwrap_or(200) as usize;
        let mut results = Vec::new();
        for id_val in ids {
            if let Some(jid) = id_val.as_str() {
                match jobs.lookup_attempt(sid, jid, 1, lines).await {
                    Ok(v) => results.push(v),
                    Err(e) => results.push(json!({"job_id": jid, "present": false, "error": e})),
                }
            }
        }
        return ExecutorResult::ok(&cmd.id, json!({ "jobs": results }));
    }
    if let Some(ids) = cmd.args.get("cancel").and_then(Value::as_array) {
        let mut results = Vec::new();
        for id_val in ids {
            if let Some(jid) = id_val.as_str() {
                match jobs.cancel_attempt(sid, jid, 1).await {
                    Ok(mut v) => {
                        if let Some(obj) = v.as_object_mut() {
                            let cancelled = obj.get("cancelled").and_then(Value::as_bool).unwrap_or(true);
                            obj.entry("killed").or_insert(json!(cancelled));
                        }
                        results.push(v);
                    }
                    Err(e) => results.push(json!({"job_id": jid, "cancelled": false, "killed": false, "error": e})),
                }
            }
        }
        return ExecutorResult::ok(&cmd.id, json!({ "jobs": results, "cancelled": results }));
    }
    if let Some(ids) = cmd.args.get("retry").and_then(Value::as_array) {
        let mut results = Vec::new();
        for id_val in ids {
            if let Some(jid) = id_val.as_str() {
                match jobs.retry_attempt(sid, jid, 1).await {
                    Ok(v) => results.push(v),
                    Err(e) => results.push(json!({"job_id": jid, "retried": false, "error": e})),
                }
            }
        }
        return ExecutorResult::ok(&cmd.id, json!({ "jobs": results }));
    }
    let list = jobs.inventory().await;
    let filtered: Vec<_> = list
        .into_iter()
        .filter(|j| sid.is_empty() || j.session_id == sid)
        .collect();
    ExecutorResult::ok(&cmd.id, json!({ "jobs": filtered }))
}

