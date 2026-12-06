//! L2 thin command router for Workgate executor protocol v1.
//!
//! Routes incoming commands strictly downward to L1 domain services (`fs`,
//! `search`, `shell`, `transfer`) and L2 `session` state.

use std::path::{Path, PathBuf};

use crate::fs::{
    handle_apply_patch, handle_delete_file_or_dir, handle_edit_lines,
    handle_hashline_edit, handle_list_files, handle_read, handle_view_image,
    handle_write_file, SnapshotStore,
};
use crate::protocol::{
    ExecutorCommand, ExecutorResult, JobInventorySummary,
    SessionInventorySummary, ShellInventorySummary, JOB_CANCEL_ATTEMPT_OP,
    JOB_LIST_ATTEMPTS_OP, JOB_LOOKUP_ATTEMPT_OP, JOB_RETRY_RESERVED_OP,
    JOB_START_RESERVED_OP, SESSION_CHANGE_WORKDIR_OP, SESSION_CREATE_OP,
    SESSION_LOOKUP_OP, SESSION_TERMINATE_OP, SHELL_LOOKUP_RESERVED_OP,
    SHELL_START_RESERVED_OP,
};
use crate::search::{
    handle_fetch, handle_glob_search, handle_search, handle_secret_scan,
    handle_tree_view, handle_workspace_search,
};
use crate::session::SessionStore;
use crate::shell::{
    handle_bash, handle_job_cancel, handle_job_list_attempts,
    handle_job_lookup, handle_job_retry, handle_job_start,
    handle_run_python_code, handle_shell_kill, handle_shell_list,
    handle_shell_lookup, handle_shell_read_output, handle_shell_resize,
    handle_shell_send_input, handle_shell_start, JobManager, ShellManager,
};
use crate::transfer::{
    handle_transfer_abort_write, handle_transfer_begin_write,
    handle_transfer_finish_write, handle_transfer_read_chunk,
    handle_transfer_stat, handle_transfer_write_chunk, TransferManager,
};

#[derive(Clone)]
pub struct Dispatcher {
    sessions: SessionStore,
    snapshots: SnapshotStore,
    jobs: JobManager,
    shells: ShellManager,
    transfers: TransferManager,
}

impl Dispatcher {
    pub fn new(default_workdir: PathBuf) -> Self {
        Self {
            sessions: SessionStore::new(default_workdir),
            snapshots: SnapshotStore::new(),
            jobs: JobManager::new(),
            shells: ShellManager::new(),
            transfers: TransferManager::new(),
        }
    }

    pub fn default_workdir(&self) -> &Path {
        self.sessions.default_workdir()
    }

    pub async fn session_inventory(&self) -> Vec<SessionInventorySummary> {
        self.sessions.inventory(&self.jobs, &self.shells).await
    }

    pub async fn job_inventory(&self) -> Vec<JobInventorySummary> {
        self.jobs.inventory().await
    }

    pub fn shell_inventory(&self) -> Vec<ShellInventorySummary> {
        self.shells.inventory()
    }

    pub async fn execute(&self, cmd: &ExecutorCommand) -> ExecutorResult {
        let workdir = self.sessions.workdir_for(cmd.session_id.as_deref()).await;
        match cmd.op.as_str() {
            // Session lifecycle & telemetry (L2)
            SESSION_CREATE_OP => self.sessions.handle_session_create(cmd).await,
            SESSION_LOOKUP_OP => self.sessions.handle_session_lookup(cmd).await,
            SESSION_CHANGE_WORKDIR_OP => {
                self.sessions.handle_session_change_workdir(cmd).await
            }
            SESSION_TERMINATE_OP => {
                self.sessions.handle_session_terminate(cmd).await
            }
            "dashboard_snapshot" => {
                self.sessions
                    .handle_dashboard_snapshot(cmd, &self.jobs, &self.shells)
                    .await
            }
            // Background jobs (L1 shell)
            JOB_START_RESERVED_OP => {
                handle_job_start(cmd, &self.jobs, &workdir).await
            }
            JOB_RETRY_RESERVED_OP => handle_job_retry(cmd, &self.jobs).await,
            JOB_LOOKUP_ATTEMPT_OP => handle_job_lookup(cmd, &self.jobs).await,
            JOB_LIST_ATTEMPTS_OP => {
                handle_job_list_attempts(cmd, &self.jobs).await
            }
            JOB_CANCEL_ATTEMPT_OP => handle_job_cancel(cmd, &self.jobs).await,
            // Persistent PTY shells (L1 shell)
            SHELL_START_RESERVED_OP | "start_persistent_shell" => {
                handle_shell_start(cmd, &self.shells, &workdir).await
            }
            SHELL_LOOKUP_RESERVED_OP => {
                handle_shell_lookup(cmd, &self.shells).await
            }
            "list_persistent_shells" => {
                handle_shell_list(cmd, &self.shells).await
            }
            "send_persistent_shell_input" => {
                handle_shell_send_input(cmd, &self.shells).await
            }
            "read_persistent_shell_output" => {
                handle_shell_read_output(cmd, &self.shells).await
            }
            "resize_persistent_shell" => {
                handle_shell_resize(cmd, &self.shells).await
            }
            "kill_persistent_shell" => {
                handle_shell_kill(cmd, &self.shells).await
            }
            // Bounded shell & Python runner (L1 shell)
            "bash" => handle_bash(cmd, &workdir).await,
            "run_python_code" => handle_run_python_code(cmd, &workdir).await,
            // Filesystem, grounding, image & patch (L1 fs)
            "read" => handle_read(cmd, &self.snapshots, &workdir).await,
            "write_file" => handle_write_file(cmd, &workdir).await,
            "list_files" => handle_list_files(cmd, &workdir).await,
            "delete_file_or_dir" => {
                handle_delete_file_or_dir(cmd, &workdir).await
            }
            "edit_lines" => handle_edit_lines(cmd, &workdir).await,
            "hashline_edit" => {
                handle_hashline_edit(cmd, &self.snapshots, &workdir).await
            }
            "view_image" => handle_view_image(cmd, &workdir).await,
            "apply_patch" => handle_apply_patch(cmd, &workdir).await,
            // Search, connector & secret scan (L1 search)
            "glob_search" => handle_glob_search(cmd, &workdir).await,
            "search" => handle_search(cmd, &workdir).await,
            "tree_view" => handle_tree_view(cmd, &workdir).await,
            "secret_scan" => handle_secret_scan(cmd, &workdir).await,
            "workspace_search" => handle_workspace_search(cmd, &workdir).await,
            "fetch" => handle_fetch(cmd, &workdir).await,
            // Chunked binary file transfers (L1 transfer)
            "transfer_stat" => {
                handle_transfer_stat(cmd, &self.transfers, &workdir).await
            }
            "transfer_read_chunk" => {
                handle_transfer_read_chunk(cmd, &self.transfers, &workdir).await
            }
            "transfer_begin_write" => {
                handle_transfer_begin_write(cmd, &self.transfers, &workdir)
                    .await
            }
            "transfer_write_chunk" => {
                handle_transfer_write_chunk(cmd, &self.transfers).await
            }
            "transfer_finish_write" => {
                handle_transfer_finish_write(cmd, &self.transfers).await
            }
            "transfer_abort_write" => {
                handle_transfer_abort_write(cmd, &self.transfers).await
            }
            other => ExecutorResult::err(
                &cmd.id,
                "unsupported_operation",
                format!(
                    "operation '{other}' is not implemented in rust-native executor"
                ),
            ),
        }
    }
}

#[cfg(test)]
mod tests {
    use serde_json::{json, Value};
    use tempfile::tempdir;

    use super::*;

    fn cmd(op: &str, session_id: Option<&str>, args: Value) -> ExecutorCommand {
        ExecutorCommand {
            id: "cmd_test".to_string(),
            op: op.to_string(),
            session_id: session_id.map(ToOwned::to_owned),
            args: args.as_object().cloned().unwrap_or_default(),
        }
    }

    #[tokio::test]
    async fn session_lifecycle_hashline_and_core_tools_round_trip() {
        let dir = tempdir().expect("tempdir");
        let dispatcher = Dispatcher::new(dir.path().to_path_buf());
        let sid = "sess_roundtrip_123456789012";

        let created = dispatcher
            .execute(&cmd(SESSION_CREATE_OP, Some(sid), json!({"workdir": "."})))
            .await;
        assert!(created.ok);

        // write -> grounded read -> hashline_edit -> stale snapshot rejected
        let wrote = dispatcher
            .execute(&cmd(
                "write_file",
                Some(sid),
                json!({"path": "hello.txt", "content": "alpha\nbeta\ngamma\n"}),
            ))
            .await;
        assert!(wrote.ok);

        let read_res = dispatcher
            .execute(&cmd("read", Some(sid), json!({"path": "hello.txt"})))
            .await;
        assert!(read_res.ok);
        let snap = read_res.result.as_ref().unwrap()["snapshot_id"]
            .as_str()
            .unwrap()
            .to_string();
        assert!(read_res.result.as_ref().unwrap()["content"]
            .as_str()
            .unwrap()
            .contains(&format!("[hello.txt#{snap}]")));

        let edit_input = format!("[hello.txt#{snap}]\n2:beta\n+BETA_UPDATED\n");
        let edited = dispatcher
            .execute(&cmd("hashline_edit", Some(sid), json!({"input": edit_input})))
            .await;
        assert!(edited.ok, "hashline_edit failed: {:?}", edited.error);

        // Reusing stale snapshot must be rejected
        let stale = dispatcher
            .execute(&cmd("hashline_edit", Some(sid), json!({"input": edit_input})))
            .await;
        assert!(!stale.ok);

        // workspace_search + fetch
        let ws = dispatcher
            .execute(&cmd("workspace_search", Some(sid), json!({"query": "beta_updated"})))
            .await;
        assert!(ws.ok);
        assert_eq!(ws.result.as_ref().unwrap()["results"].as_array().unwrap().len(), 1);

        let fetched = dispatcher
            .execute(&cmd("fetch", Some(sid), json!({"id": "hello.txt"})))
            .await;
        assert!(fetched.ok);
        assert!(fetched.result.as_ref().unwrap()["text"]
            .as_str()
            .unwrap()
            .contains("BETA_UPDATED"));

        // run_python_code + dashboard_snapshot
        let py = dispatcher
            .execute(&cmd("run_python_code", Some(sid), json!({"code": "print(21 * 2)"})))
            .await;
        assert!(py.ok);
        assert_eq!(py.result.as_ref().unwrap()["stdout"].as_str().unwrap().trim(), "42");

        let dash = dispatcher
            .execute(&cmd("dashboard_snapshot", Some(sid), json!({})))
            .await;
        assert!(dash.ok);
        assert_eq!(dash.result.as_ref().unwrap()["session_count"].as_u64(), Some(1));
    }

    #[tokio::test]
    async fn unsupported_operation_returns_structured_error() {
        let dir = tempdir().expect("tempdir");
        let dispatcher = Dispatcher::new(dir.path().to_path_buf());
        let res = dispatcher
            .execute(&cmd("gui.magic", None, json!({})))
            .await;
        assert!(!res.ok);
        assert_eq!(res.error.unwrap().code, "unsupported_operation");
    }
}
