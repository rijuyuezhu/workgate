//! L1 macOS desktop GUI backend (CoreGraphics JXA, System Events, screencapture).

use std::path::PathBuf;
use std::process::Command;

use serde_json::Value;

use super::platform::parse_tab_elements;
use super::types::{GuiElement, WindowBounds, WindowSummary};

pub fn list_windows() -> Result<Vec<WindowSummary>, String> {
    let jxa = r#"
ObjC.import("CoreGraphics");
const list = ObjC.deepUnwrap(ObjC.castRefToObject($.CGWindowListCopyWindowInfo($.kCGWindowListOptionOnScreenOnly, $.kCGNullWindowID)));
const wins = list.filter(w => w.kCGWindowLayer === 0 && w.kCGWindowOwnerName).map(w => ({
  id: w.kCGWindowNumber || 0,
  app: w.kCGWindowOwnerName || "",
  title: w.kCGWindowName || "",
  bounds: w.kCGWindowBounds || null
}));
JSON.stringify(wins);
"#;
    if let Ok(out) = Command::new("osascript")
        .args(["-l", "JavaScript", "-e", jxa])
        .output()
    {
        if out.status.success() {
            if let Ok(arr) = serde_json::from_slice::<Vec<Value>>(&out.stdout) {
                return Ok(arr
                    .into_iter()
                    .enumerate()
                    .map(|(i, w)| {
                        let b = w.get("bounds").and_then(|bv| {
                            Some(WindowBounds {
                                x: bv.get("X")?.as_f64()? as i32,
                                y: bv.get("Y")?.as_f64()? as i32,
                                width: bv.get("Width")?.as_f64()? as i32,
                                height: bv.get("Height")?.as_f64()? as i32,
                            })
                        });
                        let app = w
                            .get("app")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_string();
                        let title = w
                            .get("title")
                            .and_then(Value::as_str)
                            .filter(|s| !s.is_empty())
                            .unwrap_or(&app)
                            .to_string();
                        WindowSummary {
                            window_id: format!(
                                "mac:{}",
                                w.get("id").and_then(Value::as_i64).unwrap_or(i as i64)
                            ),
                            title,
                            app,
                            focused: i == 0,
                            bounds: b,
                        }
                    })
                    .collect());
            }
        }
    }
    let out = Command::new("osascript")
        .args([
            "-e",
            r#"tell application "System Events" to get name of (processes where background only is false)"#,
        ])
        .output()
        .map_err(|e| format!("osascript failed: {e}"))?;
    let raw = String::from_utf8_lossy(&out.stdout);
    Ok(raw
        .split(',')
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .enumerate()
        .map(|(i, app)| WindowSummary {
            window_id: format!("mac:{i}"),
            title: app.to_string(),
            app: app.to_string(),
            focused: i == 0,
            bounds: None,
        })
        .collect())
}

pub fn collect_elements(
    window_title: Option<&str>,
    max_elements: usize,
) -> Vec<GuiElement> {
    let cap = max_elements.clamp(1, 200);
    let app_filter = window_title.unwrap_or("").replace('"', "");
    let script = format!(
        r#"
tell application "System Events"
  set targetProc to first process whose frontmost is true
  if "{app_filter}" is not "" then
    try
      set targetProc to first process whose name contains "{app_filter}"
    end try
  end if
  set outLines to {{}}
  try
    set elems to entire contents of window 1 of targetProc
    repeat with e in elems
      if (count of outLines) >= {cap} then exit repeat
      try
        set r to role of e as text
        set n to name of e as text
        set p to position of e
        set s to size of e
        set end of outLines to (r & tab & n & tab & (item 1 of p) & tab & (item 2 of p) & tab & (item 1 of s) & tab & (item 2 of s))
      end try
    end repeat
  end try
  set AppleScript's text item delimiters to linefeed
  return outLines as text
end tell
"#
    );
    let Ok(out) = Command::new("osascript").args(["-e", &script]).output() else {
        return Vec::new();
    };
    if !out.status.success() {
        return Vec::new();
    }
    parse_tab_elements(&String::from_utf8_lossy(&out.stdout), cap)
}

pub fn capture_screenshot_png() -> Option<Vec<u8>> {
    let tmp: PathBuf = std::env::temp_dir()
        .join(format!("wg_gui_{}.png", std::process::id()));
    let _ = std::fs::remove_file(&tmp);
    let ok = Command::new("/usr/sbin/screencapture")
        .args(["-x", &tmp.to_string_lossy()])
        .status()
        .map(|s| s.success())
        .unwrap_or(false);
    if !ok {
        let _ = std::fs::remove_file(&tmp);
        return None;
    }
    let bytes = std::fs::read(&tmp).ok();
    let _ = std::fs::remove_file(&tmp);
    bytes
}

pub fn dispatch_action(
    kind: &str,
    action: &Value,
    coords: Option<(i32, i32)>,
) -> Result<(), String> {
    match kind {
        "type" | "type_text" => {
            let text = action
                .get("text")
                .and_then(Value::as_str)
                .ok_or_else(|| "type action requires 'text'".to_string())?;
            let esc = text.replace('\\', "\\\\").replace('"', "\\\"");
            let s = format!(
                r#"tell application "System Events" to keystroke "{esc}""#
            );
            run_osascript(&["-e", &s])
        }
        "click" | "left_click" | "double_click" | "right_click" => {
            let (x, y) = coords.ok_or_else(|| {
                "click requires 'x'/'y' or valid 'element_id'".to_string()
            })?;
            let (down, up, btn) = if kind == "right_click" {
                (
                    "$.kCGEventRightMouseDown",
                    "$.kCGEventRightMouseUp",
                    "$.kCGMouseButtonRight",
                )
            } else {
                (
                    "$.kCGEventLeftMouseDown",
                    "$.kCGEventLeftMouseUp",
                    "$.kCGMouseButtonLeft",
                )
            };
            let clicks = if kind == "double_click" { 2 } else { 1 };
            let jxa = format!(
                r#"
ObjC.import("CoreGraphics");
const pt = $.CGPointMake({x}, {y});
for (let i = 0; i < {clicks}; i++) {{
  const d = $.CGEventCreateMouseEvent($(), {down}, pt, {btn});
  const u = $.CGEventCreateMouseEvent($(), {up}, pt, {btn});
  $.CGEventPost($.kCGHIDEventTap, d);
  $.CGEventPost($.kCGHIDEventTap, u);
}}
"#
            );
            run_osascript(&["-l", "JavaScript", "-e", &jxa])
        }
        _ => Err(format!("unsupported macOS gui action: {kind}")),
    }
}

fn run_osascript(args: &[&str]) -> Result<(), String> {
    match Command::new("osascript").args(args).status() {
        Ok(s) if s.success() => Ok(()),
        Ok(s) => Err(format!("osascript exited with {s}")),
        Err(e) => Err(format!("osascript failed: {e}")),
    }
}
