//! Workgate native Rust executor library.

// L0 — Core & wire protocol
pub mod path;
pub mod profile;
pub mod protocol;

// L1 — Domain services
pub mod agent_bridge;
pub mod browser;
pub mod fs;
pub mod gui;
pub mod ops;
pub mod search;
pub mod session_orientation;
pub mod shell;
pub mod transfer;

// L2 — Runtime orchestration
pub mod client;
pub mod dispatch;
pub mod session;

use std::path::PathBuf;
use std::time::Duration;

use tokio::sync::watch;
use tracing::{error, info, warn};

use crate::client::{ControlClient, ControlError};
use crate::dispatch::Dispatcher;
use crate::profile::ExecutorProfile;
use crate::protocol::{
    ExecutorHelloRequest, ExecutorRuntimeOwnership, ExecutorRuntimeSummary,
    EXECUTOR_CAPABILITY_SESSIONS,
};

pub const DEFAULT_WORKGATE_VERSION: &str = "6.0.0a2";

pub fn runtime_platform() -> String {
    format!("{}-{}", std::env::consts::OS, std::env::consts::ARCH)
}

pub async fn build_hello_request(
    profile: &ExecutorProfile,
    dispatcher: &Dispatcher,
    workgate_version: &str,
) -> ExecutorHelloRequest {
    ExecutorHelloRequest {
        runtime: ExecutorRuntimeSummary {
            workgate_version: workgate_version.to_string(),
            build: Some(format!("rust-native-{}", env!("CARGO_PKG_VERSION"))),
            platform: Some(runtime_platform()),
            ownership: ExecutorRuntimeOwnership::SelfContained,
        },
        capabilities: {
            let mut caps = vec![
                EXECUTOR_CAPABILITY_SESSIONS.to_string(),
                "endpoint-migration.v1".to_string(),
            ];
            if crate::browser::find_chromium_binary().is_some() {
                caps.push("browser.v1".to_string());
            }
            if crate::gui::gui_available() {
                caps.push("gui.v1".to_string());
            }
            caps
        },
        overlay: crate::ops::discover_trusted_overlay(),
        boot_id: None,
        default_workdir: dispatcher
            .default_workdir()
            .to_string_lossy()
            .into_owned(),
        sessions: dispatcher.session_inventory().await,
        shells: dispatcher.shell_inventory(),
        jobs: dispatcher.job_inventory().await,
        connected_control_url: Some(profile.control_url.clone()),
        endpoint_migration_ready: std::env::var_os("WORKGATE_EXECUTOR_PROFILE").is_some(),
    }
}

/// Run the authenticated hello -> heartbeat + long-poll -> dispatch loop until
/// `shutdown_rx` signals `true` or a non-retryable auth error occurs.
pub async fn run_executor(
    mut profile: ExecutorProfile,
    default_workdir: PathBuf,
    workgate_version: String,
    mut shutdown_rx: watch::Receiver<bool>,
) -> Result<(), ControlError> {
    let mut client = ControlClient::new(&profile)?;
    let dispatcher = Dispatcher::new(default_workdir);
    let outbox = crate::ops::ResultOutbox::new(crate::ops::ResultOutbox::default_dir());
    let mut backoff_s = 1u64;

    loop {
        if *shutdown_rx.borrow() {
            info!("shutdown requested before hello");
            return Ok(());
        }

        let hello_req =
            build_hello_request(&profile, &dispatcher, &workgate_version).await;
        let hello_resp = match client.hello(&hello_req).await {
            Ok(resp) => {
                backoff_s = 1;
                info!(
                    executor_id = %profile.executor_id,
                    heartbeat_interval_s = resp.heartbeat_interval_s,
                    poll_timeout_s = resp.poll_timeout_s,
                    "connected to workgate control"
                );
                resp
            }
            Err(err) if err.is_retryable() => {
                warn!(error = %err, backoff_s, "hello failed; retrying");
                tokio::select! {
                    _ = tokio::time::sleep(Duration::from_secs(backoff_s)) => {}
                    _ = shutdown_rx.changed() => return Ok(()),
                }
                backoff_s = (backoff_s * 2).min(30);
                continue;
            }
            Err(err) => {
                error!(error = %err, "fatal hello error");
                return Err(err);
            }
        };

        if let Some(offer) = hello_resp.endpoint_migration.as_ref() {
            let offer_eid = offer.get("executor_id").and_then(|v| v.as_str());
            let target = offer.get("target").and_then(|v| v.as_str());
            if let (Some(eid), Some(target_url)) = (offer_eid, target) {
                if eid == profile.executor_id {
                    match crate::ops::verify_endpoint_proof_http(
                        target_url,
                        &profile.executor_id,
                        &profile.credential,
                        false,
                    )
                    .await
                    {
                        Ok(origin) => {
                            if let Ok(profile_path) = std::env::var("WORKGATE_EXECUTOR_PROFILE") {
                                if let Err(err) = crate::ops::migrate_profile_file(
                                    std::path::Path::new(&profile_path),
                                    &origin,
                                    None,
                                ) {
                                    warn!(error = %err, "failed to persist migrated profile");
                                }
                            }
                            profile.control_url = origin.clone();
                            client = ControlClient::new(&profile)?;
                            info!(new_control_url = %origin, "endpoint-migration.v1 verified and applied");
                            continue;
                        }
                        Err(err) => {
                            warn!(error = %err, target = %target_url, "endpoint-migration.v1 proof failed; staying on current control");
                        }
                    }
                }
            }
        }

        let (rehello_tx, mut rehello_rx) = watch::channel(false);

        // Spawn heartbeat loop for this connection epoch.
        let hb_client = client.clone();
        let hb_interval = Duration::from_secs(hello_resp.heartbeat_interval_s.max(1));
        let mut hb_shutdown = shutdown_rx.clone();
        let hb_rehello_tx = rehello_tx.clone();
        let hb_handle = tokio::spawn(async move {
            let mut ticker = tokio::time::interval(hb_interval);
            ticker.tick().await; // skip immediate tick right after hello
            loop {
                tokio::select! {
                    _ = ticker.tick() => {
                        match hb_client.heartbeat().await {
                            Ok(None) => {}
                            Ok(Some(hint)) => {
                                info!(
                                    required_version = %hint.required_workgate_version,
                                    "heartbeat requested re-hello"
                                );
                                let _ = hb_rehello_tx.send(true);
                                break;
                            }
                            Err(err) => {
                                warn!(error = %err, "heartbeat failed; triggering re-hello");
                                let _ = hb_rehello_tx.send(true);
                                break;
                            }
                        }
                    }
                    _ = hb_shutdown.changed() => break,
                }
            }
        });

        // Drain any unacknowledged results persisted in the disk outbox.
        for pending in outbox.pending() {
            if client.submit_result(&pending).await.is_ok() {
                outbox.ack(&pending.id);
            }
        }

        // Main long-poll & dispatch loop for this connection epoch.
        let poll_timeout_s = hello_resp.poll_timeout_s;
        let mut fatal_err: Option<ControlError> = None;

        loop {
            if *shutdown_rx.borrow() || *rehello_rx.borrow() {
                break;
            }

            let poll_res = tokio::select! {
                res = client.poll(poll_timeout_s) => res,
                _ = shutdown_rx.changed() => break,
                _ = rehello_rx.changed() => break,
            };

            match poll_res {
                Ok(None) => continue,
                Ok(Some(cmd)) => {
                    let disp = dispatcher.clone();
                    let res_client = client.clone();
                    let res_outbox = outbox.clone();
                    tokio::spawn(async move {
                        let result = disp.execute(&cmd).await;
                        let _ = res_outbox.enqueue(&result);
                        match res_client.submit_result(&result).await {
                            Ok(()) => res_outbox.ack(&result.id),
                            Err(err) => warn!(
                                command_id = %cmd.id,
                                op = %cmd.op,
                                error = %err,
                                "failed to submit command result; retained in durable outbox"
                            ),
                        }
                    });
                }
                Err(err) if err.is_retryable() => {
                    warn!(error = %err, "poll failed; reconnecting");
                    break;
                }
                Err(err) => {
                    error!(error = %err, "fatal poll error");
                    fatal_err = Some(err);
                    break;
                }
            }
        }

        hb_handle.abort();
        if let Some(err) = fatal_err {
            return Err(err);
        }
        if *shutdown_rx.borrow() {
            return Ok(());
        }
        tokio::select! {
            _ = tokio::time::sleep(Duration::from_secs(1)) => {}
            _ = shutdown_rx.changed() => return Ok(()),
        }
    }
}
