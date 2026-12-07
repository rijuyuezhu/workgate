//! L1 cross-platform desktop GUI router dispatching to Linux, macOS, and Windows backends.

use std::time::Duration;

use serde_json::Value;

use super::types::{GuiElement, WindowBounds, WindowSummary};

pub fn gui_available() -> bool {
    if cfg!(target_os = "macos") || cfg!(windows) {
        return true;
    }
    #[cfg(target_os = "linux")]
    {
        super::linux::gui_available()
    }
    #[cfg(not(target_os = "linux"))]
    false
}

pub fn list_windows() -> Result<Vec<WindowSummary>, String> {
    #[cfg(target_os = "linux")]
    {
        super::linux::list_windows()
    }
    #[cfg(target_os = "macos")]
    {
        super::macos::list_windows()
    }
    #[cfg(windows)]
    {
        super::windows::list_windows()
    }
    #[cfg(not(any(target_os = "linux", target_os = "macos", windows)))]
    {
        Ok(Vec::new())
    }
}

pub fn collect_elements(
    _window_id: &str,
    app_name: &str,
    max_elements: usize,
) -> Vec<GuiElement> {
    let filter = (!app_name.is_empty()).then_some(app_name);
    #[cfg(target_os = "linux")]
    {
        super::linux::collect_elements(filter, max_elements)
    }
    #[cfg(target_os = "macos")]
    {
        super::macos::collect_elements(filter, max_elements)
    }
    #[cfg(windows)]
    {
        super::windows::collect_elements(filter, max_elements)
    }
    #[cfg(not(any(target_os = "linux", target_os = "macos", windows)))]
    {
        let _ = (filter, max_elements);
        Vec::new()
    }
}

pub fn parse_tab_elements(raw: &str, cap: usize) -> Vec<GuiElement> {
    let mut out = Vec::new();
    for line in raw.lines() {
        if out.len() >= cap {
            break;
        }
        let parts: Vec<&str> = line.split('\t').collect();
        if parts.len() < 6 {
            continue;
        }
        let x: i32 = parts[2].trim().parse().unwrap_or(0);
        let y: i32 = parts[3].trim().parse().unwrap_or(0);
        let w: i32 = parts[4].trim().parse().unwrap_or(0);
        let h: i32 = parts[5].trim().parse().unwrap_or(0);
        if w <= 0 || h <= 0 {
            continue;
        }
        out.push(GuiElement {
            element_id: format!("el_{}", out.len() + 1),
            role: parts[0].trim().to_string(),
            name: parts[1].trim().to_string(),
            bounds: Some(WindowBounds {
                x,
                y,
                width: w,
                height: h,
            }),
        });
    }
    out
}

pub fn capture_screenshot_png() -> Option<Vec<u8>> {
    #[cfg(target_os = "linux")]
    {
        super::linux::capture_screenshot_png()
    }
    #[cfg(target_os = "macos")]
    {
        super::macos::capture_screenshot_png()
    }
    #[cfg(windows)]
    {
        super::windows::capture_screenshot_png()
    }
    #[cfg(not(any(target_os = "linux", target_os = "macos", windows)))]
    {
        None
    }
}

pub fn resolve_action_coords(
    action: &Value,
    elements: &[GuiElement],
) -> Result<(i32, i32), String> {
    if let (Some(x), Some(y)) = (
        action.get("x").and_then(Value::as_i64),
        action.get("y").and_then(Value::as_i64),
    ) {
        return Ok((x as i32, y as i32));
    }
    let Some(eid) = action.get("element_id").and_then(Value::as_str) else {
        return Err("click requires 'x'/'y' or 'element_id'".to_string());
    };
    let el = elements
        .iter()
        .find(|e| e.element_id == eid)
        .ok_or_else(|| format!("unknown element_id: {eid}"))?;
    let b = el
        .bounds
        .as_ref()
        .ok_or_else(|| format!("element {eid} has no bounds"))?;
    Ok((b.x + b.width / 2, b.y + b.height / 2))
}

pub fn dispatch_gui_action(
    action: &Value,
    elements: &[GuiElement],
) -> Result<(), String> {
    let kind = action
        .get("type")
        .or_else(|| action.get("action"))
        .and_then(Value::as_str)
        .unwrap_or("");
    if kind == "wait" {
        let ms = action.get("ms").and_then(Value::as_u64).unwrap_or(200);
        std::thread::sleep(Duration::from_millis(ms.min(5000)));
        return Ok(());
    }
    let coords = resolve_action_coords(action, elements).ok();
    #[cfg(target_os = "linux")]
    {
        super::linux::dispatch_action(kind, action, coords)
    }
    #[cfg(target_os = "macos")]
    {
        super::macos::dispatch_action(kind, action, coords)
    }
    #[cfg(windows)]
    {
        super::windows::dispatch_action(kind, action, coords)
    }
    #[cfg(not(any(target_os = "linux", target_os = "macos", windows)))]
    {
        let _ = (kind, action, coords);
        Err("unsupported OS for gui action".into())
    }
}
