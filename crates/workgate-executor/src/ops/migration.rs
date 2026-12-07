//! L1 endpoint-migration.v1 handler for atomic Control URL & credential rotation.

use std::path::Path;

use serde_json::{json, Value};

use crate::profile::ExecutorProfile;
use crate::protocol::{ExecutorCommand, ExecutorResult};

pub fn migrate_profile_file(
    profile_path: &Path,
    new_control_url: &str,
    new_credential: Option<&str>,
) -> Result<(String, String), String> {
    let trimmed = new_control_url.trim().trim_end_matches('/').to_string();
    if !(trimmed.starts_with("http://") || trimmed.starts_with("https://")) {
        return Err("new_control_url must start with http:// or https://".into());
    }
    let mut profile = ExecutorProfile::from_file(profile_path)
        .map_err(|e| format!("failed to load profile: {e}"))?;
    let old_url = profile.control_url.clone();
    profile.control_url = trimmed.clone();
    if let Some(cred) = new_credential {
        if !cred.trim().is_empty() {
            profile.credential = cred.trim().to_string();
        }
    }
    profile
        .save_to_file(profile_path)
        .map_err(|e| format!("failed to save migrated profile: {e}"))?;
    Ok((old_url, trimmed))
}

pub async fn handle_endpoint_migrate(cmd: &ExecutorCommand) -> ExecutorResult {
    let Some(profile_raw) = cmd
        .args
        .get("profile_path")
        .and_then(Value::as_str)
        .map(ToOwned::to_owned)
        .or_else(|| std::env::var("WORKGATE_EXECUTOR_PROFILE").ok())
    else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "endpoint.migrate requires profile_path (or WORKGATE_EXECUTOR_PROFILE)",
        );
    };
    let Some(new_url) = cmd.args.get("control_url").and_then(Value::as_str) else {
        return ExecutorResult::err(
            &cmd.id,
            "invalid_args",
            "endpoint.migrate requires control_url",
        );
    };
    let new_cred = cmd.args.get("credential").and_then(Value::as_str);
    match migrate_profile_file(Path::new(&profile_raw), new_url, new_cred) {
        Ok((old_url, new_url)) => ExecutorResult::ok(
            &cmd.id,
            json!({
                "migrated": true,
                "old_control_url": old_url,
                "new_control_url": new_url,
                "profile_path": profile_raw,
            }),
        ),
        Err(msg) => ExecutorResult::err(&cmd.id, "migration_failed", msg),
    }
}
