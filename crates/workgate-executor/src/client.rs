//! Authenticated HTTP client for Workgate executor protocol v1.

use std::time::Duration;

use reqwest::header::{HeaderMap, HeaderValue, AUTHORIZATION};
use reqwest::redirect::Policy;
use reqwest::{Client, StatusCode};
use serde_json::json;
use thiserror::Error;

use crate::profile::ExecutorProfile;
use crate::protocol::{
    ExecutorCommand, ExecutorHeartbeatResponse, ExecutorHelloRequest,
    ExecutorHelloResponse, ExecutorResult, PairPollRequest, PairPollSuccess,
    PairStartRequest, PairStartResponse, EXECUTOR_HEARTBEAT_PATH,
    EXECUTOR_HELLO_PATH, EXECUTOR_PAIR_POLL_PATH, EXECUTOR_PAIR_START_PATH,
    EXECUTOR_POLL_PATH, EXECUTOR_RESULT_PATH, EXECUTOR_VALIDATE_PATH,
};

#[derive(Debug, Error)]
pub enum ControlError {
    #[error("HTTP client build error: {0}")]
    ClientBuild(#[source] reqwest::Error),
    #[error("invalid bearer credential header")]
    InvalidCredential,
    #[error("control {kind} transport error: {source}")]
    Transport {
        kind: &'static str,
        #[source]
        source: reqwest::Error,
    },
    #[error("control {kind} returned HTTP {status}: {body}")]
    HttpStatus {
        kind: &'static str,
        status: u16,
        body: String,
    },
    #[error("control {kind} returned invalid JSON: {source}")]
    InvalidJson {
        kind: &'static str,
        #[source]
        source: reqwest::Error,
    },
}

impl ControlError {
    pub fn is_retryable(&self) -> bool {
        match self {
            Self::Transport { .. } => true,
            Self::HttpStatus { status, .. } => {
                matches!(*status, 408 | 425 | 429) || *status >= 500
            }
            _ => false,
        }
    }
}

#[derive(Clone)]
pub struct ControlClient {
    base_url: String,
    client: Client,
}

impl ControlClient {
    pub fn new(profile: &ExecutorProfile) -> Result<Self, ControlError> {
        crate::profile::set_active_profile(profile);
        let mut headers = HeaderMap::new();
        let auth_val = HeaderValue::from_str(&format!(
            "Bearer {}",
            profile.credential
        ))
        .map_err(|_| ControlError::InvalidCredential)?;
        headers.insert(AUTHORIZATION, auth_val);

        let mut builder = Client::builder()
            .default_headers(headers)
            .redirect(Policy::none());

        let url_lower = profile.control_url.to_ascii_lowercase();
        if !url_lower.starts_with("https://")
            || url_lower.starts_with("https://localhost")
            || url_lower.starts_with("https://127.0.0.1")
            || url_lower.starts_with("https://[::1]")
        {
            builder = builder.no_proxy();
        }
        if url_lower.starts_with("https://") {
            if let Some(cert_path) = std::env::var_os("SSL_CERT_FILE")
                .or_else(|| std::env::var_os("REQUESTS_CA_BUNDLE"))
            {
                if let Ok(pem) = std::fs::read(&cert_path) {
                    if let Ok(certs) = reqwest::Certificate::from_pem_bundle(&pem) {
                        for cert in certs {
                            builder = builder.add_root_certificate(cert);
                        }
                    } else if let Ok(cert) = reqwest::Certificate::from_pem(&pem) {
                        builder = builder.add_root_certificate(cert);
                    }
                }
            }
        }

        let client = builder.build().map_err(ControlError::ClientBuild)?;
        Ok(Self {
            base_url: profile.control_url.clone(),
            client,
        })
    }

    fn url(&self, path: &str) -> String {
        format!("{}{}", self.base_url, path)
    }

    pub async fn hello(
        &self,
        request: &ExecutorHelloRequest,
    ) -> Result<ExecutorHelloResponse, ControlError> {
        let resp = self
            .client
            .post(self.url(EXECUTOR_HELLO_PATH))
            .timeout(Duration::from_secs(30))
            .json(request)
            .send()
            .await
            .map_err(|source| ControlError::Transport {
                kind: "hello",
                source,
            })?;
        if !resp.status().is_success() {
            let status = resp.status().as_u16();
            let body = resp.text().await.unwrap_or_default();
            return Err(ControlError::HttpStatus {
                kind: "hello",
                status,
                body,
            });
        }
        resp.json::<ExecutorHelloResponse>()
            .await
            .map_err(|source| ControlError::InvalidJson {
                kind: "hello",
                source,
            })
    }

    pub async fn validate(&self) -> Result<(), ControlError> {
        let resp = self
            .client
            .post(self.url(EXECUTOR_VALIDATE_PATH))
            .timeout(Duration::from_secs(30))
            .json(&json!({}))
            .send()
            .await
            .map_err(|source| ControlError::Transport {
                kind: "validate",
                source,
            })?;
        if resp.status() != StatusCode::NO_CONTENT && !resp.status().is_success()
        {
            let status = resp.status().as_u16();
            let body = resp.text().await.unwrap_or_default();
            return Err(ControlError::HttpStatus {
                kind: "validate",
                status,
                body,
            });
        }
        Ok(())
    }

    pub async fn heartbeat(
        &self,
    ) -> Result<Option<ExecutorHeartbeatResponse>, ControlError> {
        let resp = self
            .client
            .post(self.url(EXECUTOR_HEARTBEAT_PATH))
            .timeout(Duration::from_secs(30))
            .json(&json!({}))
            .send()
            .await
            .map_err(|source| ControlError::Transport {
                kind: "heartbeat",
                source,
            })?;
        if resp.status() == StatusCode::NO_CONTENT {
            return Ok(None);
        }
        if !resp.status().is_success() {
            let status = resp.status().as_u16();
            let body = resp.text().await.unwrap_or_default();
            return Err(ControlError::HttpStatus {
                kind: "heartbeat",
                status,
                body,
            });
        }
        let hint = resp
            .json::<ExecutorHeartbeatResponse>()
            .await
            .map_err(|source| ControlError::InvalidJson {
                kind: "heartbeat",
                source,
            })?;
        Ok(Some(hint))
    }

    pub async fn poll(
        &self,
        timeout_s: u64,
    ) -> Result<Option<ExecutorCommand>, ControlError> {
        let resp = self
            .client
            .post(self.url(EXECUTOR_POLL_PATH))
            .timeout(Duration::from_secs(timeout_s.max(1) + 5))
            .json(&json!({}))
            .send()
            .await
            .map_err(|source| ControlError::Transport {
                kind: "poll",
                source,
            })?;
        if resp.status() == StatusCode::NO_CONTENT {
            return Ok(None);
        }
        if !resp.status().is_success() {
            let status = resp.status().as_u16();
            let body = resp.text().await.unwrap_or_default();
            return Err(ControlError::HttpStatus {
                kind: "poll",
                status,
                body,
            });
        }
        let cmd = resp
            .json::<ExecutorCommand>()
            .await
            .map_err(|source| ControlError::InvalidJson {
                kind: "poll",
                source,
            })?;
        Ok(Some(cmd))
    }

    pub async fn submit_result(
        &self,
        result: &ExecutorResult,
    ) -> Result<(), ControlError> {
        let resp = self
            .client
            .post(self.url(EXECUTOR_RESULT_PATH))
            .timeout(Duration::from_secs(30))
            .json(result)
            .send()
            .await
            .map_err(|source| ControlError::Transport {
                kind: "result",
                source,
            })?;
        if resp.status() != StatusCode::NO_CONTENT && !resp.status().is_success()
        {
            let status = resp.status().as_u16();
            let body = resp.text().await.unwrap_or_default();
            return Err(ControlError::HttpStatus {
                kind: "result",
                status,
                body,
            });
        }
        Ok(())
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PairPollOutcome {
    Pending,
    Approved(PairPollSuccess),
    Denied,
    Expired,
}

/// Unauthenticated HTTP client for the device-style executor pairing flow.
pub struct PairingClient {
    base_url: String,
    client: Client,
}

impl PairingClient {
    pub fn new(control_url: &str) -> Result<Self, ControlError> {
        let base_url = control_url.trim_end_matches('/').to_string();
        let mut builder = Client::builder().redirect(Policy::none());
        if !base_url.to_ascii_lowercase().starts_with("https://") {
            builder = builder.no_proxy();
        }
        let client = builder.build().map_err(ControlError::ClientBuild)?;
        Ok(Self { base_url, client })
    }

    pub async fn start(
        &self,
        request: &PairStartRequest,
    ) -> Result<PairStartResponse, ControlError> {
        let resp = self
            .client
            .post(format!("{}{}", self.base_url, EXECUTOR_PAIR_START_PATH))
            .timeout(Duration::from_secs(30))
            .json(request)
            .send()
            .await
            .map_err(|source| ControlError::Transport {
                kind: "pair-start",
                source,
            })?;
        if !resp.status().is_success() {
            let status = resp.status().as_u16();
            let body = resp.text().await.unwrap_or_default();
            return Err(ControlError::HttpStatus {
                kind: "pair-start",
                status,
                body,
            });
        }
        resp.json::<PairStartResponse>()
            .await
            .map_err(|source| ControlError::InvalidJson {
                kind: "pair-start",
                source,
            })
    }

    pub async fn poll(
        &self,
        device_code: &str,
    ) -> Result<PairPollOutcome, ControlError> {
        let resp = self
            .client
            .post(format!("{}{}", self.base_url, EXECUTOR_PAIR_POLL_PATH))
            .timeout(Duration::from_secs(30))
            .json(&PairPollRequest {
                device_code: device_code.to_string(),
            })
            .send()
            .await
            .map_err(|source| ControlError::Transport {
                kind: "pair-poll",
                source,
            })?;
        if resp.status().is_success() {
            let success = resp
                .json::<PairPollSuccess>()
                .await
                .map_err(|source| ControlError::InvalidJson {
                    kind: "pair-poll",
                    source,
                })?;
            return Ok(PairPollOutcome::Approved(success));
        }
        let status = resp.status().as_u16();
        let body = resp.text().await.unwrap_or_default();
        if let Ok(val) = serde_json::from_str::<serde_json::Value>(&body) {
            match val["error"]["code"].as_str() {
                Some("pairing_pending") => return Ok(PairPollOutcome::Pending),
                Some("pairing_denied") => return Ok(PairPollOutcome::Denied),
                Some("pairing_expired") => return Ok(PairPollOutcome::Expired),
                _ => {}
            }
        }
        Err(ControlError::HttpStatus {
            kind: "pair-poll",
            status,
            body,
        })
    }
}
