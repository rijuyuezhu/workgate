//! L1 Chromium CDP browser automation domain services.

pub mod cdp;
pub mod manager;
pub mod script;

pub use cdp::find_chromium_binary;
pub use manager::{
    handle_browser_act, handle_browser_session, handle_browser_snapshot,
    BrowserManager,
};
pub use script::handle_browser_run_script;
