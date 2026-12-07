//! L1 shell, Python runner, background job, persistent PTY, and terminal bridge services.

pub mod bash;
pub mod bridge;
pub mod job_handlers;
pub mod job_store;
pub mod jobs;
pub mod pty;
pub mod pty_handlers;
pub mod python;
pub mod ui_terminals;

pub use bash::handle_bash;
pub use bridge::{
    handle_close_terminal_bridge, handle_open_terminal_bridge,
    handle_read_terminal_bridge, handle_resize_terminal_bridge,
    handle_write_terminal_bridge, TerminalBridgeManager,
};
pub use job_handlers::{
    handle_job_cancel, handle_job_list_attempts, handle_job_lookup,
    handle_job_retry, handle_job_start, handle_job_unified,
};
pub use jobs::JobManager;
pub use pty::ShellManager;
pub use pty_handlers::{
    handle_shell_kill, handle_shell_list, handle_shell_lookup,
    handle_shell_read_output, handle_shell_resize, handle_shell_send_input,
    handle_shell_start,
};
pub use python::handle_run_python_code;
pub use ui_terminals::handle_ui_terminals_op;
