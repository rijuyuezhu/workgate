//! L1 OS-native desktop GUI backends (Linux / macOS / Windows).

use std::process::Command;

use serde_json::Value;

use crate::gui::types::{GuiElement, WindowBounds, WindowSummary};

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

pub fn collect_elements(
    window_id: &str,
    app: &str,
    max_elements: usize,
) -> Vec<GuiElement> {
    let cap = max_elements.clamp(1, 500);
    if cfg!(target_os = "windows") {
        collect_elements_windows(window_id, cap)
    } else if cfg!(target_os = "macos") {
        collect_elements_macos(app, cap)
    } else if cfg!(target_os = "linux") {
        collect_elements_linux(app, cap)
    } else {
        Vec::new()
    }
}

fn collect_elements_linux(app: &str, cap: usize) -> Vec<GuiElement> {
    let script = r#"
import sys
try:
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi
except Exception:
    sys.exit(0)
target = sys.argv[1].lower()
cap = int(sys.argv[2])
desk = Atspi.get_desktop(0)
count = 0
def walk(node, depth=0):
    global count
    if count >= cap or depth > 12 or node is None:
        return
    try:
        role = node.get_role_name() or ""
        name = (node.get_name() or "").replace("\t", " ").replace("\n", " ")
        comp = node.get_component_iface()
        if comp is not None:
            ext = comp.get_extents(Atspi.CoordType.SCREEN)
            if ext.width > 0 and ext.height > 0:
                print(f"{role}\t{name}\t{ext.x}\t{ext.y}\t{ext.width}\t{ext.height}")
                count += 1
        n = node.get_child_count()
        for i in range(min(n, 64)):
            walk(node.get_child_at_index(i), depth + 1)
    except Exception:
        pass
for i in range(desk.get_child_count()):
    child = desk.get_child_at_index(i)
    if child is None:
        continue
    aname = (child.get_name() or "").lower()
    if not target or target in aname:
        walk(child, 0)
        if count >= cap:
            break
"#;
    let Ok(out) = Command::new("python3")
        .args(["-c", script, app, &cap.to_string()])
        .output()
    else {
        return Vec::new();
    };
    if !out.status.success() {
        return Vec::new();
    }
    parse_tab_elements(&String::from_utf8_lossy(&out.stdout), cap)
}

fn collect_elements_windows(window_id: &str, cap: usize) -> Vec<GuiElement> {
    let Some(hwnd) = window_id.strip_prefix("win32:") else {
        return Vec::new();
    };
    let ps = format!(
        "Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes; \
        $root=[System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]::new({hwnd})); \
        $all=$root.FindAll([System.Windows.Automation.TreeScope]::Descendants,[System.Windows.Automation.Condition]::TrueCondition); \
        $n=[Math]::Min($all.Count,{cap}); \
        for($i=0;$i -lt $n;$i++){{ $e=$all.Item($i).Current; $r=$e.BoundingRectangle; \
        if(-not $r.IsEmpty){{ \"$($e.ControlType.ProgrammaticName)`t$($e.Name)`t$([int]$r.X)`t$([int]$r.Y)`t$([int]$r.Width)`t$([int]$r.Height)\" }} }}"
    );
    let Ok(out) = Command::new("powershell")
        .args(["-NoProfile", "-Command", &ps])
        .output()
    else {
        return Vec::new();
    };
    if !out.status.success() {
        return Vec::new();
    }
    parse_tab_elements(&String::from_utf8_lossy(&out.stdout), cap)
}

fn collect_elements_macos(app: &str, cap: usize) -> Vec<GuiElement> {
    if app.is_empty() {
        return Vec::new();
    }
    let quoted = serde_json::to_string(app).unwrap_or_default();
    let script = format!(
        "tell application \"System Events\" to tell process {quoted}\n\
         set out to \"\"\n\
         set elems to entire contents of window 1\n\
         set lim to {cap}\n\
         if (count of elems) < lim then set lim to (count of elems)\n\
         repeat with i from 1 to lim\n\
           try\n\
             set e to item i of elems\n\
             set p to position of e\n\
             set s to size of e\n\
             set r to role of e\n\
             set nm to name of e\n\
             set out to out & r & tab & nm & tab & (item 1 of p) & tab & (item 2 of p) & tab & (item 1 of s) & tab & (item 2 of s) & linefeed\n\
           end try\n\
         end repeat\n\
         return out\n\
         end tell"
    );
    let Ok(out) = Command::new("osascript").args(["-e", &script]).output() else {
        return Vec::new();
    };
    if !out.status.success() {
        return Vec::new();
    }
    parse_tab_elements(&String::from_utf8_lossy(&out.stdout), cap)
}

pub fn parse_tab_elements(raw: &str, cap: usize) -> Vec<GuiElement> {
    let mut elements = Vec::new();
    for line in raw.lines() {
        if elements.len() >= cap {
            break;
        }
        let cols: Vec<&str> = line.split('\t').collect();
        if cols.len() >= 6 {
            let bounds = WindowBounds {
                x: cols[2].trim().parse().unwrap_or(0),
                y: cols[3].trim().parse().unwrap_or(0),
                width: cols[4].trim().parse().unwrap_or(0),
                height: cols[5].trim().parse().unwrap_or(0),
            };
            elements.push(GuiElement {
                element_id: format!("el_{}", elements.len() + 1),
                role: cols[0].trim().to_string(),
                name: cols[1].trim().to_string(),
                bounds: Some(bounds),
            });
        }
    }
    elements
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

pub fn resolve_action_coords(
    action: &Value,
    elements: &[GuiElement],
) -> Result<(i64, i64), String> {
    if let Some(el_id) = action.get("element_id").and_then(Value::as_str) {
        let elem = elements
            .iter()
            .find(|e| e.element_id == el_id)
            .ok_or_else(|| format!("unknown element_id '{el_id}' in gui_state"))?;
        let bounds = elem
            .bounds
            .as_ref()
            .ok_or_else(|| format!("element '{el_id}' has no screen bounds"))?;
        let (cx, cy) = bounds.center();
        return Ok((i64::from(cx), i64::from(cy)));
    }
    let x = action.get("x").and_then(Value::as_i64).unwrap_or(0);
    let y = action.get("y").and_then(Value::as_i64).unwrap_or(0);
    Ok((x, y))
}

pub fn dispatch_gui_action(action: &Value, elements: &[GuiElement]) -> Result<(), String> {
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
            let (x, y) = resolve_action_coords(action, elements)?;
            let (xs, ys) = (x.to_string(), y.to_string());
            if cfg!(target_os = "linux") {
                run_any(&[
                    ("ydotool", &["mousemove", "--absolute", "-x", &xs, "-y", &ys]),
                    ("xdotool", &["mousemove", &xs, &ys, "click", "1"]),
                ])
            } else if cfg!(target_os = "macos") {
                let s = format!("tell application \"System Events\" to click at {{{xs}, {ys}}}");
                run_any(&[("osascript", &["-e", &s])])
            } else if cfg!(target_os = "windows") {
                let ps = format!(
                    "Add-Type -MemberDefinition '[DllImport(\"user32.dll\")] public static extern bool SetCursorPos(int x, int y); \
                    [DllImport(\"user32.dll\")] public static extern void mouse_event(uint f, uint dx, uint dy, uint d, UIntPtr e);' \
                    -Name Win32Mouse -Namespace Workgate; \
                    [Workgate.Win32Mouse]::SetCursorPos({xs},{ys}) | Out-Null; \
                    [Workgate.Win32Mouse]::mouse_event(0x0002,0,0,0,[UIntPtr]::Zero); \
                    [Workgate.Win32Mouse]::mouse_event(0x0004,0,0,0,[UIntPtr]::Zero)"
                );
                run_any(&[("powershell", &["-NoProfile", "-Command", &ps])])
            } else {
                Err("unsupported OS".into())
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
