//! Executor connection profile loading and normalization.

use std::fs;
use std::path::Path;

use serde::{Deserialize, Serialize};
use thiserror::Error;

const MAX_PROFILE_BYTES: u64 = 16 * 1024;

#[derive(Debug, Error)]
pub enum ProfileError {
    #[error("failed to read profile: {0}")]
    Io(#[from] std::io::Error),
    #[error("profile exceeds maximum allowed size ({0} bytes)")]
    TooLarge(u64),
    #[error("failed to parse profile JSON: {0}")]
    Json(#[from] serde_json::Error),
    #[error("invalid profile: {0}")]
    Invalid(String),
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ExecutorProfile {
    pub version: u8,
    pub control_url: String,
    pub executor_id: String,
    pub credential: String,
}

impl ExecutorProfile {
    pub fn from_file(path: &Path) -> Result<Self, ProfileError> {
        let meta = fs::metadata(path)?;
        if meta.len() > MAX_PROFILE_BYTES {
            return Err(ProfileError::TooLarge(meta.len()));
        }
        let raw = fs::read_to_string(path)?;
        let mut profile: Self = serde_json::from_str(&raw)?;
        profile.normalize_and_validate()?;
        Ok(profile)
    }

    pub fn from_parts(
        control_url: String,
        executor_id: String,
        credential: String,
    ) -> Result<Self, ProfileError> {
        let mut profile = Self {
            version: 1,
            control_url,
            executor_id,
            credential,
        };
        profile.normalize_and_validate()?;
        Ok(profile)
    }

    pub fn save_to_file(&self, path: &Path) -> Result<(), ProfileError> {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                let _ = fs::set_permissions(
                    parent,
                    fs::Permissions::from_mode(0o700),
                );
            }
        }
        let mut payload = serde_json::to_string_pretty(self)?;
        payload.push('\n');
        let tmp_path = path.with_extension("json.tmp");
        fs::write(&tmp_path, payload.as_bytes())?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = fs::set_permissions(
                &tmp_path,
                fs::Permissions::from_mode(0o600),
            );
        }
        fs::rename(&tmp_path, path)?;
        Ok(())
    }

    fn normalize_and_validate(&mut self) -> Result<(), ProfileError> {
        if self.version != 1 {
            return Err(ProfileError::Invalid(format!(
                "unsupported profile version: {}",
                self.version
            )));
        }
        self.control_url = self.control_url.trim_end_matches('/').to_string();
        if !(self.control_url.starts_with("http://")
            || self.control_url.starts_with("https://"))
        {
            return Err(ProfileError::Invalid(
                "control_url must start with http:// or https://".to_string(),
            ));
        }
        if self.executor_id.is_empty() {
            return Err(ProfileError::Invalid(
                "executor_id must not be empty".to_string(),
            ));
        }
        if self.credential.is_empty() {
            return Err(ProfileError::Invalid(
                "credential must not be empty".to_string(),
            ));
        }
        Ok(())
    }
}

static ACTIVE_PROFILE: std::sync::RwLock<Option<ExecutorProfile>> = std::sync::RwLock::new(None);

pub fn set_active_profile(profile: &ExecutorProfile) {
    if let Ok(mut g) = ACTIVE_PROFILE.write() {
        *g = Some(profile.clone());
    }
}

pub fn active_profile() -> Option<ExecutorProfile> {
    ACTIVE_PROFILE.read().ok().and_then(|g| g.clone())
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[test]
    fn loads_valid_profile_and_trims_trailing_slash() {
        let dir = tempdir().expect("tempdir");
        let path = dir.path().join("profile.json");
        fs::write(
            &path,
            r#"{
                "version": 1,
                "control_url": "http://127.0.0.1:8765/",
                "executor_id": "exec_1234567890123456789012",
                "credential": "wgex_secret_token"
            }"#,
        )
        .expect("write profile");

        let profile = ExecutorProfile::from_file(&path).expect("load profile");
        assert_eq!(profile.control_url, "http://127.0.0.1:8765");
        assert_eq!(profile.executor_id, "exec_1234567890123456789012");
    }

    #[test]
    fn rejects_invalid_scheme() {
        let err = ExecutorProfile::from_parts(
            "ftp://example.com".into(),
            "exec_1".into(),
            "cred".into(),
        )
        .unwrap_err();
        assert!(err.to_string().contains("http://"));
    }
}
