use serde_json::{json, Value};
use tempfile::tempdir;
use workgate_executor::dispatch::Dispatcher;
use workgate_executor::path::resolve_path;
use workgate_executor::protocol::ExecutorCommand;

fn cmd(op: &str, args: Value) -> ExecutorCommand {
    ExecutorCommand {
        id: "cmd_sem".to_string(),
        op: op.to_string(),
        session_id: None,
        args: args.as_object().cloned().unwrap_or_default(),
    }
}

#[test]
fn resolve_path_expands_tilde_home_directory() {
    let base = std::path::Path::new("/tmp/work");
    let home = std::env::var_os("HOME")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map(std::path::PathBuf::from)
        .expect("home env");
    assert_eq!(resolve_path(base, "~"), home);
    assert_eq!(resolve_path(base, "~/sub/file.txt"), home.join("sub/file.txt"));
}

#[tokio::test]
async fn edit_lines_rejects_unseen_line_range_in_snapshot() {
    let dir = tempdir().expect("dir");
    std::fs::write(dir.path().join("doc.txt"), "L1\nL2\nL3\nL4\nL5\n").unwrap();
    let dispatcher = Dispatcher::new(dir.path().to_path_buf());

    // Read only lines 1-2
    let read_res = dispatcher
        .execute(&cmd("read", json!({"path": "doc.txt:1-2"})))
        .await;
    assert!(read_res.ok);
    let snap = read_res.result.unwrap()["snapshot_id"]
        .as_str()
        .unwrap()
        .to_string();

    // Editing unseen line 4 must fail closed
    let unseen = dispatcher
        .execute(&cmd(
            "edit_lines",
            json!({
                "path": "doc.txt",
                "start_line": 4,
                "end_line": 4,
                "replacement": "MOD4",
                "snapshot_id": snap,
            }),
        ))
        .await;
    assert!(!unseen.ok);
    assert_eq!(unseen.error.unwrap().code, "stale_snapshot");

    // Editing seen line 2 succeeds
    let seen = dispatcher
        .execute(&cmd(
            "edit_lines",
            json!({
                "path": "doc.txt",
                "start_line": 2,
                "end_line": 2,
                "replacement": "MOD2",
                "snapshot_id": snap,
            }),
        ))
        .await;
    assert!(seen.ok, "editing seen line failed: {:?}", seen.error);
}

#[tokio::test]
async fn search_honors_skip_pagination_and_gitignore_toggle() {
    let dir = tempdir().expect("dir");
    std::fs::write(dir.path().join("a.txt"), "hit-1\nhit-2\nhit-3\n").unwrap();
    std::fs::create_dir_all(dir.path().join(".git")).unwrap();
    std::fs::write(dir.path().join(".git/config"), "hit-git\n").unwrap();
    let dispatcher = Dispatcher::new(dir.path().to_path_buf());

    // Default gitignore=true excludes .git/
    let page1 = dispatcher
        .execute(&cmd("search", json!({"pattern": "hit-", "skip": 1, "max_results": 2})))
        .await;
    assert!(page1.ok);
    let pv = page1.result.unwrap();
    let matches = pv["matches"].as_array().unwrap();
    assert_eq!(matches.len(), 2);
    assert_eq!(matches[0]["line"], 2);
    assert_eq!(matches[1]["line"], 3);

    // gitignore=false includes .git/config
    let all = dispatcher
        .execute(&cmd("search", json!({"pattern": "hit-git", "gitignore": false})))
        .await;
    assert!(all.ok);
    assert_eq!(all.result.unwrap()["matches"].as_array().unwrap().len(), 1);
}

#[tokio::test]
async fn browser_session_rejects_combining_profile_id_and_storage_state() {
    let dir = tempdir().expect("dir");
    let dispatcher = Dispatcher::new(dir.path().to_path_buf());
    let res = dispatcher
        .execute(&cmd(
            "browser_session",
            json!({
                "action": "start",
                "profile_id": "durable-prof",
                "storage_state_path": "state.json",
            }),
        ))
        .await;
    assert!(!res.ok);
    // Rejects either because profile_id+storage_state_path conflict or Chromium absent
    let code = res.error.unwrap().code;
    assert!(code == "invalid_args" || code == "browser_unavailable");
}
