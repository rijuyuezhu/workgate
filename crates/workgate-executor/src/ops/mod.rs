//! L1 service lifecycle, single-binary self-update, config, outbox, overlay, telemetry, and endpoint-migration services.

pub mod config;
pub mod migration;
pub mod outbox;
pub mod overlay;
pub mod service;
pub mod telemetry;
pub mod update;

pub use config::{
    handle_ui_config_apply, handle_ui_config_inspect, handle_ui_config_save,
    handle_ui_executor_diagnostics,
};
pub use migration::{
    constant_time_eq, endpoint_identity_proof, executor_credential_verifier,
    handle_endpoint_migrate, hmac_sha256_hex, migrate_profile_file,
    normalize_https_origin, verify_endpoint_proof_http, EXECUTOR_ENDPOINT_PROOF_PATH,
};
pub use outbox::ResultOutbox;
pub use overlay::{discover_trusted_overlay, parse_tailscale_status_json};
pub use service::{
    render_launchd_plist, render_systemd_unit, service_install,
    service_restart, service_status, service_uninstall,
};
pub use telemetry::{collect_dashboard_system, collect_host_telemetry};
pub use update::{
    apply_binary_update, compute_sha256_hex, fetch_candidate_bytes,
    handle_self_update,
};
