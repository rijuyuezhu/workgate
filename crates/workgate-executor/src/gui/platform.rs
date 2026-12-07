//! L1 OS-native desktop GUI backends (Linux / macOS / Windows).

use std::process::Command;

use serde_json::Value;

use crate::gui::types::{WindowBounds, WindowSummary};

pub fn gui_available() -> bool {
    if cfg!(target_os = "linux") {
        std::env::var_os("WAYLAND_DISPLAY").is_some()
            || std::env::var_os("DISPLAY").is_some()
    } else {
        true
    }
}

pub fn list_windows() -> Result<Vec<WindowSummary>, String> {
    if cfg!(target_os = "linux") {
        list_windows_linux()
    } else if cfg!(target_os = "macos") {
        list_windows_macos()
    } else if cfg!(target_os = "windows") {
        list_windows_windows()
    } else {
        Ok(Vec::new())
    }
}

fn list_windows_linux() -> Result<Vec<WindowSummary>, String> {
    // 1. Niri compositor
    if let Ok(out) = Command::new("niri").args(["msg", "-j", "windows"]).output() {
        if out.status.success() {
            if let Ok(items) = serde_json::from_slice::<Vec<Value>>(&out.stdout) {
                return Ok(items
                    .into_iter()
                    .map(|w| WindowSummary {
                        window_id: format!(
                            "niri:{}",
                            w.get("id").and_then(Value::as_u64).unwrap_or(0)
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
                        bounds: None,
                        focused: w
                            .get("is_focused")
                            .and_then(Value::as_bool)
                            .unwrap_or(false),
                    })
                    .collect());
            }
        }
    }
    // 2. X11 wmctrl fallback
    if let Ok(out) = Command::new("wmctrl").args(["-lG"]).output() {
        if out.status.success() {
            let mut wins = Vec::new();
            for line in String::from_utf8_lossy(&out.stdout).lines() {
                let parts: Vec<&str> = line.split_whitespace().collect();
                if parts.len() >= 8 {
                    wins.push(WindowSummary {
                        window_id: format!("x11:{}", parts[0]),
                        title: parts[7..].join(" "),
                        app: parts[6].to_string(),
                        bounds: Some(WindowBounds {
                            x: parts[2].parse().unwrap_or(0),
                            y: parts[3].parse().unwrap_or(0),
                            width: parts[4].parse().unwrap_or(0),
                            height: parts[5].parse().unwrap_or(0),
                        }),
                        focused: false,
                    });
                }
            }
            return Ok(wins);
        }
    }
    Ok(Vec::new())
}

fn list_windows_macos() -> Result<Vec<WindowSummary>, String> {
    let script = r#"tell application "System Events"
        set out to ""
        repeat with p in (every application process whose visible is true)
            set pname to name of p
            try
                repeat with w in (every window of p)
                    set out to out & pname & tab & (name of w) & linefeed
                end repeat
            end try
        end repeat
        return out
    end tell"#;
    let out = Command::new("osascript")
        .args(["-e", script])
        .output()
        .map_err(|e| format!("osascript failed: {e}"))?;
    if !out.status.success() {
        return Ok(Vec::new());
    }
    let mut wins = Vec::new();
    for (idx, line) in String::from_utf8_lossy(&out.stdout).lines().enumerate() {
        if let Some((app, title)) = line.split_once('\t') {
            wins.push(WindowSummary {
                window_id: format!("macos:{idx}:{app}"),
                title: title.to_string(),
                app: app.to_string(),
                bounds: None,
                focused: idx == 0,
            });
        }
    }
    Ok(wins)
}

fn list_windows_windows() -> Result<Vec<WindowSummary>, String> {
    let ps = "Get-Process | Where-Object { $_.MainWindowHandle -ne 0 } | ForEach-Object { \"$($_.MainWindowHandle)`t$($_.ProcessName)`t$($_.MainWindowTitle)\" }";
    let out = Command::new("powershell")
        .args(["-NoProfile", "-Command", ps])
        .output()
        .map_err(|e| format!("powershell failed: {e}"))?;
    if !out.status.success() {
        return Ok(Vec::new());
    }
    let mut wins = Vec::new();
    for line in String::from_utf8_lossy(&out.stdout).lines() {
        let mut parts = line.splitn(3, '\t');
        if let (Some(hwnd), Some(app), Some(title)) =
            (parts.next(), parts.next(), parts.next())
        {
            wins.push(WindowSummary {
                window_id: format!("win32:{hwnd}"),
                title: title.to_string(),
                app: app.to_string(),
                bounds: None,
                focused: false,
            });
        }
    }
    Ok(wins)
}

pub fn capture_screenshot_png() -> Option<Vec<u8>> {
    let tmp = std::env::temp_dir().join(format!("wg_gui_{}.png", std::process::id()));
    let ok = if cfg!(target_os = "macos") {
        Command::new("/usr/sbin/screencapture")
            .args(["-x", "-t", "png", &tmp.to_string_lossy()])
            .status()
            .map(|s| s.success())
            .unwrap_or(false)
    } else if cfg!(target_os = "linux") {
        Command::new("grim")
            .arg(&tmp)
            .status()
            .map(|s| s.success())
            .unwrap_or(false)
            || Command::new("scrot")
                .arg(&tmp)
                .status()
                .map(|s| s.success())
                .unwrap_or(false)
    } else if cfg!(target_os = "windows") {
        let ps = format!(
            "Add-Type -AssemblyName System.Windows.Forms,System.Drawing; \
            $b=[System.Windows.Forms.SystemInformation]::VirtualScreen; \
            $bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height; \
            $g=[System.Drawing.Graphics]::FromImage($bmp); \
            $g.CopyFromScreen($b.Location,[System.Drawing.Point]::Empty,$b.Size); \
            $bmp.Save('{}',[System.Drawing.Imaging.ImageFormat]::Png)",
            tmp.display()
        );
        Command::new("powershell")
            .args(["-NoProfile", "-Command", &ps])
            .status()
            .map(|s| s.success())
            .unwrap_or(false)
    } else {
        false
    };
    if !ok {
        return None;
    }
    let bytes = std::fs::read(&tmp).ok();
    let _ = std::fs::remove_file(&tmp);
    bytes
}

pub fn dispatch_gui_action(action: &Value) -> Result<(), String> {
    let kind = action
        .get("type")
        .or_else(|| action.get("action"))
        .and_then(Value::as_str)
        .unwrap_or("");
    match kind {
        "wait" => {
            let ms = action.get("ms").and_then(Value::as_u64).unwrap_or(100).min(10_000);
            std::thread::sleep(std::time::Duration::from_millis(ms));
            Ok(())
        }
        "type" => {
            let text = action.get("text").and_then(Value::as_str).unwrap_or("");
            if cfg!(target_os = "linux") {
                run_any(&[("wtype", &[text]), ("xdotool", &["type", "--", text])])
            } else if cfg!(target_os = "macos") {
                let s = format!(
                    "tell application \"System Events\" to keystroke {}",
                    serde_json::to_string(text).unwrap_or_default()
                );
                run_any(&[("osascript", &["-e", &s])])
            } else if cfg!(target_os = "windows") {
                let ps = format!(
                    "Add-Type -AssemblyName System.Windows.Forms; [System.Windows.Forms.SendKeys]::SendWait({})",
                    serde_json::to_string(text).unwrap_or_default()
                );
                run_any(&[("powershell", &["-NoProfile", "-Command", &ps])])
            } else {
                Err("unsupported OS".into())
            }
        }
        "click" => {
            let x = action.get("x").and_then(Value::as_i64).unwrap_or(0).to_string();
            let y = action.get("y").and_then(Value::as_i64).unwrap_or(0).to_string();
            if cfg!(target_os = "linux") {
                run_any(&[("xdotool", &["mousemove", &x, &y, "click", "1"])])
            } else if cfg!(target_os = "macos") {
                let s = format!("tell application \"System Events\" to click at {{{x}, {y}}}");
                run_any(&[("osascript", &["-e", &s])])
            } else {
                Ok(())
            }
        }
        other => Err(format!("unsupported gui action: {other}")),
    }
}

fn run_any(candidates: &[(&str, &[&str])]) -> Result<(), String> {
    let mut last_err = String::from("no desktop input helper available");
    for (bin, args) in candidates {
        match Command::new(bin).args(*args).status() {
            Ok(s) if s.success() => return Ok(()),
            Ok(s) => last_err = format!("{bin} exited with {s}"),
            Err(e) => last_err = format!("{bin}: {e}"),
        }
    }
    Err(last_err)
}
