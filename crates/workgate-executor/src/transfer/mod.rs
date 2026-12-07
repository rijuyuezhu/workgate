//! L1 chunked binary file transfer, HTTP streaming, peer P2P, and archive staging domain services.

pub mod extra;
pub mod handlers;
pub mod http_stream;
pub mod manager;
pub mod peer;

pub use extra::{
    handle_transfer_abandon_import, handle_transfer_alloc_temp_path,
    handle_transfer_copy_file, handle_transfer_delete_temp_path,
    handle_transfer_pack_dir, handle_transfer_release_receipts,
    handle_transfer_unpack_archive,
};
pub use handlers::{
    handle_transfer_abort_write, handle_transfer_begin_write,
    handle_transfer_finish_write, handle_transfer_read_chunk,
    handle_transfer_stat, handle_transfer_write_chunk,
};
pub use http_stream::handle_transfer_http_op;
pub use manager::TransferManager;
pub use peer::{handle_peer_probe_op, handle_transfer_peer_op, PeerTransferManager};

use std::path::Path;
use crate::protocol::{ExecutorCommand, ExecutorResult};

pub async fn handle_transfer_dot_op(
    cmd: &ExecutorCommand,
    peers: &PeerTransferManager,
    workdir: &Path,
) -> ExecutorResult {
    if cmd.op.starts_with("transfer.peer_") {
        handle_transfer_peer_op(cmd, peers, workdir).await
    } else {
        handle_transfer_http_op(cmd, workdir).await
    }
}
