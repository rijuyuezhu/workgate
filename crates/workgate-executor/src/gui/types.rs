//! L1 GUI types and single-use short-lived `state_id` store.

use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

static STATE_SEQ: AtomicU64 = AtomicU64::new(1);
const STATE_TTL: Duration = Duration::from_secs(60);

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WindowBounds {
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WindowSummary {
    pub window_id: String,
    pub title: String,
    pub app: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bounds: Option<WindowBounds>,
    pub focused: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GuiElement {
    pub element_id: String,
    pub role: String,
    pub name: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bounds: Option<WindowBounds>,
}

impl WindowBounds {
    pub fn center(&self) -> (i32, i32) {
        (self.x + self.width / 2, self.y + self.height / 2)
    }
}

#[derive(Debug, Clone)]
pub struct ObservedGuiState {
    pub state_id: String,
    pub window_id: String,
    pub created_at: Instant,
    pub bounds: Option<WindowBounds>,
    pub elements: Vec<GuiElement>,
}

#[derive(Debug, Clone, Default)]
pub struct GuiStateStore {
    inner: Arc<Mutex<HashMap<String, ObservedGuiState>>>,
}

impl GuiStateStore {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn mint(
        &self,
        window_id: &str,
        bounds: Option<WindowBounds>,
        elements: Vec<GuiElement>,
    ) -> String {
        let seq = STATE_SEQ.fetch_add(1, Ordering::Relaxed);
        let mut h = Sha256::new();
        h.update(format!("{}:{}:{}", std::process::id(), window_id, seq));
        let digest = format!("{:x}", h.finalize());
        let state_id = digest[..32].to_string();
        if let Ok(mut guard) = self.inner.lock() {
            let now = Instant::now();
            guard.retain(|_, v| now.duration_since(v.created_at) <= STATE_TTL);
            guard.insert(
                state_id.clone(),
                ObservedGuiState {
                    state_id: state_id.clone(),
                    window_id: window_id.to_string(),
                    created_at: now,
                    bounds,
                    elements,
                },
            );
        }
        state_id
    }

    /// Consume a single-use `state_id`. Fails if unknown, expired, or mismatched window.
    pub fn consume(
        &self,
        state_id: &str,
        expected_window_id: &str,
    ) -> Result<ObservedGuiState, String> {
        let mut guard = self
            .inner
            .lock()
            .map_err(|_| "gui state store lock poisoned".to_string())?;
        let Some(entry) = guard.remove(state_id) else {
            return Err(format!(
                "unknown or already-used state_id '{state_id}'; call gui_state again"
            ));
        };
        if entry.created_at.elapsed() > STATE_TTL {
            return Err(format!(
                "expired state_id '{state_id}'; call gui_state again"
            ));
        }
        if entry.window_id != expected_window_id {
            return Err(format!(
                "state_id '{state_id}' does not belong to window '{expected_window_id}'"
            ));
        }
        Ok(entry)
    }
}
