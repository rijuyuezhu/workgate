use std::path::Path;

use serde_json::{json, Value};
use tempfile::tempdir;
use workgate_executor::dispatch::Dispatcher;
use workgate_executor::ops::{
    apply_binary_update, compute_sha256_hex, endpoint_identity_proof,
    executor_credential_verifier, normalize_https_origin, render_launchd_plist,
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

#[test]
fn endpoint_identity_proof_matches_python_golden_vectors() {
    let cred = "wg_exec_test_token_1234567890abcdef1234567890abcdef";
    let verifier = executor_credential_verifier(cred);
    assert_eq!(
        verifier,
        "sha256:db748a361717adef6fbece9010837b607d426b65c0150e9769b5559da1183653"
    );
    let origin = normalize_https_origin("https://Control.Example.com:443/").unwrap();
    assert_eq!(origin, "https://control.example.com");
    assert!(normalize_https_origin("http://insecure.example.com").is_err());
    assert!(normalize_https_origin("https://example.com/path").is_err());

    let nonce = "a".repeat(64);
    let exec_proof = endpoint_identity_proof(
        &verifier,
        "exec_1234567890123456789012",
        &origin,
        &nonce,
        "executor",
    );
    let ctrl_proof = endpoint_identity_proof(
        &verifier,
        "exec_1234567890123456789012",
        &origin,
        &nonce,
        "control",
    );
    assert_eq!(
        exec_proof,
        "c163feb099e1754847f9a8056be71ac4da4245dcb9bb534f415a478bf5ce41b6"
    );
    assert_eq!(
        ctrl_proof,
        "d28d1686312ef0ec17298a9cf43fbf7288592afd9202dcbb7f335b652c285500"
    );
}

#[tokio::test]
async fn ui_config_inspect_save_and_diagnostics_roundtrip() {
    let dir = tempdir().expect("tempdir");
    let cfg = dir.path().join("executor.json");
    let dispatcher = Dispatcher::new(dir.path().to_path_buf());

    let diag = dispatcher.execute(&cmd("ui.executor_diagnostics", json!({}))).await;
    assert!(diag.ok);
    assert_eq!(diag.result.unwrap()["runtime"], "rust-native");

    let insp = dispatcher
        .execute(&cmd("ui.config.inspect", json!({"config_path": cfg.to_string_lossy()})))
        .await;
    assert!(insp.ok);
    let rev1 = insp.result.unwrap()["revision"].as_str().unwrap().to_string();

    let saved = dispatcher
        .execute(&cmd(
            "ui.config.save",
            json!({
                "config_path": cfg.to_string_lossy(),
                "revision": rev1,
                "changes": {"log_level": "debug"},
            }),
        ))
        .await;
    assert!(saved.ok, "ui.config.save failed: {:?}", saved.error);

    // Stale revision must be rejected
    let conflict = dispatcher
        .execute(&cmd(
            "ui.config.save",
            json!({
                "config_path": cfg.to_string_lossy(),
                "revision": rev1,
                "changes": {"log_level": "info"},
            }),
        ))
        .await;
    assert!(!conflict.ok);
    assert_eq!(conflict.error.unwrap().code, "revision_conflict");
}

#[tokio::test]
async fn ui_config_yaml_inspect_and_save_roundtrip() {
    let dir = tempdir().expect("tempdir");
    let yaml_cfg = dir.path().join("config.yaml");
    std::fs::write(&yaml_cfg, "mcp_session_idle_timeout_s: 1800\nhosted_chat_enabled: true\n").unwrap();
    let dispatcher = Dispatcher::new(dir.path().to_path_buf());

    let insp = dispatcher
        .execute(&cmd("ui.config.inspect", json!({"config_path": yaml_cfg.to_string_lossy()})))
        .await;
    assert!(insp.ok, "yaml inspect failed: {:?}", insp.error);
    let iv = insp.result.unwrap();
    assert_eq!(iv["config_format"], "yaml");
    assert_eq!(iv["values"]["mcp_session_idle_timeout_s"], 1800);
    assert_eq!(iv["values"]["hosted_chat_enabled"], true);
    let rev = iv["revision"].as_str().unwrap().to_string();

    let saved = dispatcher
        .execute(&cmd(
            "ui.config.save",
            json!({
                "config_path": yaml_cfg.to_string_lossy(),
                "revision": rev,
                "changes": {"mcp_session_idle_timeout_s": 3600},
            }),
        ))
        .await;
    assert!(saved.ok, "yaml save failed: {:?}", saved.error);
    let updated = std::fs::read_to_string(&yaml_cfg).unwrap();
    assert!(updated.contains("mcp_session_idle_timeout_s: 3600"));
}
