//! L1 cross-platform native desktop GUI automation domain services.

pub mod handlers;
pub mod platform;
pub mod stream;
pub mod types;

pub use handlers::{handle_gui_action, handle_gui_list, handle_gui_state};
pub use platform::gui_available;
pub use stream::handle_gui_stream_attach;
pub use types::GuiStateStore;
