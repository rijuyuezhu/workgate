//! Workgate executor protocol v1 wire models.
//!
//! Mirrors `packages/workgate-protocol/src/workgate/protocol/executor.py`
//! and the exported JSON Schema contract.

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

pub const EXECUTOR_PAIR_START_PATH: &str = "/executor/v1/pair/start";
pub const EXECUTOR_PAIR_POLL_PATH: &str = "/executor/v1/pair/poll";
pub const EXECUTOR_HELLO_PATH: &str = "/executor/v1/hello";
pub const EXECUTOR_VALIDATE_PATH: &str = "/executor/v1/validate";
pub const EXECUTOR_HEARTBEAT_PATH: &str = "/executor/v1/heartbeat";
pub const EXECUTOR_POLL_PATH: &str = "/executor/v1/poll";
pub const EXECUTOR_RESULT_PATH: &str = "/executor/v1/result";

pub const EXECUTOR_CAPABILITY_SESSIONS: &str = "sessions.v1";

pub const SESSION_CREATE_OP: &str = "session.create";
pub const SESSION_LOOKUP_OP: &str = "session.lookup";
pub const SESSION_TERMINATE_OP: &str = "session.terminate";
pub const SESSION_CHANGE_WORKDIR_OP: &str = "session.change_workdir";
pub const JOB_START_RESERVED_OP: &str = "job.start_reserved";
pub const JOB_RETRY_RESERVED_OP: &str = "job.retry_reserved";
pub const JOB_LOOKUP_ATTEMPT_OP: &str = "job.lookup_attempt";
pub const JOB_LIST_ATTEMPTS_OP: &str = "job.list_attempts";
pub const JOB_CANCEL_ATTEMPT_OP: &str = "job.cancel_attempt";
pub const SHELL_START_RESERVED_OP: &str = "shell.start_reserved";
pub const SHELL_LOOKUP_RESERVED_OP: &str = "shell.lookup_reserved";

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum ExecutorRuntimeOwnership {
    #[serde(rename = "control-managed")]
    ControlManaged,
    #[serde(rename = "self-contained")]
    SelfContained,
    #[serde(rename = "external-package")]
    ExternalPackage,
    #[serde(rename = "source")]
    Source,
    #[serde(rename = "unknown")]
    Unknown,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ExecutorRuntimeSummary {
    pub workgate_version: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub build: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub platform: Option<String>,
    pub ownership: ExecutorRuntimeOwnership,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SessionInventorySummary {
    pub session_id: String,
    pub workdir: String,
    pub last_active_at: Option<f64>,
    pub has_persistent_shells: bool,
    pub has_active_jobs: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ShellInventorySummary {
    pub shell_id: String,
    pub session_id: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct JobInventorySummary {
    pub job_id: String,
    pub session_id: String,
    pub status: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TrustedOverlay {
    pub provider: String,
    pub tailnet_id: String,
    pub ipv4: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ExecutorHelloRequest {
    pub runtime: ExecutorRuntimeSummary,
    pub capabilities: Vec<String>,
    pub overlay: Option<TrustedOverlay>,
    pub boot_id: Option<String>,
    pub default_workdir: String,
    pub sessions: Vec<SessionInventorySummary>,
    pub shells: Vec<ShellInventorySummary>,
    pub jobs: Vec<JobInventorySummary>,
    pub connected_control_url: Option<String>,
    pub endpoint_migration_ready: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ExecutorHelloResponse {
    pub heartbeat_interval_s: u64,
    pub offline_after_s: u64,
    pub poll_timeout_s: u64,
    pub required_workgate_version: String,
    pub runtime_update_required: bool,
    #[serde(default)]
    pub endpoint_migration: Option<Value>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ExecutorHeartbeatResponse {
    pub required_workgate_version: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ExecutorCommand {
    pub id: String,
    pub op: String,
    #[serde(default)]
    pub session_id: Option<String>,
    #[serde(default)]
    pub args: Map<String, Value>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct OperationError {
    pub code: String,
    pub message: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub data: Option<Map<String, Value>>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ExecutorResult {
    pub id: String,
    pub ok: bool,
    pub result: Option<Value>,
    pub error: Option<OperationError>,
}

impl ExecutorResult {
    pub fn ok(id: impl Into<String>, result: Value) -> Self {
        Self {
            id: id.into(),
            ok: true,
            result: Some(result),
            error: None,
        }
    }

    pub fn err(
        id: impl Into<String>,
        code: impl Into<String>,
        message: impl Into<String>,
    ) -> Self {
        Self {
            id: id.into(),
            ok: false,
            result: None,
            error: Some(OperationError {
                code: code.into(),
                message: message.into(),
                data: None,
            }),
        }
    }

    pub fn err_typed(
        id: impl Into<String>,
        error_type: impl Into<String>,
        message: impl Into<String>,
    ) -> Self {
        let et = error_type.into();
        let msg = message.into();
        Self {
            id: id.into(),
            ok: false,
            result: None,
            error: Some(OperationError {
                code: "operation_failed".to_string(),
                message: msg.clone(),
                data: serde_json::json!({ "error_type": et, "message": msg })
                    .as_object()
                    .cloned(),
            }),
        }
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct PairingExecutorMetadata {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub hostname: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub platform: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub build: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PairStartRequest {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub requested_name: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub existing_executor_id: Option<String>,
    pub metadata: PairingExecutorMetadata,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PairStartResponse {
    pub device_code: String,
    pub user_code: String,
    pub verification_uri: String,
    pub expires_in: u64,
    pub poll_interval: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PairPollRequest {
    pub device_code: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PairPollSuccess {
    pub executor_id: String,
    pub credential: String,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hello_request_serializes_with_expected_wire_keys() {
        let req = ExecutorHelloRequest {
            runtime: ExecutorRuntimeSummary {
                workgate_version: "6.0.0a3".to_string(),
                build: Some("rust-native-0.1.0".to_string()),
                platform: Some("linux-x86_64".to_string()),
                ownership: ExecutorRuntimeOwnership::SelfContained,
            },
            capabilities: vec![EXECUTOR_CAPABILITY_SESSIONS.to_string()],
            overlay: None,
            boot_id: None,
            default_workdir: "/tmp".to_string(),
            sessions: vec![],
            shells: vec![],
            jobs: vec![],
            connected_control_url: Some("http://127.0.0.1:8000".to_string()),
            endpoint_migration_ready: false,
        };
        let value = serde_json::to_value(&req).expect("serialize hello");
        assert_eq!(value["runtime"]["ownership"], "self-contained");
        assert_eq!(value["capabilities"][0], "sessions.v1");
        assert_eq!(value["default_workdir"], "/tmp");
        assert_eq!(value["endpoint_migration_ready"], false);
    }

    #[test]
    fn executor_result_matches_ok_and_error_shapes() {
        let ok = ExecutorResult::ok("cmd_1", serde_json::json!({"stdout": "hi"}));
        let ok_val = serde_json::to_value(&ok).expect("serialize ok");
        assert_eq!(ok_val["ok"], true);
        assert!(ok_val["error"].is_null());
        assert_eq!(ok_val["result"]["stdout"], "hi");

        let err = ExecutorResult::err("cmd_2", "invalid_args", "missing path");
        let err_val = serde_json::to_value(&err).expect("serialize err");
        assert_eq!(err_val["ok"], false);
        assert!(err_val["result"].is_null());
        assert_eq!(err_val["error"]["code"], "invalid_args");
    }
}
