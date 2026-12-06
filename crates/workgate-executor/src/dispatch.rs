//! L2 thin command router for Workgate executor protocol v1.
//!
//! Routes incoming commands strictly downward to L1 domain services (`fs`,
//! `search`, `shell`, `transfer`) and L2 `session` state.

use std::path::{Path, PathBuf};

use crate::fs::{
    handle_apply_patch, handle_delete_file_or_dir, handle_edit_lines,
    handle_list_files, handle_read, handle_write_file,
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
    handle_glob_search, handle_search, handle_secret_scan, handle_tree_view,
};
use crate::session::SessionStore;
use crate::shell::{
    handle_bash, handle_job_cancel, handle_job_list_attempts,
    handle_job_lookup, handle_job_retry, handle_job_start, handle_shell_kill,
    handle_shell_list, handle_shell_lookup, handle_shell_read_output,
    handle_shell_resize, handle_shell_send_input, handle_shell_start,
    JobManager, ShellManager,
};
use crate::transfer::{
    handle_transfer_abort_write, handle_transfer_begin_write,
    handle_transfer_finish_write, handle_transfer_read_chunk,
    handle_transfer_stat, handle_transfer_write_chunk, TransferManager,
};

#[derive(Clone)]
pub struct Dispatcher {
    sessions: SessionStore,
    jobs: JobManager,
    shells: ShellManager,
    transfers: TransferManager,
}

impl Dispatcher {
    pub fn new(default_workdir: PathBuf) -> Self {
        Self {
            sessions: SessionStore::new(default_workdir),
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
            // Session lifecycle (L2)
            SESSION_CREATE_OP => self.sessions.handle_session_create(cmd).await,
            SESSION_LOOKUP_OP => self.sessions.handle_session_lookup(cmd).await,
            SESSION_CHANGE_WORKDIR_OP => {
                self.sessions.handle_session_change_workdir(cmd).await
            }
            SESSION_TERMINATE_OP => {
                self.sessions.handle_session_terminate(cmd).await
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
            SHELL_START_RESERVED_OP => {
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
            // Bounded shell (L1 shell)
            "bash" => handle_bash(cmd, &workdir).await,
            // Filesystem & patch (L1 fs)
            "read" => handle_read(cmd, &workdir).await,
            "write_file" => handle_write_file(cmd, &workdir).await,
            "list_files" => handle_list_files(cmd, &workdir).await,
            "delete_file_or_dir" => {
                handle_delete_file_or_dir(cmd, &workdir).await
            }
            "edit_lines" => handle_edit_lines(cmd, &workdir).await,
            "apply_patch" => handle_apply_patch(cmd, &workdir).await,
            // Search & secret scan (L1 search)
            "glob_search" => handle_glob_search(cmd, &workdir).await,
            "search" => handle_search(cmd, &workdir).await,
            "tree_view" => handle_tree_view(cmd, &workdir).await,
            "secret_scan" => handle_secret_scan(cmd, &workdir).await,
            // Chunked binary file transfers (L1 transfer; matches Control wire names)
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
    use tempfile::tempdir;
    use serde_json::{json, Value};
    use super::*;
    use serde_json::Map;

    fn cmd(
        op: &str,
        session_id: Option<&str>,
        args: Value,
    ) -> ExecutorCommand {
        let map = args
            .as_object()
            .cloned()
            .unwrap_or_else(Map::new);
        ExecutorCommand {
            id: "cmd_test123456789012345678".to_string(),
            op: op.to_string(),
            session_id: session_id.map(str::to_string),
            args: map,
        }
    }

    #[tokio::test]
    async fn session_lifecycle_and_file_ops_round_trip() {
        let dir = tempdir().expect("tempdir");
        let dispatcher = Dispatcher::new(dir.path().to_path_buf());
        let sid = "sess_1234567890123456789012";

        let created = dispatcher
            .execute(&cmd(SESSION_CREATE_OP, Some(sid), json!({"workdir": "."})))
            .await;
        assert!(created.ok, "{created:?}");
        assert_eq!(dispatcher.session_inventory().await.len(), 1);

        let written = dispatcher
            .execute(&cmd(
                "write_file",
                Some(sid),
                json!({"path": "hello.txt", "content": "rust-native"}),
            ))
            .await;
        assert!(written.ok, "{written:?}");

        let read = dispatcher
            .execute(&cmd("read", Some(sid), json!({"path": "hello.txt"})))
            .await;
        assert!(read.ok, "{read:?}");
        assert_eq!(read.result.unwrap()["content"], "rust-native");

        let listed = dispatcher
            .execute(&cmd("list_files", Some(sid), json!({})))
            .await;
        assert!(listed.ok, "{listed:?}");
        assert_eq!(listed.result.unwrap()["entries"][0]["name"], "hello.txt");

        let bash = dispatcher
            .execute(&cmd(
                "bash",
                Some(sid),
                json!({"command": "echo workgate-rust"}),
            ))
            .await;
        assert!(bash.ok, "{bash:?}");
        let bash_res = bash.result.unwrap();
        assert_eq!(bash_res["exit_code"], 0);
        assert!(bash_res["stdout"]
            .as_str()
            .unwrap()
            .contains("workgate-rust"));

        let terminated = dispatcher
            .execute(&cmd(SESSION_TERMINATE_OP, Some(sid), json!({})))
            .await;
        assert!(terminated.ok);
        assert!(dispatcher.session_inventory().await.is_empty());
    }

    #[tokio::test]
    async fn unsupported_operation_returns_structured_error() {
        let dir = tempdir().expect("tempdir");
        let dispatcher = Dispatcher::new(dir.path().to_path_buf());
        let res = dispatcher
            .execute(&cmd("gui.magic", None, json!({})))
            .await;
        assert!(!res.ok);
        assert!(res.result.is_none());
        assert_eq!(res.error.unwrap().code, "unsupported_operation");
    }
}

