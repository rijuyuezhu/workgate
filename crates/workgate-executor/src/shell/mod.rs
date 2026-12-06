//! L1 shell, Python runner, background job, and persistent PTY domain services.

pub mod bash;
pub mod job_handlers;
pub mod jobs;
pub mod pty;
pub mod pty_handlers;
pub mod python;

pub use bash::handle_bash;
pub use job_handlers::{
    handle_job_cancel, handle_job_list_attempts, handle_job_lookup,
    handle_job_retry, handle_job_start,
};
pub use jobs::JobManager;
pub use pty::ShellManager;
pub use pty_handlers::{
    handle_shell_kill, handle_shell_list, handle_shell_lookup,
    handle_shell_read_output, handle_shell_resize, handle_shell_send_input,
    handle_shell_start,
};
pub use python::handle_run_python_code;
