//! L1 Windows desktop GUI backend (Win32, UIAutomationClient, System.Drawing).

use std::path::PathBuf;
use std::process::Command;

use serde_json::Value;

use super::platform::parse_tab_elements;
use super::types::{GuiElement, WindowSummary};

pub fn list_windows() -> Result<Vec<WindowSummary>, String> {
    let out = Command::new("powershell")
        .args([
            "-NoProfile",
            "-Command",
            "Get-Process | Where-Object {$_.MainWindowTitle -ne ''} | ForEach-Object { \"$($_.Id)|$($_.ProcessName)|$($_.MainWindowTitle)\" }",
        ])
        .output()
        .map_err(|e| format!("powershell failed: {e}"))?;
    let raw = String::from_utf8_lossy(&out.stdout);
    Ok(raw
        .lines()
        .filter_map(|line| {
            let mut it = line.splitn(3, '|');
            let pid = it.next()?.trim();
            let app = it.next()?.trim();
            let title = it.next()?.trim();
            Some(WindowSummary {
                window_id: format!("win:{pid}"),
                title: title.to_string(),
                app: app.to_string(),
                focused: false,
                bounds: None,
            })
        })
        .collect())
}

pub fn collect_elements(
    window_title: Option<&str>,
    max_elements: usize,
) -> Vec<GuiElement> {
    let cap = max_elements.clamp(1, 200);
    let title_filter = window_title.unwrap_or("").replace('\'', "''");
    let ps = format!(
        r#"
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes
$root = [System.Windows.Automation.AutomationElement]::RootElement
$target = $root
if ('{title_filter}' -ne '') {{
  $cond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, '{title_filter}')
  $found = $root.FindFirst([System.Windows.Automation.TreeScope]::Children, $cond)
  if ($null -ne $found) {{ $target = $found }}
}}
$all = $target.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
$n = [Math]::Min($all.Count, {cap})
for ($i = 0; $i -lt $n; $i++) {{
  $el = $all.Item($i)
  $rect = $el.Current.BoundingRectangle
  if ($rect.Width -gt 0 -and $rect.Height -gt 0) {{
    $role = $el.Current.ControlType.ProgrammaticName -replace '^ControlType\.', ''
    $name = ($el.Current.Name -replace "[\r\n\t]+", ' ').Trim()
    if ($name -ne '') {{
      Write-Output ("$role`t$name`t" + [int]$rect.X + "`t" + [int]$rect.Y + "`t" + [int]$rect.Width + "`t" + [int]$rect.Height)
    }}
  }}
}}
"#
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

pub fn capture_screenshot_png() -> Option<Vec<u8>> {
    let tmp: PathBuf = std::env::temp_dir()
        .join(format!("wg_gui_{}.png", std::process::id()));
    let _ = std::fs::remove_file(&tmp);
    let ps = format!(
        "Add-Type -AssemblyName System.Windows.Forms,System.Drawing;\
         $dpi='[DllImport(\"user32.dll\")] public static extern bool SetProcessDPIAware();';\
         try {{ (Add-Type -MemberDefinition $dpi -Name WgDpi -Namespace Win32 -PassThru)::SetProcessDPIAware() | Out-Null }} catch {{}};\
         $b=[System.Windows.Forms.Screen]::PrimaryScreen.Bounds;\
         $bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height;\
         $g=[System.Drawing.Graphics]::FromImage($bmp);\
         $g.CopyFromScreen($b.Location,[System.Drawing.Point]::Empty,$b.Size);\
         $bmp.Save('{}',[System.Drawing.Imaging.ImageFormat]::Png)",
        tmp.to_string_lossy().replace('\'', "''")
    );
    let ok = Command::new("powershell")
        .args(["-NoProfile", "-Command", &ps])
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
            let esc = text.replace('\'', "''");
            let ps = format!(
                "Add-Type -AssemblyName System.Windows.Forms; [System.Windows.Forms.SendKeys]::SendWait('{esc}')"
            );
            run_ps(&ps)
        }
        "click" | "left_click" | "double_click" | "right_click" => {
            let (x, y) = coords.ok_or_else(|| {
                "click requires 'x'/'y' or valid 'element_id'".to_string()
            })?;
            let (down, up) = if kind == "right_click" {
                (0x0008, 0x0010)
            } else {
                (0x0002, 0x0004)
            };
            let clicks = if kind == "double_click" { 2 } else { 1 };
            let ps = format!(
                "$sig='[DllImport(\"user32.dll\")] public static extern bool SetProcessDPIAware();\
                 [DllImport(\"user32.dll\")] public static extern bool SetCursorPos(int X, int Y);\
                 [DllImport(\"user32.dll\")] public static extern void mouse_event(uint f, uint dx, uint dy, uint d, UIntPtr e);';\
                 $u=Add-Type -MemberDefinition $sig -Name WgMouse -Namespace Win32 -PassThru;\
                 $u::SetProcessDPIAware() | Out-Null;\
                 $u::SetCursorPos({x},{y}) | Out-Null;\
                 for($i=0;$i -lt {clicks};$i++){{ $u::mouse_event({down},0,0,0,[UIntPtr]::Zero); $u::mouse_event({up},0,0,0,[UIntPtr]::Zero); }}"
            );
            run_ps(&ps)
        }
        _ => Err(format!("unsupported Windows gui action: {kind}")),
    }
}

fn run_ps(script: &str) -> Result<(), String> {
    match Command::new("powershell")
        .args(["-NoProfile", "-Command", script])
        .status()
    {
        Ok(s) if s.success() => Ok(()),
        Ok(s) => Err(format!("powershell exited with {s}")),
        Err(e) => Err(format!("powershell failed: {e}")),
    }
}
