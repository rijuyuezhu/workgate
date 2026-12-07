//! L1 Linux desktop GUI backend (Niri Wayland, X11, AT-SPI2).

use std::collections::HashMap;
use std::path::PathBuf;
use std::process::Command;
use std::time::Duration;

use serde_json::Value;

use super::platform::parse_tab_elements;
use super::types::{GuiElement, WindowBounds, WindowSummary};

pub fn desktop_env() -> HashMap<String, String> {
    let mut env_map = HashMap::new();
    for key in [
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "NIRI_SOCKET",
        "DBUS_SESSION_BUS_ADDRESS",
        "XDG_RUNTIME_DIR",
    ] {
        if let Ok(v) = std::env::var(key) {
            if !v.is_empty() {
                env_map.insert(key.to_string(), v);
            }
        }
    }
    if !env_map.contains_key("NIRI_SOCKET")
        || !env_map.contains_key("WAYLAND_DISPLAY")
        || !env_map.contains_key("DISPLAY")
    {
        if let Ok(out) = Command::new("systemctl")
            .args(["--user", "show-environment"])
            .output()
        {
            if out.status.success() {
                for line in String::from_utf8_lossy(&out.stdout).lines() {
                    if let Some((k, v)) = line.split_once('=') {
                        if matches!(
                            k,
                            "DISPLAY"
                                | "WAYLAND_DISPLAY"
                                | "NIRI_SOCKET"
                                | "DBUS_SESSION_BUS_ADDRESS"
                                | "XDG_RUNTIME_DIR"
                        ) && !v.is_empty()
                        {
                            env_map
                                .entry(k.to_string())
                                .or_insert_with(|| v.to_string());
                        }
                    }
                }
            }
        }
    }
    if !env_map.contains_key("NIRI_SOCKET") {
        if let Some(rt) = env_map.get("XDG_RUNTIME_DIR").cloned() {
            if let Ok(rd) = std::fs::read_dir(rt) {
                for entry in rd.flatten() {
                    let name = entry.file_name().to_string_lossy().to_string();
                    if name.starts_with("niri.") && name.ends_with(".sock") {
                        env_map.insert(
                            "NIRI_SOCKET".into(),
                            entry.path().to_string_lossy().to_string(),
                        );
                        break;
                    }
                }
            }
        }
    }
    env_map
}

fn cmd_with_env(bin: &str) -> Command {
    let mut c = Command::new(bin);
    for (k, v) in desktop_env() {
        c.env(k, v);
    }
    c
}

pub fn gui_available() -> bool {
    let env_map = desktop_env();
    env_map.contains_key("DISPLAY")
        || env_map.contains_key("WAYLAND_DISPLAY")
        || env_map.contains_key("NIRI_SOCKET")
}

pub fn list_windows() -> Result<Vec<WindowSummary>, String> {
    if let Ok(out) = cmd_with_env("niri").args(["msg", "-j", "windows"]).output() {
        if out.status.success() {
            if let Ok(arr) = serde_json::from_slice::<Vec<Value>>(&out.stdout) {
                return Ok(arr
                    .into_iter()
                    .map(|w| {
                        let size = w
                            .get("layout")
                            .and_then(|l| l.get("window_size"))
                            .and_then(Value::as_array);
                        let bounds = size.and_then(|s| {
                            Some(WindowBounds {
                                x: 0,
                                y: 0,
                                width: s.first()?.as_i64()? as i32,
                                height: s.get(1)?.as_i64()? as i32,
                            })
                        });
                        WindowSummary {
                            window_id: format!(
                                "niri:{}",
                                w.get("id").and_then(Value::as_i64).unwrap_or(0)
                            ),
                            title: w
                                .get("title")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .to_string(),
                            app: w
                                .get("app_id")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .to_string(),
                            focused: w
                                .get("is_focused")
                                .and_then(Value::as_bool)
                                .unwrap_or(false),
                            bounds,
                        }
                    })
                    .collect());
            }
        }
    }
    if let Ok(out) = cmd_with_env("wmctrl").args(["-lG"]).output() {
        if out.status.success() {
            let mut wins = Vec::new();
            for line in String::from_utf8_lossy(&out.stdout).lines() {
                let parts: Vec<&str> = line.split_whitespace().collect();
                if parts.len() >= 8 {
                    let bounds = WindowBounds {
                        x: parts[2].parse().unwrap_or(0),
                        y: parts[3].parse().unwrap_or(0),
                        width: parts[4].parse().unwrap_or(0),
                        height: parts[5].parse().unwrap_or(0),
                    };
                    wins.push(WindowSummary {
                        window_id: parts[0].to_string(),
                        title: parts[7..].join(" "),
                        app: parts[6].to_string(),
                        focused: false,
                        bounds: Some(bounds),
                    });
                }
            }
            return Ok(wins);
        }
    }
    Ok(Vec::new())
}

pub fn collect_elements(
    window_title: Option<&str>,
    max_elements: usize,
) -> Vec<GuiElement> {
    let cap = max_elements.clamp(1, 200);
    let filter = window_title.unwrap_or("").replace('"', "");
    let py = format!(
        r#"
import sys
try:
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi
except Exception:
    sys.exit(0)
cap = {cap}
filt = "{filter}".lower()
desk = Atspi.get_desktop(0)
out = []
def walk(node, depth):
    if len(out) >= cap or depth > 6 or node is None:
        return
    try:
        role = node.get_role_name() or ""
        name = (node.get_name() or "").replace("\t", " ").replace("\n", " ")
        if role in ("push button", "text", "entry", "menu item", "check box", "link", "page tab") and name:
            comp = node.get_component_iface()
            ext = comp.get_extents(Atspi.CoordType.SCREEN) if comp else None
            if ext and ext.width > 0 and ext.height > 0:
                out.append(f"{{role}}\t{{name}}\t{{ext.x}}\t{{ext.y}}\t{{ext.width}}\t{{ext.height}}")
        for i in range(min(node.get_child_count(), 60)):
            walk(node.get_child_at_index(i), depth + 1)
    except Exception:
        pass
if desk:
    for i in range(desk.get_child_count()):
        app = desk.get_child_at_index(i)
        if not app:
            continue
        aname = (app.get_name() or "").lower()
        if filt and filt not in aname:
            continue
        walk(app, 0)
print("\n".join(out[:cap]))
"#
    );
    let Ok(out) = cmd_with_env("python3").args(["-c", &py]).output() else {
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
    let tmp_str = tmp.to_string_lossy().to_string();

    let mut ok = false;
    if desktop_env().contains_key("NIRI_SOCKET") {
        let status = cmd_with_env("niri")
            .args([
                "msg",
                "action",
                "screenshot-screen",
                "--path",
                &tmp_str,
                "--write-to-disk",
                "true",
            ])
            .status();
        if status.map(|s| s.success()).unwrap_or(false) {
            for _ in 0..30 {
                if tmp.metadata().map(|m| m.len() > 0).unwrap_or(false) {
                    ok = true;
                    break;
                }
                std::thread::sleep(Duration::from_millis(50));
            }
        }
    }
    if !ok {
        ok = cmd_with_env("grim")
            .arg(&tmp)
            .status()
            .map(|s| s.success())
            .unwrap_or(false)
            || cmd_with_env("scrot")
                .arg(&tmp)
                .status()
                .map(|s| s.success())
                .unwrap_or(false)
            || cmd_with_env("import")
                .args(["-window", "root", &tmp_str])
                .status()
                .map(|s| s.success())
                .unwrap_or(false);
    }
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
            run_any(&[
                ("wtype", &[text]),
                ("ydotool", &["type", text]),
                ("xdotool", &["type", "--", text]),
            ])
        }
        "click" | "left_click" | "double_click" | "right_click" => {
            let (x, y) = coords.ok_or_else(|| {
                "click requires 'x'/'y' or valid 'element_id'".to_string()
            })?;
            let xs = x.to_string();
            let ys = y.to_string();
            let btn = if kind == "right_click" { "3" } else { "1" };
            if kind == "double_click" {
                run_any(&[(
                    "xdotool",
                    &["mousemove", &xs, &ys, "click", "--repeat", "2", "1"],
                )])
            } else {
                run_any(&[
                    ("xdotool", &["mousemove", &xs, &ys, "click", btn]),
                    ("ydotool", &["mousemove", "--absolute", "-x", &xs, "-y", &ys]),
                ])
            }
        }
        _ => Err(format!("unsupported linux gui action: {kind}")),
    }
}

fn run_any(candidates: &[(&str, &[&str])]) -> Result<(), String> {
    let mut last_err = "no Linux GUI input helper (wtype/ydotool/xdotool) available".to_string();
    for (bin, args) in candidates {
        match cmd_with_env(bin).args(*args).status() {
            Ok(s) if s.success() => return Ok(()),
            Ok(s) => last_err = format!("{bin} exited with {s}"),
            Err(e) => last_err = format!("{bin}: {e}"),
        }
    }
    Err(last_err)
}
