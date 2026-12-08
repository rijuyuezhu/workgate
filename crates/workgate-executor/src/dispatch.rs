//! L2 thin command router for Workgate executor protocol v1.
//!
//! Routes incoming commands strictly downward to L1 domain services (`fs`,
//! `search`, `shell`, `transfer`) and L2 `session` state.

use std::path::{Path, PathBuf};

use crate::agent_bridge::{
    handle_activate_agent_skill, handle_list_agent_skills,
    handle_manage_agent_skill, handle_mcp_call_tool, handle_mcp_list_servers,
    handle_mcp_list_tools, handle_mcp_manage, handle_read_agent_skill_file,
    StdioMcpRegistry,
};
use crate::browser::{
    handle_browser_act, handle_browser_run_script, handle_browser_session,
    handle_browser_snapshot, BrowserManager,
};
use crate::fs::{
    handle_apply_patch, handle_delete_file_or_dir, handle_edit_lines,
    handle_hashline_edit, handle_list_files, handle_read, handle_view_image,
    handle_write_file, SnapshotStore,
};
use crate::gui::{handle_gui_action, handle_gui_list, handle_gui_state, GuiStateStore};
use crate::ops::{
    handle_endpoint_migrate, handle_self_update, handle_ui_config_inspect,
    handle_ui_config_save, handle_ui_executor_diagnostics,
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
    handle_bash, handle_close_terminal_bridge, handle_job_cancel,
    handle_job_list_attempts, handle_job_lookup, handle_job_retry,
    handle_job_start, handle_open_terminal_bridge,
    handle_read_terminal_bridge, handle_resize_terminal_bridge,
    handle_run_python_code, handle_shell_kill, handle_shell_list,
    handle_shell_lookup, handle_shell_read_output, handle_shell_resize,
    handle_shell_send_input, handle_shell_start,
    handle_write_terminal_bridge, JobManager, ShellManager,
    TerminalBridgeManager,
};
use crate::transfer::{
    handle_transfer_abandon_import, handle_transfer_abort_write,
    handle_transfer_alloc_temp_path, handle_transfer_begin_write,
    handle_transfer_copy_file, handle_transfer_delete_temp_path,
    handle_transfer_finish_write, handle_transfer_pack_dir,
    handle_transfer_read_chunk, handle_transfer_release_receipts,
    handle_transfer_stat, handle_transfer_unpack_archive,
    handle_transfer_write_chunk, TransferManager,
};

#[derive(Clone)]
pub struct Dispatcher {
    sessions: SessionStore,
    snapshots: SnapshotStore,
    jobs: JobManager,
    shells: ShellManager,
    bridges: TerminalBridgeManager,
    transfers: TransferManager,
    peers: crate::transfer::PeerTransferManager,
    mcp: StdioMcpRegistry,
    browsers: BrowserManager,
    gui: GuiStateStore,
}

impl Dispatcher {
    pub fn new(default_workdir: PathBuf) -> Self {
        Self {
            sessions: SessionStore::from_env(default_workdir),
            snapshots: SnapshotStore::new(),
            jobs: JobManager::new(),
            shells: ShellManager::new(),
            bridges: TerminalBridgeManager::new(),
            transfers: TransferManager::new(),
            peers: crate::transfer::PeerTransferManager::new(),
            mcp: StdioMcpRegistry::new(),
            browsers: BrowserManager::new(),
            gui: GuiStateStore::new(),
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
        let workdir = self.sessions.workdir_for(cmd.session_id.as_deref(), &cmd.op).await;
        match cmd.op.as_str() {
            // Session lifecycle & telemetry (L2)
            SESSION_CREATE_OP => self.sessions.handle_session_create(cmd).await,
            SESSION_LOOKUP_OP => self.sessions.handle_session_lookup(cmd).await,
            SESSION_CHANGE_WORKDIR_OP => {
                self.sessions.handle_session_change_workdir(cmd).await
            }
            SESSION_TERMINATE_OP => {
                self.sessions.handle_session_terminate(cmd, &self.shells).await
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
            "job" => crate::shell::handle_job_unified(cmd, &self.jobs).await,
            // Persistent PTY shells & WebUI terminal bridges (L1 shell)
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
            "open_terminal_bridge" => {
                handle_open_terminal_bridge(cmd, &self.bridges, &self.shells)
                    .await
            }
            "read_terminal_bridge" => {
                handle_read_terminal_bridge(cmd, &self.bridges, &self.shells)
                    .await
            }
            "write_terminal_bridge" => {
                handle_write_terminal_bridge(cmd, &self.bridges, &self.shells)
                    .await
            }
            "resize_terminal_bridge" => {
                handle_resize_terminal_bridge(cmd, &self.bridges, &self.shells)
                    .await
            }
            "close_terminal_bridge" => {
                handle_close_terminal_bridge(cmd, &self.bridges).await
            }
            // Bounded shell & Python runner (L1 shell)
            "bash" => handle_bash(cmd, &self.jobs, &self.shells, &workdir).await,
            "run_python_code" => handle_run_python_code(cmd, &workdir).await,
            // Filesystem, grounding, image & patch (L1 fs)
            "read" => handle_read(cmd, &self.snapshots, &workdir).await,
            "write_file" => handle_write_file(cmd, &workdir).await,
            "list_files" => handle_list_files(cmd, &workdir).await,
            "delete_file_or_dir" => {
                handle_delete_file_or_dir(cmd, &workdir).await
            }
            "edit_lines" => handle_edit_lines(cmd, &self.snapshots, &workdir).await,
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
            // Binary transfers & archive staging (L1 transfer)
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
            "transfer_copy_file" => {
                handle_transfer_copy_file(cmd, &workdir).await
            }
            "transfer_alloc_temp_path" => {
                handle_transfer_alloc_temp_path(cmd).await
            }
            "transfer_delete_temp_path" => {
                handle_transfer_delete_temp_path(cmd).await
            }
            "transfer_pack_dir" => handle_transfer_pack_dir(cmd, &workdir).await,
            "transfer_unpack_archive" => {
                handle_transfer_unpack_archive(cmd, &workdir).await
            }
            "transfer_abandon_import" => {
                handle_transfer_abandon_import(cmd, &self.transfers).await
            }
            "transfer_release_receipts" => {
                handle_transfer_release_receipts(cmd).await
            }
            // Agent Bridge: Skills & stdio MCP (L1 agent_bridge)
            "list_agent_skills" => handle_list_agent_skills(cmd, &workdir).await,
            "activate_agent_skill" => {
                handle_activate_agent_skill(cmd, &workdir).await
            }
            "read_agent_skill_file" => {
                handle_read_agent_skill_file(cmd, &workdir).await
            }
            "agent_skill.manage" | "ui.skill.manage" => {
                handle_manage_agent_skill(cmd, &workdir).await
            }
            "agent_mcp.list_servers" => {
                handle_mcp_list_servers(cmd, &self.mcp, &workdir).await
            }
            "agent_mcp.list_tools" => {
                handle_mcp_list_tools(cmd, &self.mcp, &workdir).await
            }
            "agent_mcp.manage" | "ui.mcp.manage" => handle_mcp_manage(cmd, &self.mcp).await,
            "agent_mcp.call_tool" => {
                handle_mcp_call_tool(cmd, &self.mcp, &workdir).await
            }
            // Ops: endpoint-migration.v1 & binary self-update (L1 ops)
            "session.orientation" => self.sessions.handle_session_orientation(cmd).await,
            "session.resolve_workdir" => self.sessions.handle_session_resolve_workdir(cmd).await,
            "endpoint.migrate" => handle_endpoint_migrate(cmd).await,
            "executor.self_update" => handle_self_update(cmd).await,
            "ui.config.inspect" => handle_ui_config_inspect(cmd).await,
            "ui.config.save" => handle_ui_config_save(cmd).await,
            "ui.config.apply" => crate::ops::handle_ui_config_apply(cmd).await,
            "ui.executor_diagnostics" => handle_ui_executor_diagnostics(cmd).await,
            "ui.skill.files" => crate::agent_bridge::handle_ui_skill_files(cmd, &workdir).await,
            "ui.mcp.test" => crate::agent_bridge::handle_ui_mcp_test(cmd, &self.mcp, &workdir).await,
            "ui.mcp.auth" => crate::agent_bridge::handle_ui_mcp_auth(cmd).await,
            op if op.starts_with("ui.files.") => crate::fs::handle_ui_files_op(cmd, &workdir).await,
            op if op.starts_with("ui.terminals.") || op == "terminal.attach" => crate::shell::handle_ui_terminals_op(cmd, &self.shells, &workdir).await,
            op if op.starts_with("transfer.") => crate::transfer::handle_transfer_dot_op(cmd, &self.peers, &workdir).await,
            op if op.starts_with("peer.") => crate::transfer::handle_peer_probe_op(cmd, &self.peers).await,
            "gui.stream.attach" => crate::gui::handle_gui_stream_attach(cmd).await,
            // Browser CDP automation (L1 browser)
            "browser_session" => handle_browser_session(cmd, &self.browsers, &workdir).await,
            "browser_snapshot" => {
                handle_browser_snapshot(cmd, &self.browsers, &workdir).await
            }
            "browser_act" => handle_browser_act(cmd, &self.browsers, &workdir).await,
            "browser_run_script" => {
                handle_browser_run_script(cmd, &workdir).await
            }
            // Native desktop GUI (L1 gui)
            "gui_list" => handle_gui_list(cmd).await,
            "gui_state" => handle_gui_state(cmd, &self.gui).await,
            "gui_action" => handle_gui_action(cmd, &self.gui).await,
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
