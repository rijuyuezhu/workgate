//! L1 filesystem domain services.

pub mod edit;
pub mod patch;
pub mod read_write;

pub use edit::handle_edit_lines;
pub use patch::handle_apply_patch;
pub use read_write::{
    handle_delete_file_or_dir, handle_list_files, handle_read,
    handle_write_file,
};
