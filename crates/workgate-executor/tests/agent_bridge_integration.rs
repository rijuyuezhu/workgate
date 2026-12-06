use serde_json::{json, Value};
use tempfile::tempdir;
use workgate_executor::dispatch::Dispatcher;
use workgate_executor::protocol::{ExecutorCommand, SESSION_CREATE_OP};

fn cmd(op: &str, session_id: Option<&str>, args: Value) -> ExecutorCommand {
    ExecutorCommand {
        id: "cmd_ab".to_string(),
        op: op.to_string(),
        session_id: session_id.map(ToOwned::to_owned),
        args: args.as_object().cloned().unwrap_or_default(),
    }
}

#[tokio::test]
async fn skills_discovery_activation_and_related_file_round_trip() {
    let dir = tempdir().expect("tempdir");
    let skill_dir = dir.path().join(".agents/skills/demo-skill");
    std::fs::create_dir_all(skill_dir.join("refs")).unwrap();
    std::fs::write(
        skill_dir.join("SKILL.md"),
        "---\nname: demo-skill\ndescription: Demo test skill\n---\n# Instructions\nUse demo.\n",
    )
    .unwrap();
    std::fs::write(skill_dir.join("refs/guide.txt"), "reference-body").unwrap();

    let dispatcher = Dispatcher::new(dir.path().to_path_buf());
    let sid = "sess_skills_123456789012";
    assert!(dispatcher
        .execute(&cmd(SESSION_CREATE_OP, Some(sid), json!({"workdir": "."})))
        .await
        .ok);

    let listed = dispatcher
        .execute(&cmd("list_agent_skills", Some(sid), json!({})))
        .await;
    assert!(listed.ok);
    let skills = listed.result.as_ref().unwrap()["skills"].as_array().unwrap();
    assert!(skills.iter().any(|s| s["name"] == "demo-skill"));

    let act = dispatcher
        .execute(&cmd("activate_agent_skill", Some(sid), json!({"name": "demo-skill"})))
        .await;
    assert!(act.ok);
    assert_eq!(act.result.as_ref().unwrap()["related_files"], json!(["refs/guide.txt"]));

    let rf = dispatcher
        .execute(&cmd(
            "read_agent_skill_file",
            Some(sid),
            json!({"name": "demo-skill", "path": "refs/guide.txt"}),
        ))
        .await;
    assert!(rf.ok);
    assert_eq!(rf.result.as_ref().unwrap()["content"], "reference-body");
}

#[tokio::test]
async fn stdio_mcp_server_register_list_and_call_tool() {
    let dir = tempdir().expect("tempdir");
    let server_py = dir.path().join("mock_mcp.py");
    std::fs::write(
        &server_py,
        r#"import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": "2024-11-05", "capabilities": {}}}
    elif method == "tools/list":
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": "ping", "description": "pong"}]}}
    elif method == "tools/call":
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": "pong:" + msg["params"]["arguments"].get("x", "")}]}}
    else:
        continue
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()
"#,
    )
    .unwrap();

    let dispatcher = Dispatcher::new(dir.path().to_path_buf());
    let sid = "sess_mcp_12345678901234";
    assert!(dispatcher
        .execute(&cmd(SESSION_CREATE_OP, Some(sid), json!({"workdir": "."})))
        .await
        .ok);

    let py_bin = if cfg!(windows) { "python" } else { "python3" };
    let reg = dispatcher
        .execute(&cmd(
            "agent_mcp.manage",
            Some(sid),
            json!({
                "action": "register",
                "name": "mock",
                "config": { "command": py_bin, "args": [server_py.to_string_lossy()] }
            }),
        ))
        .await;
    assert!(reg.ok, "register failed: {:?}", reg.error);

    let tools = dispatcher
        .execute(&cmd("agent_mcp.list_tools", Some(sid), json!({"server": "mock"})))
        .await;
    assert!(tools.ok, "list_tools failed: {:?}", tools.error);
    assert_eq!(tools.result.as_ref().unwrap()["tools"][0]["name"], "ping");

    let called = dispatcher
        .execute(&cmd(
            "agent_mcp.call_tool",
            Some(sid),
            json!({"server": "mock", "tool": "ping", "args": {"x": "rust"}}),
        ))
        .await;
    assert!(called.ok, "call_tool failed: {:?}", called.error);
    assert_eq!(
        called.result.as_ref().unwrap()["content"][0]["text"],
        "pong:rust"
    );
}
