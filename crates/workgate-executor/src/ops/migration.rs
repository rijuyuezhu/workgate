//! L1 endpoint-migration.v1 mutual HMAC-SHA256 proof and atomic profile rotation.

use std::path::Path;
use std::time::Duration;

use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use crate::profile::ExecutorProfile;
use crate::protocol::{ExecutorCommand, ExecutorResult};

pub const EXECUTOR_ENDPOINT_PROOF_PATH: &str = "/executor/v1/endpoint-proof";
const ENDPOINT_PROOF_DOMAIN: &str = "workgate-executor-endpoint-v1";

fn hex_encode(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        use std::fmt::Write;
        let _ = write!(out, "{b:02x}");
    }
    out
}

/// Pure-Rust RFC 2104 HMAC-SHA256 returning lowercase 64-char hex.
pub fn hmac_sha256_hex(key: &[u8], msg: &[u8]) -> String {
    const BLOCK_SIZE: usize = 64;
    let mut k_block = [0u8; BLOCK_SIZE];
    if key.len() > BLOCK_SIZE {
        let digest = Sha256::digest(key);
        k_block[..32].copy_from_slice(&digest);
    } else {
        k_block[..key.len()].copy_from_slice(key);
    }
    let mut ipad = [0x36u8; BLOCK_SIZE];
    let mut opad = [0x5cu8; BLOCK_SIZE];
    for i in 0..BLOCK_SIZE {
        ipad[i] ^= k_block[i];
        opad[i] ^= k_block[i];
    }
    let mut inner = Sha256::new();
    inner.update(ipad);
    inner.update(msg);
    let inner_hash = inner.finalize();

    let mut outer = Sha256::new();
    outer.update(opad);
    outer.update(inner_hash);
    hex_encode(&outer.finalize())
}

pub fn constant_time_eq(a: &str, b: &str) -> bool {
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for (x, y) in a.as_bytes().iter().zip(b.as_bytes().iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

/// Matches Python `executor_credential_verifier(credential)`.
pub fn executor_credential_verifier(credential: &str) -> String {
    let digest = Sha256::digest(credential.as_bytes());
    format!("sha256:{}", hex_encode(&digest))
}

/// Matches Python `endpoint_identity_proof(verifier, executor_id, origin, nonce, role)`.
pub fn endpoint_identity_proof(
    verifier: &str,
    executor_id: &str,
    origin: &str,
    nonce: &str,
    role: &str,
) -> String {
    let payload = json!([ENDPOINT_PROOF_DOMAIN, role, executor_id, origin, nonce]);
    let message = serde_json::to_string(&payload).unwrap_or_default();
    hmac_sha256_hex(verifier.as_bytes(), message.as_bytes())
}

/// Validates and normalizes an HTTPS origin without credentials, path, or query.
pub fn normalize_https_origin(value: &str) -> Result<String, String> {
    if value.is_empty()
        || value.len() > 512
        || !value.is_ascii()
        || value.bytes().any(|b| b < 33 || b == b'\\' || b == b'?' || b == b'#')
    {
        return Err("executor migration requires a strict HTTPS origin".into());
    }
    let rest = value
        .strip_prefix("https://")
        .ok_or_else(|| "executor migration requires an HTTPS origin".to_string())?;
    let host_port = rest.strip_suffix('/').unwrap_or(rest);
    if host_port.is_empty()
        || host_port.contains('/')
        || host_port.contains('@')
        || host_port.contains('%')
    {
        return Err("executor migration origin must not contain credentials or path".into());
    }
    let (host_raw, port_opt) = if host_port.starts_with('[') {
        let end = host_port
            .find(']')
            .ok_or_else(|| "invalid IPv6 host in origin".to_string())?;
        let host = &host_port[..=end];
        let rem = &host_port[end + 1..];
        let port = if let Some(p) = rem.strip_prefix(':') {
            Some(p.parse::<u16>().map_err(|_| "invalid port".to_string())?)
        } else if rem.is_empty() {
            None
        } else {
            return Err("invalid host suffix".into());
        };
        (host.to_ascii_lowercase(), port)
    } else if let Some((h, p)) = host_port.rsplit_once(':') {
        let port = p.parse::<u16>().map_err(|_| "invalid port".to_string())?;
        (h.to_ascii_lowercase(), Some(port))
    } else {
        (host_port.to_ascii_lowercase(), None)
    };
    if host_raw.is_empty() || port_opt == Some(0) {
        return Err("invalid host or port in origin".into());
    }
    if !host_raw.starts_with('[')
        && !host_raw
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'.' || b == b'-')
    {
        return Err("invalid executor migration host".into());
    }
    let suffix = match port_opt {
        None | Some(443) => String::new(),
        Some(p) => format!(":{p}"),
    };
    Ok(format!("https://{host_raw}{suffix}"))
}

fn random_hex64() -> String {
    use std::collections::hash_map::RandomState;
    use std::hash::{BuildHasher, Hasher};
    use std::sync::atomic::{AtomicU64, Ordering};
    static SEQ: AtomicU64 = AtomicU64::new(1);

    let mut bytes = [0u8; 32];
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    let mut h = Sha256::new();
    h.update(now.to_le_bytes());
    h.update(std::process::id().to_le_bytes());
    h.update(SEQ.fetch_add(1, Ordering::Relaxed).to_le_bytes());
    for _ in 0..4 {
        let mut rh = RandomState::new().build_hasher();
        rh.write_u64(SEQ.fetch_add(1, Ordering::Relaxed));
        h.update(rh.finish().to_le_bytes());
    }
    bytes.copy_from_slice(&h.finalize());
    hex_encode(&bytes)
}

/// Executes the unauthenticated mutual HMAC-SHA256 handshake against `{target}/executor/v1/endpoint-proof`.
pub async fn verify_endpoint_proof_http(
    target_url: &str,
    executor_id: &str,
    credential: &str,
    allow_http_loopback: bool,
) -> Result<String, String> {
    let origin = if allow_http_loopback && target_url.starts_with("http://127.0.0.1:") {
        target_url.trim_end_matches('/').to_string()
    } else {
        normalize_https_origin(target_url)?
    };
    let verifier = executor_credential_verifier(credential);
    let nonce = random_hex64();
    let exec_proof = endpoint_identity_proof(&verifier, executor_id, &origin, &nonce, "executor");
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(10))
        .build()
        .map_err(|e| format!("http client build failed: {e}"))?;
    let resp = client
        .post(format!("{origin}{EXECUTOR_ENDPOINT_PROOF_PATH}"))
        .json(&json!({
            "executor_id": executor_id,
            "origin": origin,
            "nonce": nonce,
            "proof": exec_proof,
        }))
        .send()
        .await
        .map_err(|e| format!("endpoint-proof request failed: {e}"))?;
    if !resp.status().is_success() {
        return Err(format!("endpoint-proof rejected with HTTP {}", resp.status()));
    }
    let body: Value = resp
        .json()
        .await
        .map_err(|e| format!("invalid endpoint-proof JSON: {e}"))?;
    let got = body
        .get("proof")
        .and_then(Value::as_str)
        .ok_or_else(|| "endpoint-proof response missing proof".to_string())?;
    let expected = endpoint_identity_proof(&verifier, executor_id, &origin, &nonce, "control");
    if !constant_time_eq(got, &expected) {
        return Err("control endpoint identity proof mismatch".into());
    }
    Ok(origin)
}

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
