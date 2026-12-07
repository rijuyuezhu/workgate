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
                "mode": "job",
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
    retry_key: Option<&str>,
    payload: Option<&Value>,
    state: &str,
) -> Value {
    if state != "matching" {
        return json!({
            "session_id": session_id,
            "job_id": job_id,
            "attempt": attempt,
            "retry_key": retry_key,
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
        "retry_key": retry_key,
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
    let Some(job_id) = cmd.args.get("job_id").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "job.lookup_attempt requires string 'job_id'",
        );
    };
    let attempt = cmd.args.get("attempt").and_then(Value::as_u64).unwrap_or(1);
    let retry_key = cmd.args.get("retry_key").and_then(Value::as_str);
    let lines = cmd.args.get("lines").and_then(Value::as_u64).unwrap_or(200) as usize;
    let state = jobs
        .attempt_state(session_id, job_id, attempt, retry_key)
        .await;
    if state == "superseded" || (state == "unknown" && retry_key.is_some()) {
        return ExecutorResult::ok(
            &cmd.id,
            build_attempt_receipt(session_id, job_id, attempt, retry_key, None, state),
        );
    }
    match jobs.lookup_attempt(session_id, job_id, attempt, lines).await {
        Ok(payload) => ExecutorResult::ok(
            &cmd.id,
            build_attempt_receipt(session_id, job_id, attempt, retry_key, Some(&payload), "matching"),
        ),
        Err(_) => ExecutorResult::ok(
            &cmd.id,
            build_attempt_receipt(session_id, job_id, attempt, retry_key, None, "unknown"),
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
    let Some(raw_attempts) = cmd.args.get("attempts").and_then(Value::as_array) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "job.list_attempts requires array 'attempts'",
        );
    };
    let mut receipts = Vec::with_capacity(raw_attempts.len());
    for item in raw_attempts {
        if let (Some(jid), Some(att)) = (
            item.get("job_id").and_then(Value::as_str),
            item.get("attempt").and_then(Value::as_u64),
        ) {
            let rk = item.get("retry_key").and_then(Value::as_str);
            let state = jobs.attempt_state(session_id, jid, att, rk).await;
            if state == "matching" {
                if let Ok(mut v) = jobs.lookup_attempt(session_id, jid, att, 0).await {
                    if let Some(obj) = v.as_object_mut() {
                        obj.remove("output");
                    }
                    receipts.push(build_attempt_receipt(
                        session_id,
                        jid,
                        att,
                        rk,
                        Some(&v),
                        "matching",
                    ));
                }
            }
        }
    }
    ExecutorResult::ok(&cmd.id, json!({ "receipts": receipts }))
}

pub async fn handle_job_cancel(cmd: &ExecutorCommand, jobs: &JobManager) -> ExecutorResult {
    let Some(session_id) = cmd.session_id.as_deref() else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "job.cancel_attempt requires session_id",
        );
    };
    let Some(job_id) = cmd.args.get("job_id").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "job.cancel_attempt requires string 'job_id'",
        );
    };
    let attempt = cmd.args.get("attempt").and_then(Value::as_u64).unwrap_or(1);
    let retry_key = cmd.args.get("retry_key").and_then(Value::as_str);
    let state = jobs
        .attempt_state(session_id, job_id, attempt, retry_key)
        .await;
    if state != "matching" {
        let mut receipt =
            build_attempt_receipt(session_id, job_id, attempt, retry_key, None, state);
        if let Some(obj) = receipt.as_object_mut() {
            obj.insert("stop".into(), Value::Null);
        }
        return ExecutorResult::ok(&cmd.id, receipt);
    }
    match jobs.cancel_attempt(session_id, job_id, attempt).await {
        Ok(cancel_val) => {
            let killed = cancel_val
                .get("cancelled")
                .and_then(Value::as_bool)
                .unwrap_or(true);
            match jobs.lookup_attempt(session_id, job_id, attempt, 0).await {
                Ok(job_payload) => {
                    let mut receipt = build_attempt_receipt(
                        session_id,
                        job_id,
                        attempt,
                        retry_key,
                        Some(&job_payload),
                        "matching",
                    );
                    let job_obj = receipt.get("job").cloned().unwrap_or(Value::Null);
                    if let Some(obj) = receipt.as_object_mut() {
                        obj.insert(
                            "stop".into(),
                            json!({
                                "job": job_obj,
                                "killed": killed,
                                "stderr": "",
                            }),
                        );
                    }
                    ExecutorResult::ok(&cmd.id, receipt)
                }
                Err(_) => {
                    let mut receipt = build_attempt_receipt(
                        session_id, job_id, attempt, retry_key, None, "unknown",
                    );
                    if let Some(obj) = receipt.as_object_mut() {
                        obj.insert("stop".into(), Value::Null);
                    }
                    ExecutorResult::ok(&cmd.id, receipt)
                }
            }
        }
        Err(_) => {
            let mut receipt =
                build_attempt_receipt(session_id, job_id, attempt, retry_key, None, "unknown");
            if let Some(obj) = receipt.as_object_mut() {
                obj.insert("stop".into(), Value::Null);
            }
            ExecutorResult::ok(&cmd.id, receipt)
        }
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
    let Some(job_id) = cmd.args.get("job_id").and_then(Value::as_str) else {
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
    let retry_key = cmd.args.get("retry_key").and_then(Value::as_str);
    let current_state = jobs
        .attempt_state(session_id, job_id, attempt, retry_key)
        .await;
    if current_state != "unknown" {
        return ExecutorResult::ok(
            &cmd.id,
            build_attempt_receipt(session_id, job_id, attempt, retry_key, None, "rejected"),
        );
    }
    match jobs.retry_attempt(session_id, job_id, attempt).await {
        Ok(payload) => {
            jobs.set_retry_key(job_id, attempt, retry_key.map(str::to_string))
                .await;
            let full = jobs
                .lookup_attempt(session_id, job_id, attempt, 0)
                .await
                .unwrap_or(payload);
            ExecutorResult::ok(
                &cmd.id,
                build_attempt_receipt(
                    session_id,
                    job_id,
                    attempt,
                    retry_key,
                    Some(&full),
                    "matching",
                ),
            )
        }
        Err(_) => ExecutorResult::ok(
            &cmd.id,
            build_attempt_receipt(session_id, job_id, attempt, retry_key, None, "rejected"),
        ),
    }
}
/// Unified `job` companion handler (`poll`, `cancel`, `retry`, or `list_jobs`).
pub async fn handle_job_unified(cmd: &ExecutorCommand, jobs: &JobManager) -> ExecutorResult {
    let sid = cmd.session_id.as_deref().unwrap_or("");
    if let Some(ids) = cmd.args.get("poll").and_then(Value::as_array) {
        let lines = cmd.args.get("lines").and_then(Value::as_u64).unwrap_or(200) as usize;
        let mut results = Vec::new();
        let mut outputs = Vec::new();
        for id_val in ids {
            if let Some(jid) = id_val.as_str() {
                let att = jobs.latest_attempt(sid, jid).await;
                match jobs.lookup_attempt(sid, jid, att, lines).await {
                    Ok(v) => {
                        let out_text = v.get("output").and_then(Value::as_str).unwrap_or("").to_string();
                        outputs.push(json!({
                            "job": v,
                            "output": out_text,
                            "message": null,
                        }));
                        results.push(v);
                    }
                    Err(e) => results.push(json!({"job_id": jid, "present": false, "error": e})),
                }
            }
        }
        return ExecutorResult::ok(&cmd.id, json!({ "operation": "poll", "outputs": outputs, "jobs": results }));
    }
    if let Some(ids) = cmd.args.get("cancel").and_then(Value::as_array) {
        let mut cancelled_items = Vec::new();
        for id_val in ids {
            if let Some(jid) = id_val.as_str() {
                let att = jobs.latest_attempt(sid, jid).await;
                let killed = match jobs.cancel_attempt(sid, jid, att).await {
                    Ok(v) => v.get("cancelled").and_then(Value::as_bool).unwrap_or(true),
                    Err(_) => false,
                };
                if let Ok(job_info) = jobs.lookup_attempt(sid, jid, att, 0).await {
                    cancelled_items.push(json!({
                        "job": job_info,
                        "killed": killed,
                        "stderr": "",
                    }));
                }
            }
        }
        return ExecutorResult::ok(&cmd.id, json!({ "operation": "cancel", "cancelled": cancelled_items }));
    }
    if let Some(ids) = cmd.args.get("retry").and_then(Value::as_array) {
        let mut retried_items = Vec::new();
        for id_val in ids {
            if let Some(jid) = id_val.as_str() {
                let next_att = jobs.latest_attempt(sid, jid).await + 1;
                if jobs.retry_attempt(sid, jid, next_att).await.is_ok() {
                    if let Ok(job_info) = jobs.lookup_attempt(sid, jid, next_att, 0).await {
                        retried_items.push(job_info);
                    }
                }
            }
        }
        return ExecutorResult::ok(&cmd.id, json!({ "operation": "retry", "retried": retried_items }));
    }
    let list = jobs.inventory().await;
    let mut detailed = Vec::new();
    for j in list {
        if !sid.is_empty() && j.session_id != sid {
            continue;
        }
        let att = jobs.latest_attempt(&j.session_id, &j.job_id).await;
        if let Ok(mut v) = jobs.lookup_attempt(&j.session_id, &j.job_id, att, 0).await {
            if let Some(obj) = v.as_object_mut() {
                obj.entry("name").or_insert(json!(""));
                obj.entry("attempts").or_insert(json!(1));
                let created = obj.get("created_at").cloned().unwrap_or(json!(0.0));
                obj.entry("updated_at").or_insert(created);
            }
            detailed.push(v);
        }
    }
    ExecutorResult::ok(&cmd.id, json!({ "operation": "list", "jobs": detailed }))
}

