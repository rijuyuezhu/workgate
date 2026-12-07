//! L1 service lifecycle, single-binary self-update, and endpoint-migration services.

pub mod migration;
pub mod service;
pub mod update;

pub use migration::{handle_endpoint_migrate, migrate_profile_file};
pub use service::{
    render_launchd_plist, render_systemd_unit, service_install,
    service_restart, service_status, service_uninstall,
};
pub use update::{
    apply_binary_update, compute_sha256_hex, fetch_candidate_bytes,
    handle_self_update,
};
