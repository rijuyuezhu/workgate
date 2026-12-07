use std::path::Path;

use serde_json::{json, Value};
use tempfile::tempdir;
use workgate_executor::dispatch::Dispatcher;
use workgate_executor::ops::{
    apply_binary_update, compute_sha256_hex, render_launchd_plist,
    render_systemd_unit,
};
use workgate_executor::profile::ExecutorProfile;
use workgate_executor::protocol::ExecutorCommand;

fn cmd(op: &str, args: Value) -> ExecutorCommand {
    ExecutorCommand {
        id: "cmd_ops".to_string(),
        op: op.to_string(),
        session_id: None,
        args: args.as_object().cloned().unwrap_or_default(),
    }
}

#[test]
fn service_unit_rendering_preserves_expected_labels() {
    let unit = render_systemd_unit(
        Path::new("/usr/local/bin/workgate-executor"),
        Path::new("/etc/workgate/profile.json"),
    );
    assert!(unit.contains("ExecStart=\"/usr/local/bin/workgate-executor\" run --profile \"/etc/workgate/profile.json\""));

    let plist = render_launchd_plist(
        Path::new("/usr/local/bin/workgate-executor"),
        Path::new("/Users/me/profile.json"),
        Path::new("/Users/me/executor.log"),
    );
    assert!(plist.contains("<string>com.workgate.executor</string>"));
}

#[tokio::test]
async fn atomic_self_update_verifies_sha256_and_swaps_binary() {
    let dir = tempdir().expect("tempdir");
    let current = dir.path().join("workgate-executor");
    let candidate = dir.path().join("candidate-bin");
    std::fs::write(&current, b"old-binary-v1").unwrap();
    std::fs::write(&candidate, b"new-binary-v2").unwrap();
    let good_sha = compute_sha256_hex(b"new-binary-v2");

    // Wrong SHA-256 fails closed without touching current binary
    let bad = apply_binary_update(&current, b"new-binary-v2", &"0".repeat(64));
    assert!(bad.is_err());
    assert_eq!(std::fs::read(&current).unwrap(), b"old-binary-v1");

    // Valid SHA-256 atomically swaps and leaves .prev backup
    let dispatcher = Dispatcher::new(dir.path().to_path_buf());
    let res = dispatcher
        .execute(&cmd(
            "executor.self_update",
            json!({
                "from_file": candidate.to_string_lossy(),
                "target_exe": current.to_string_lossy(),
                "sha256": good_sha,
            }),
        ))
        .await;
    assert!(res.ok, "self_update failed: {:?}", res.error);
    assert_eq!(std::fs::read(&current).unwrap(), b"new-binary-v2");
    assert_eq!(
        std::fs::read(dir.path().join("workgate-executor.prev")).unwrap(),
        b"old-binary-v1"
    );
}

#[tokio::test]
async fn endpoint_migration_updates_profile_atomically() {
    let dir = tempdir().expect("tempdir");
    let profile_path = dir.path().join("profile.json");
    let initial = ExecutorProfile {
        version: 1,
        control_url: "https://old.example.com".to_string(),
        executor_id: "exec_1234567890123456789012".to_string(),
        credential: "old-secret".to_string(),
    };
    initial.save_to_file(&profile_path).unwrap();

    let dispatcher = Dispatcher::new(dir.path().to_path_buf());
    let res = dispatcher
        .execute(&cmd(
            "endpoint.migrate",
            json!({
                "profile_path": profile_path.to_string_lossy(),
                "control_url": "https://new.example.com/",
                "credential": "new-secret",
            }),
        ))
        .await;
    assert!(res.ok, "endpoint.migrate failed: {:?}", res.error);

    let reloaded = ExecutorProfile::from_file(&profile_path).unwrap();
    assert_eq!(reloaded.control_url, "https://new.example.com");
    assert_eq!(reloaded.credential, "new-secret");
}
